"""Discard stale AgentPeers wake prompts before Codex requests a model turn."""

from contextlib import closing
import json
import sqlite3
import stat
import sys
import time

from .addressing import codex_session_key
from .codex_wake import QUEUE_SHARE_WINDOW, WAKE_TEXTS, chat_id, queue_binary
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


# A queued reminder can collect work shared by several sends. Ordinary
# unread mail has no wake reservation and must not keep that reminder alive.
WAKE_MAIL = (
    "WITH wake_mail AS ("
    "SELECT m.recipient,r.recipient_name,s.chat AS wake_chat FROM wake_signals s "
    "JOIN message_wakes w ON w.wake_id=s.id JOIN messages m ON m.id=w.message_id "
    "LEFT JOIN message_routes r ON r.message_id=m.id "
    "WHERE m.read_at IS NULL AND m.recipient<>'' "
    "AND s.state IN ('queueing','queued','uncertain','link_failed','link_uncertain') "
    "UNION ALL "
    "SELECT m.recipient,r.recipient_name,NULL FROM wake_mailbox_visibility v "
    "JOIN messages m ON m.id=v.message_id LEFT JOIN message_routes r ON r.message_id=m.id "
    "WHERE m.read_at IS NULL AND m.recipient<>'' AND v.visible_at>? "
    "AND NOT EXISTS (SELECT 1 FROM message_wakes w WHERE w.message_id=m.id)) "
)


def unread_for_wake(db, chat, name=None):
    # The sender records visibility before checking whether it can reuse the
    # queued reminder. It may still be establishing the link as the hook runs.
    return db.execute(
        WAKE_MAIL + "SELECT 1 FROM wake_mail WHERE "
        "wake_chat=? OR codex_session_key(recipient)=? OR recipient_name=? LIMIT 1",
        (time.time() - QUEUE_SHARE_WINDOW, chat, chat, name),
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
        with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=rw", uri=True, timeout=0.2)) as db:
            db.create_function("codex_session_key", 1, codex_session_key, deterministic=True)
            # Serialize the decision with the sender's pending-wake join.
            # Hold the lock only for mailbox reads, never for a native lookup.
            with db:
                db.execute("BEGIN IMMEDIATE")
                if not db.execute("SELECT 1 FROM wake_signals WHERE chat=? LIMIT 1", (chat,)).fetchone():
                    return False
                if unread_for_wake(db, chat):
                    return False
                named_mail = db.execute(
                    WAKE_MAIL + "SELECT 1 FROM wake_mail WHERE recipient_name IS NOT NULL LIMIT 1",
                    (time.time() - QUEUE_SHARE_WINDOW,),
                ).fetchone()
                if not named_mail:
                    return True
            name = current_name(chat)
            with db:
                db.execute("BEGIN IMMEDIATE")
                return not unread_for_wake(db, chat, name)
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
