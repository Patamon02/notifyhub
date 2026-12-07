"""Notifications from the Antigravity Stop lifecycle hook."""

from contextlib import closing
from datetime import datetime
import hashlib
import json
import re
import sqlite3
from pathlib import Path
from urllib.parse import unquote, urlparse

from ..events import Notification
from ..render import shorten, shorten_markdown
from ..transcripts import _read_events


def clean_user_input(text):
    match = re.search(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", text, re.S)
    return match.group(1).strip() if match else text.strip()


def _parse_timestamp(value):
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value or "").strip()
    if not text:
        return 0.0
    text = re.sub(r"(\.\d{6})\d+", r"\1", text).replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return 0.0


def _first_workspace(raw_uris):
    if not raw_uris:
        return "", ""
    try:
        uris = json.loads(raw_uris) if isinstance(raw_uris, str) else raw_uris
    except ValueError:
        return "", ""
    if not isinstance(uris, list) or not uris:
        return "", ""
    first = str(uris[0] or "").strip()
    if not first:
        return "", ""
    parsed = urlparse(first)
    cwd = unquote(parsed.path) if parsed.scheme == "file" else first
    if re.match(r"^/[A-Za-z]:/", cwd):
        cwd = cwd[1:]
    project = Path(cwd.rstrip("/\\")).name if cwd else ""
    return cwd, project


def list_sessions(limit=200):
    """Read historical top-level Antigravity sessions from conversation_summaries.db."""
    path = Path.home() / ".gemini/antigravity/conversation_summaries.db"
    if not path.is_file():
        return {}
    sidecars = [path.with_name(path.name + suffix) for suffix in ("-wal", "-journal")]
    for extra in ("", "&immutable=1"):
        if extra and any(sidecar.exists() for sidecar in sidecars):
            break
        try:
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro" + extra, uri=True, timeout=1)) as db:
                db.row_factory = sqlite3.Row
                available = {row["name"] for row in db.execute("PRAGMA table_info(conversation_summaries)")}
                if "conversation_id" not in available:
                    return {}
                columns = [name for name in (
                    "conversation_id", "title", "last_modified_time", "workspace_uris",
                    "status", "parent_conversation_id", "nesting_depth",
                ) if name in available]
                order = " ORDER BY last_modified_time DESC" if "last_modified_time" in available else ""
                rows = db.execute(f"SELECT {', '.join(columns)} FROM conversation_summaries{order} LIMIT ?", (limit,)).fetchall()
                if extra and any(sidecar.exists() for sidecar in sidecars):
                    break
                discovered = {}
                for row in rows:
                    item = dict(row)
                    session_id = str(item.get("conversation_id") or "").strip()
                    if not session_id:
                        continue
                    if item.get("parent_conversation_id") or (item.get("nesting_depth") or 0) > 0:
                        continue
                    cwd, project = _first_workspace(item.get("workspace_uris"))
                    status = str(item.get("status") or "").removeprefix("CASCADE_RUN_STATUS_").lower() or "idle"
                    discovered[session_id] = {
                        "id": session_id,
                        "title": str(item.get("title") or "").strip() or project or "Antigravity",
                        "project": project,
                        "cwd": cwd,
                        "model": "",
                        "status": status,
                        "updated": _parse_timestamp(item.get("last_modified_time")),
                    }
                return discovered
        except sqlite3.Error:
            continue
    return {}


def session_metadata(conversation, *, include_status=False):
    path = Path.home() / ".gemini/antigravity/conversation_summaries.db"
    sidecars = [path.with_name(path.name + suffix) for suffix in ("-wal", "-journal")]
    for extra in ("", "&immutable=1"):
        if extra and any(sidecar.exists() for sidecar in sidecars):
            break
        try:
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro" + extra, uri=True, timeout=1)) as db:
                db.row_factory = sqlite3.Row
                columns = ["title"]
                if include_status:
                    available = {row["name"] for row in db.execute("PRAGMA table_info(conversation_summaries)")}
                    columns.extend(name for name in ("status", "not_fully_idle", "killed") if name in available)
                row = db.execute(f"SELECT {', '.join(columns)} FROM conversation_summaries WHERE conversation_id = ?",
                                 (conversation,)).fetchone()
                if extra and any(sidecar.exists() for sidecar in sidecars):
                    break
                return dict(row) if row else {}
        except sqlite3.Error:
            continue
    return {}


def turn_text(path):
    first, prompt, answer = "", "", ""
    turn = ""
    if not path:
        return first, prompt, answer, turn
    for item in _read_events(path):
        if not isinstance(item, dict) or item.get("status") != "DONE":
            continue
        content = item.get("content")
        if not isinstance(content, str) or not content.strip():
            continue
        kind = item.get("type")
        if kind == "USER_INPUT":
            first = first or clean_user_input(content)
            prompt, answer = clean_user_input(content), ""
            turn = str(item.get("created_at") or item.get("step_index") or "")
        elif kind == "PLANNER_RESPONSE" and prompt:
            answer = content
    return first, prompt, answer, turn


def parse(payload, config):
    settings = config.get("antigravity", {})
    conversation = str(payload.get("conversationId") or "")
    execution = payload.get("executionNum")
    reason = str(payload.get("terminationReason") or "")
    if (not settings.get("enabled", True) or payload.get("fullyIdle") is not True
            or not conversation or execution is None or not reason):
        return None
    first, recorded_prompt, answer, turn = turn_text(payload.get("transcriptPath"))
    prompt = payload.get("lastUserInput") or recorded_prompt
    if not isinstance(prompt, str):
        prompt = recorded_prompt
    prompt = clean_user_input(prompt)
    include_last_message = settings.get("include_last_message", True)
    if not include_last_message or prompt.strip() != recorded_prompt.strip():
        answer = ""
    workspaces = payload.get("workspacePaths") or []
    cwd = workspaces[0] if isinstance(workspaces, list) and workspaces and isinstance(workspaces[0], str) else ""
    cwd = cwd or str(payload.get("cwd") or "")
    project = Path(cwd).name if cwd else ""
    done = reason.lower() in ("model_stop", "no_tool_call") and not payload.get("error")
    status = "✅ Antigravity 本轮完成" if done else "⚠️ Antigravity 本轮结束"
    digest = hashlib.sha256(prompt.encode()).hexdigest()[:16]
    return Notification(
        source="antigravity", event="Stop", status_text=status, color="green" if done else "orange",
        title=shorten(session_metadata(conversation).get("title") or first or project or "Antigravity", 60), project=project, cwd=cwd,
        session_id=conversation, turn_id=turn or str(execution), model=str(payload.get("modelName") or ""),
        recent_prompt=shorten(prompt, int(settings.get("max_prompt_chars", 160))) if settings.get("include_recent_prompt", True) else "",
        last_message=shorten_markdown(answer, int(settings.get("max_message_chars", 600))),
        include_last_message=include_last_message,
        include_session_id=settings.get("include_session_id", False),
        dedupe_key=f"antigravity:{conversation}:{turn or execution}:{digest}",
        extra_lines=["[在 Antigravity 继续会话](https://antigravity.google.com/)"] if settings.get("remote_control_link", False) else [],
        full_answer=answer.strip(),
    )
