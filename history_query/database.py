"""Fixed read-only SQL operations. Imported only by the isolated worker/tests."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path

from .config import Source
from .errors import QueryError, fail


REQUIRED = {
    "platform_message_history": {"id", "platform_id", "user_id", "content", "sender_id", "sender_name", "created_at"},
}
JOURNAL = {
    "conversations_v3": {"id", "conversation_id", "platform_id", "umo", "updated_at"},
    "conversation_events": {"conversation_ref", "seq", "type", "version", "payload"},
    "preferences": {"scope", "scope_id", "value"},
}
LEGACY = {
    "conversations": {"inner_conversation_id", "conversation_id", "platform_id", "user_id", "content", "updated_at"},
}


# Connection-local metadata projection. Only the host's main sessions are visible.
MAIN_SESSIONS = """
CREATE TEMP VIEW history_main_sessions AS
SELECT c.id AS inner_conversation_id, c.conversation_id, c.platform_id,
       c.umo AS user_id, c.updated_at
FROM main.conversations_v3 AS c
WHERE NOT EXISTS (
    SELECT 1 FROM main.preferences AS p
    WHERE p.scope='subagent_session' AND p.scope_id=c.umo
      AND json_extract(p.value,'$.runtime')='astrbot'
      AND json_extract(p.value,'$.conversation_id')=c.conversation_id
)
"""


class HistoryConnection(sqlite3.Connection):
    sessions = "conversations"


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def plain(content, maximum: int) -> str:
    """Only visible text; never return system/tool internals, URLs or local paths."""
    if isinstance(content, str):
        return content[:maximum]
    result = []
    if isinstance(content, list):
        for part in content[:128]:
            if not isinstance(part, dict):
                continue
            kind = str(part.get("type", "")).lower()
            if kind in {"text", "plain"}:
                result.append(str(part.get("text", "")))
            elif kind == "reply":
                result.append("[引用] " + str(part.get("text", "")))
            elif kind == "at":
                result.append("@" + str(part.get("name") or part.get("user_id") or "成员"))
            elif kind:
                result.append(f"[{kind[:32]}]")
            if sum(map(len, result)) >= maximum:
                break
    return " ".join(result)[:maximum]


def group_where(source: Source):
    prefix = f"{source.platform}:GroupMessage:"
    suffix = "_" + source.peer
    args = {"platform": source.platform, "canonical": source.key, "prefix": prefix,
            "prefix_len": len(prefix), "suffix": suffix, "suffix_len": len(suffix)}
    sql = """platform_id=:platform AND (
      user_id=:canonical OR (
        substr(user_id,1,:prefix_len)=:prefix
        AND substr(user_id,-:suffix_len)=:suffix
        AND length(user_id)>:prefix_len+:suffix_len
        AND substr(user_id,:prefix_len+1,length(user_id)-:prefix_len-:suffix_len)
             NOT GLOB '*[^0-9]*'))"""
    return sql, args


class Database:
    def __init__(self, path: str, blob_bytes: int = 1048576, message_chars: int = 1600):
        self.path = Path(path).resolve(strict=True)
        if not self.path.is_file():
            fail("database_unavailable", "宿主数据库不可用。")
        self.blob_bytes, self.message_chars = blob_bytes, message_chars

    def open(self, seconds):
        db = sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True, factory=HistoryConnection, timeout=min(0.1, seconds))
        db.row_factory = sqlite3.Row
        try:
            journal = any(db.execute(f"PRAGMA table_info({name})").fetchone()
                          for name in ("conversations_v3", "conversation_events"))
            schema = REQUIRED | (JOURNAL if journal else LEGACY)
            db.execute("PRAGMA cache_size=-1024")
            db.execute("SELECT key FROM json_each('[]')").fetchall()
            for table, required in schema.items():
                columns = {r[1] for r in db.execute(f"PRAGMA table_info({table})")}
                if not required <= columns:
                    fail("schema_unsupported", "宿主历史表结构不兼容，已拒绝读取。")
            if journal:
                db.execute(MAIN_SESSIONS)
                db.sessions = "history_main_sessions"
            db.execute("PRAGMA query_only=ON")
            version = db.execute("PRAGMA schema_version").fetchone()[0]
            stat = self.path.stat()
            generation = [stat.st_dev, stat.st_ino, version]
            allowed_functions = {"substr", "length", "max", "count", "json_valid", "json_array_length", "coalesce", "like", "glob"}
            allowed_tables = {*schema, db.sessions, "json_each", "sqlite_master"}

            def authorize(op, a, b, database, trigger):
                if op in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_RECURSIVE):
                    return sqlite3.SQLITE_OK
                if a in {"preferences", "conversations_v3"} and trigger != "history_main_sessions":
                    return sqlite3.SQLITE_DENY
                if op == sqlite3.SQLITE_FUNCTION and b == "json_extract" and trigger == "history_main_sessions":
                    return sqlite3.SQLITE_OK
                if op == sqlite3.SQLITE_READ and a in allowed_tables:
                    return sqlite3.SQLITE_OK
                if op == sqlite3.SQLITE_FUNCTION and (b or a or "").lower() in allowed_functions:
                    return sqlite3.SQLITE_OK
                if op == sqlite3.SQLITE_TRANSACTION and a in {"BEGIN", "ROLLBACK", "COMMIT"}:
                    return sqlite3.SQLITE_OK
                return sqlite3.SQLITE_DENY
            db.set_authorizer(authorize)
            end = time.monotonic() + seconds
            db.set_progress_handler(lambda: int(time.monotonic() >= end), 1000)
            db.execute("BEGIN")
            return db, generation, end
        except BaseException:
            db.close()
            raise

    def run(self, request):
        seconds = min(15.0, max(0.001, float(request.get("seconds", 5))))
        db, generation, deadline = self.open(seconds)
        try:
            op = request["op"]
            expected = request.get("generation")
            if expected is not None and expected != generation:
                fail("stale", "数据库结构或文件已变化，请重新查询。")
            if op == "catalog_private":
                return {**self.private_catalog(db, request), "generation": generation}
            source = Source.parse(request["source"])
            if op == "start":
                reply = self.start(db, source, request)
            elif op == "page":
                reply = self.group_page(db, source, request, deadline) if source.kind == "GroupMessage" else self.ai_page(db, source, request, deadline)
            elif op == "context":
                reply = self.context(db, source, request, deadline)
            else:
                fail("invalid_request", "不支持的读取操作。")
            reply["generation"] = generation
            return reply
        except sqlite3.OperationalError as exc:
            if "interrupted" in str(exc):
                raise QueryError("timeout", "读取时间已耗尽。") from exc
            if "locked" in str(exc) or "busy" in str(exc):
                raise QueryError("database_busy", "数据库暂时无法读取，请稍后重试。") from exc
            raise QueryError("read_failed", "历史读取接口或数据格式不兼容，已停止。") from exc
        except (sqlite3.DatabaseError, ValueError, TypeError, KeyError, OverflowError) as exc:
            raise QueryError("invalid_history", "历史数据或读取参数不兼容。") from exc
        finally:
            db.rollback()
            db.close()

    def private_catalog(self, db, request):
        p = request["platform"]
        prefix = f"{p}:FriendMessage:"
        size = min(200, max(1, int(request.get("limit", 200))))
        allowed = request.get("allowed_sources")
        where = "platform_id=:platform AND substr(user_id,1,:prefix_len)=:prefix"
        args = {"platform": p, "prefix_len": len(prefix), "prefix": prefix,
                "after": request.get("after", ""), "size": size + 1}
        if allowed is not None:
            where += " AND user_id IN (SELECT value FROM json_each(:allowed))"
            args["allowed"] = json.dumps(allowed)
        upper = request.get("upper")
        if upper is None:
            upper = db.execute(f"SELECT max(inner_conversation_id) FROM {db.sessions} WHERE {where}", args).fetchone()[0] or 0
        args["upper"] = upper
        records = db.execute(f"""SELECT user_id,max(updated_at) AS updated_at FROM {db.sessions}
            WHERE {where} AND inner_conversation_id<=:upper AND user_id>:after
            GROUP BY user_id ORDER BY user_id LIMIT :size""", args).fetchall()
        sessions = []
        for row in records[:size]:
            try:
                source = Source.parse(row["user_id"])
                if source.kind == "FriendMessage" and source.platform == p:
                    sessions.append({"source": source.key, "conversation_updated_at": row["updated_at"]})
            except ValueError:
                pass
        return {"sources": [s["source"] for s in sessions], "sessions": sessions,
                "more": len(records) > size, "upper": upper,
                "after": records[min(size, len(records)) - 1]["user_id"] if records else args["after"],
                "scanned": min(size, len(records))}

    def start(self, db, source, request):
        if source.kind == "GroupMessage":
            where, args = group_where(source)
            args.update(end=request["end"], since=request["since"], sample=max(0, min(300, request.get("sample", 0))))
            upper = db.execute(f"SELECT max(id) FROM platform_message_history WHERE {where} AND created_at<:end", args).fetchone()[0] or 0
            count = db.execute(f"SELECT count(*) FROM (SELECT id FROM platform_message_history WHERE {where} AND id<=:upper AND created_at>=:since AND created_at<:end LIMIT :sample)", {**args, "upper": upper}).fetchone()[0] if args["sample"] else 0
            return {"state": {"upper": upper, "before": None, "start": request.get("start", ""), "end": request["end"], "done": not upper},
                    "sampled": count, "frequency_known": count < args["sample"] or count >= 300, "high": count >= 300, "rows": [], "scanned": count}
        upper = db.execute(f"SELECT max(inner_conversation_id) FROM {db.sessions} WHERE platform_id=? AND user_id=?", (source.platform, source.key)).fetchone()[0] or 0
        snapshot = request.get("snapshot_at") or datetime.now(timezone.utc).replace(tzinfo=None).isoformat(" ")
        return {"state": {"upper": upper, "before_conv": None, "before_updated": None,
                "snapshot_at": snapshot, "cid": None, "offset": None, "digest": None,
                "done": not upper}, "rows": [], "scanned": 0}

    def matches(self, row, request):
        terms = request.get("keywords", [])
        sender = request.get("sender", "").casefold()
        return all(t.casefold() in row["text"].casefold() for t in terms) and (
            not sender or sender == row["sender_id"].casefold() or sender in row["sender_name"].casefold())

    def group_record(self, row, source):
        if row["content"] is None:
            return None
        try:
            datetime.fromisoformat(row["created_at"])
            payload = json.loads(row["content"])
            content = payload.get("message", [])
        except (ValueError, TypeError, AttributeError, RecursionError):
            return None
        value = plain(content, self.message_chars + 1)
        if not value:
            return None
        fingerprint = digest([row["id"], row["created_at"], row["sender_id"], row["content"]])
        return {"text": value[:self.message_chars],
                "text_truncated": len(value) > self.message_chars or (isinstance(content, list) and len(content) > 128),
                "sender_id": str(row["sender_id"] or ""),
                "sender_name": str(row["sender_name"] or ""), "role": str(payload.get("type", "user")),
                "time": row["created_at"], "time_basis": "stored_utc", "source_umo": row["user_id"],
                "reference": {"id": row["id"], "hash": fingerprint}}

    def group_select(self, where):
        return f"""SELECT id,substr(user_id,1,512) AS user_id,
          substr(sender_id,1,128) AS sender_id,substr(sender_name,1,128) AS sender_name,
          created_at,CASE WHEN length(CAST(content AS BLOB))<=:blob THEN content END AS content
          FROM platform_message_history WHERE {where}"""

    def group_page(self, db, source, request, deadline):
        state = dict(request["state"])
        if state["done"]:
            return {"state": state, "rows": [], "scanned": 0, "warnings": []}
        where, args = group_where(source)
        args.update(upper=state["upper"], before=state["before"], start=state["start"], end=state["end"],
                    blob=self.blob_bytes, limit=min(50, request["limit"]))
        where += " AND id<=:upper AND (:before IS NULL OR id<:before) AND created_at<:end AND (:start='' OR created_at>=:start)"
        cursor = db.execute(self.group_select(where) + " ORDER BY id DESC LIMIT :limit", args)
        result, skipped, scanned = [], 0, 0
        checked = []
        for row in cursor:
            if time.monotonic() >= deadline:
                fail("timeout", "读取时间已耗尽。")
            scanned += 1
            state["before"] = row["id"]
            if row["created_at"]:
                checked.append(str(row["created_at"]))
            item = self.group_record(row, source)
            if item is None:
                skipped += 1
            elif self.matches(item, request):
                result.append(item)
            if len(result) >= request.get("return_limit", 50):
                break
        if scanned < args["limit"] and len(result) < request.get("return_limit", 50):
            state["done"] = True
        return {"state": state, "rows": result, "scanned": scanned,
                "checked_range": [min(checked), max(checked)] if checked else None,
                "warnings": [f"{skipped} 条记录过大、无文字或格式不兼容，已跳过。"] if skipped else []}

    def journal_content(self, db, owner):
        # Only the latest rebase and subsequent appends belong to live context.
        events = db.execute("""
            SELECT type, version, length(CAST(payload AS BLOB)) AS size,
                   CASE WHEN length(CAST(payload AS BLOB))<=:cap THEN payload END AS body
            FROM conversation_events
            WHERE conversation_ref=:owner AND type IN ('message.appended','context.rebased')
              AND seq>=coalesce((SELECT max(seq) FROM conversation_events
                  WHERE conversation_ref=:owner AND type='context.rebased'), 0)
            ORDER BY seq""", {"owner": owner, "cap": self.blob_bytes})
        remaining = self.blob_bytes
        messages = []
        try:
            for event in events:
                if event["version"] != 1 or event["body"] is None:
                    return None
                remaining -= event["size"]
                if remaining < 0:
                    return None
                payload = json.loads(event["body"])
                if event["type"] == "context.rebased":
                    entries = payload["messages"]
                elif payload.get("include_in_context", True):
                    entries = [payload]
                else:
                    continue
                for entry in entries:
                    message = entry["message"]
                    if message.get("_no_save"):
                        continue
                    parts = message.get("content")
                    if isinstance(parts, list):
                        message["content"] = [part for part in parts
                                              if not isinstance(part, dict) or not part.get("_no_save")]
                    messages.append(message)
            return json.dumps(messages, ensure_ascii=False, separators=(",", ":"))
        except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
            return None

    def ai_document(self, db, source, cid):
        if db.sessions == "history_main_sessions":
            owner = db.execute("""SELECT inner_conversation_id FROM history_main_sessions
                WHERE platform_id=? AND user_id=? AND conversation_id=?""",
                (source.platform, source.key, cid)).fetchone()
            return {"content": self.journal_content(db, owner[0])} if owner else None
        row = db.execute("""SELECT inner_conversation_id,conversation_id,updated_at,
          length(CAST(content AS BLOB)) AS size,
          CASE WHEN length(CAST(content AS BLOB))<=? THEN content END AS content
          FROM conversations WHERE platform_id=? AND user_id=? AND conversation_id=?""",
                         (self.blob_bytes, source.platform, source.key, cid)).fetchone()
        return row

    def ai_record(self, raw, index, cid, source, doc_hash, bot_id="bot"):
        try:
            item = json.loads(raw) if isinstance(raw, str) else None
        except (ValueError, RecursionError):
            return None
        if not isinstance(item, dict) or item.get("role") not in {"user", "assistant"}:
            return None
        original = item.get("content")
        content = plain(original, self.message_chars + 1)
        if not content:
            return None
        return {"text": content[:self.message_chars],
                "text_truncated": len(content) > self.message_chars or (isinstance(original, list) and len(original) > 128),
                "sender_id": source.peer if item["role"] == "user" else bot_id,
                "sender_name": "" if item["role"] == "user" else "机器人",
                "role": item["role"], "time": None, "time_basis": "unknown", "source_umo": source.key,
                "conversation_id": cid,
                "reference": {"cid": cid, "index": index, "hash": doc_hash}}

    def ai_page(self, db, source, request, deadline):
        state = dict(request["state"])
        rows, warnings, scanned = [], [], 0
        limit = min(50, request["limit"])
        while not state["done"] and scanned < limit and len(rows) < request.get("return_limit", 50):
            if time.monotonic() >= deadline:
                fail("timeout", "读取时间已耗尽。")
            if not state["cid"]:
                row = db.execute(f"""SELECT inner_conversation_id,conversation_id,coalesce(updated_at,'') AS modified FROM {db.sessions}
                  WHERE platform_id=? AND user_id=? AND inner_conversation_id<=?
                  AND coalesce(updated_at,'')<=?
                  AND (? IS NULL OR coalesce(updated_at,'')<? OR (coalesce(updated_at,'')=? AND inner_conversation_id<?))
                  ORDER BY coalesce(updated_at,'') DESC,inner_conversation_id DESC LIMIT 1""",
                                 (source.platform, source.key, state["upper"], state["snapshot_at"],
                                  state["before_updated"], state["before_updated"], state["before_updated"], state["before_conv"])).fetchone()
                if row is None:
                    state["done"] = True
                    break
                state.update(cid=row["conversation_id"], before_conv=row["inner_conversation_id"],
                             before_updated=row["modified"], offset=None, digest=None)
            doc = self.ai_document(db, source, state["cid"])
            if doc is None or doc["content"] is None:
                warnings.append("一个旧对话已删除、格式不兼容或超过大小限制，已跳过。")
                state.update(cid=None, offset=None, digest=None)
                scanned += 1  # Charge skipped document inspection against bounded work.
                continue
            raw = doc["content"]
            doc_hash = digest(raw)
            if state["digest"] is not None and state["digest"] != doc_hash:
                fail("stale", "旧对话内容已变化，请重新搜索，避免上下文错位。")
            state["digest"] = doc_hash
            if not db.execute("SELECT json_valid(?)", (raw,)).fetchone()[0]:
                warnings.append("一个旧对话格式不兼容，已跳过。")
                state.update(cid=None, offset=None, digest=None)
                scanned += 1
                continue
            count = db.execute("SELECT json_array_length(?)", (raw,)).fetchone()[0]
            if type(count) is not int:
                count = 0
            if count == 0:
                state.update(cid=None, offset=None, digest=None)
                scanned += 1
                continue
            if state["offset"] is None:
                state["offset"] = count - 1
            cursor = db.execute("SELECT key,value FROM json_each(?) WHERE key<=? AND key>? ORDER BY key DESC",
                                (raw, state["offset"], state["offset"] - (limit - scanned)))
            for entry in cursor:
                scanned += 1
                state["offset"] = entry["key"] - 1
                item = self.ai_record(entry["value"], entry["key"], state["cid"], source, doc_hash, request.get("bot_id", "bot"))
                if item and self.matches(item, request):
                    rows.append(item)
                if len(rows) >= request.get("return_limit", 50):
                    break
            if state["offset"] < 0:
                state.update(cid=None, offset=None, digest=None)
        return {"state": state, "rows": rows, "scanned": scanned, "warnings": warnings}

    def context(self, db, source, request, deadline):
        ref = request["reference"]
        radius = min(5, max(0, int(request.get("radius", 3))))
        rows = []
        if source.kind == "GroupMessage":
            where, args = group_where(source)
            state = request["state"]
            where += " AND id<=:upper AND created_at<:end AND (:start='' OR created_at>=:start)"
            args.update(upper=state["upper"], start=state["start"], end=state["end"], blob=self.blob_bytes,
                        anchor=ref["id"], radius=radius)
            anchor = db.execute(self.group_select(where + " AND id=:anchor"), args).fetchone()
            anchor_item = self.group_record(anchor, source) if anchor else None
            if anchor_item is None or anchor_item["reference"]["hash"] != ref["hash"]:
                fail("stale", "该命中记录已变化或清理，请重新搜索。")
            before = db.execute(self.group_select(where + " AND id<:anchor") + " ORDER BY id DESC LIMIT :radius", args).fetchall()
            after = db.execute(self.group_select(where + " AND id>:anchor") + " ORDER BY id ASC LIMIT :radius", args).fetchall()
            raw_rows = list(reversed(before)) + [anchor] + after
            for row in raw_rows:
                item = self.group_record(row, source)
                if item:
                    rows.append(item)
            scanned = len(raw_rows)
        else:
            doc = self.ai_document(db, source, ref["cid"])
            if doc is None or doc["content"] is None or digest(doc["content"]) != ref["hash"]:
                fail("stale", "旧对话已变化或清理，请重新搜索。")
            start = max(0, ref["index"] - radius)
            entries = db.execute("SELECT key,value FROM json_each(?) WHERE key>=? AND key<=? ORDER BY key",
                                 (doc["content"], start, ref["index"] + radius)).fetchall()
            for row in entries:
                item = self.ai_record(row["value"], row["key"], ref["cid"], source, ref["hash"], request.get("bot_id", "bot"))
                if item:
                    rows.append(item)
            scanned = len(entries)
        return {"rows": rows, "scanned": scanned, "warnings": []}
