"""Discard stale AgentPeers wake prompts before Codex requests a model turn."""

from contextlib import closing
import json
import sqlite3
import stat
import sys
import time

from .addressing import codex_session_key
from .codex_wake import WAKE_TEXTS, chat_id, queue_binary
from .core import state_dir
from .native import AppServer, Unavailable, owned_path


def current_name(chat):
    # Query only metadata for this thread. An unresolved name must leave the wake
    # eligible because a named mailbox can move to a different session.
    thread_id = chat.removeprefix("codex:")
    with AppServer(deadline=time.monotonic() + 5, binary=queue_binary()) as client:
        thread = client.call("thread/read", {"threadId": thread_id, "includeTurns": False})["thread"]
    name = thread["name"]
    if thread["id"] != thread_id or (name is not None and not isinstance(name, str)):
        raise ValueError("Codex did not verify the thread name")
    return name


def unread_for_wake(db, chat, name=None):
    return db.execute(
        "SELECT 1 FROM messages m LEFT JOIN message_routes r ON r.message_id=m.id "
        "WHERE m.read_at IS NULL AND m.recipient<>'' AND "
        "(codex_session_key(m.recipient)=? OR r.recipient_name=? OR EXISTS ("
        "SELECT 1 FROM message_wakes w JOIN wake_signals s ON s.id=w.wake_id "
        "WHERE w.message_id=m.id AND s.chat=?)) LIMIT 1", (chat, name, chat)
    ).fetchone() is not None


def stale_wake(event):
    if (not isinstance(event, dict) or event.get("hook_event_name") != "UserPromptSubmit"
            or event.get("prompt") not in WAKE_TEXTS or not isinstance(event.get("session_id"), str)):
        return False
    try:
        chat = chat_id(event["session_id"])
        root = owned_path(state_dir(), stat.S_ISDIR)
        if root.stat().st_mode & 0o077:
            return False
        path = owned_path(root / "messages.sqlite3", stat.S_ISREG)
        with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True, timeout=0.2)) as db:
            db.create_function("codex_session_key", 1, codex_session_key, deterministic=True)
            if not db.execute("SELECT 1 FROM wake_signals WHERE chat=? LIMIT 1", (chat,)).fetchone():
                return False
            if unread_for_wake(db, chat):
                return False
            named_mail = db.execute(
                "SELECT 1 FROM messages m JOIN message_routes r ON r.message_id=m.id "
                "WHERE m.read_at IS NULL AND m.recipient<>'' AND r.recipient_name IS NOT NULL LIMIT 1"
            ).fetchone()
            if named_mail:
                return not unread_for_wake(db, chat, current_name(chat))
            return True
    except (OSError, sqlite3.Error, Unavailable, ValueError, KeyError, TypeError):
        # Insufficient evidence must never prevent a wake from collecting mail.
        return False


def main():
    try:
        event = json.load(sys.stdin)
    except (OSError, UnicodeError, ValueError):
        return
    if stale_wake(event):
        print(json.dumps({"decision": "block", "reason": "AgentPeers wake already handled."}))
