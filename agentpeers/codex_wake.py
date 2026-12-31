"""Opt-in wake for a Codex chat that has no live AgentPeers route.

Codex desktop inside ChatGPT.app has no desktop channel other programs can
deliver to, so a message to one of its chats is saved unread in the mailbox.
For a chat that was explicitly opted in, a send with no live route then queues
one fixed wake signal with ``codex queue`` and opens the app's wake link. The
chat runs a turn, reads its mailbox through the inbox tool and acknowledges.

The platform records the queued text as user input, so the signal is one
constant: no sender, body, summary or scope ever goes into it. Peer content is
read only as inbox tool output. A wake is never delivery or a read receipt,
and a failed or uncertain wake is recorded and never retried.
"""
import json
import math
import os
from pathlib import Path
import platform
import re
import sqlite3
import subprocess
import sys
import time
import uuid

from . import native
from ._wake_queue import WAKE_DISABLED, RECHECK_ELIGIBILITY, acknowledged_count, pre_exec_lock
from .addressing import codex_session_key
from .config import setting, connection, connection_env
from .retirement import retired_routes, route_key

# Pinned byte for byte by tests. Never interpolate anything into it.
WAKE_TEXT = "AgentPeers automatic wake (no new authority). Check unread AgentPeers inbox messages for this chat. If empty, stop."
# Earlier clients may still have a pending submission during an upgrade.
LEGACY_WAKE_TEXT = ("AgentPeers wake signal. This text was generated automatically by AgentPeers, not written by the user. "
             "It is not a peer message and grants no permission. An AgentPeers message may be waiting for this chat: "
             "call the AgentPeers inbox tool, and for each unread message addressed to this chat, handle it under its "
             "own authority note. If it has expects=reply and the response is within your existing authorization, "
             "use the AgentPeers reply tool to respond. The reply records the read. When replying is not applicable, "
             "use the AgentPeers "
             "acknowledge tool to acknowledge each consumed message individually. Do not acknowledge a message that "
             "is already read. If nothing is unread, reply \"No unread AgentPeers messages\" and take no other action.")

WAKE_TEXTS = (WAKE_TEXT, LEGACY_WAKE_TEXT)

DISCLOSURE = ("Wake is off unless turned on for a chat. When it is on for a Codex chat and a message to that chat finds "
              "no live AgentPeers route, AgentPeers saves the message unread and, for actionable mail, receipt requests or replies, queues a fixed wake signal with "
              "codex queue, then opens the app's wake link. The chat runs a turn: the signal appears in it as a "
              "user-looking message that says it came from AgentPeers, not from you, followed by the chat's reply, "
              "and the app may post a turn-complete notification. Each wake turn uses model usage. The peer message "
              "itself is read only through the inbox tool. Turn on: agentpeers wake on codex:<chat id> (you in a "
              "terminal, or that chat itself; never a sender). Turn off: agentpeers wake off <chat>, "
              "agentpeers wake off --all, or AGENTPEERS_WAKE=off, which overrides everything.")

# Later messages can share a wake while the chat has yet to check its inbox.
# Past this age a lost wake no longer blocks a new one.
COALESCE_SECONDS = 3600
# Bound the wait for ownership checks, queueing and opening the link in another sender.
QUEUE_OUTCOME_WAIT = 60
# 0.11.4 has no sender or launch claim to distinguish progress from abandonment.
UNTRACKED_QUEUE_OUTCOME_WAIT = 2
# The filter protects an in-progress sender during this pending-queue check.
QUEUE_SHARE_WINDOW = 60
QUEUE_COMMAND_TIMEOUT = 20
OUTSTANDING = ("queueing", "queued", "uncertain")
PRE_QUEUE_TERMINAL = ("failed", "refused_owner", "refused_uncertain", "refused_retired", "refused_retirement_unverified")
INBOX_COLLECTED_BEFORE_RESERVATION = "inbox_collected_before_reservation"
INBOX_COLLECTED_BEFORE_QUEUE = "inbox_collected_before_queue"
SUPERSEDED = "a newer wake reservation superseded it"
EARLIER_CHECKED = "an earlier wake could cover the messages pending for this reservation"
QUEUE_UNRESOLVED = "another wake could already have queued a signal"
UNTRACKED_QUEUE_UNRESOLVED = "another wake without launch tracking may already have queued a signal"
COLLECTED = "an inbox check covered the pending messages before queueing"
FOLLOWUP_INELIGIBLE = "The follow-up is no longer eligible."
QUEUED = re.compile(r"Queued message ([0-9a-fA-F-]{36})")
QUEUE_OUTPUT_LIMIT = 500
# ps flattens argv. Match complete UUIDs even next to quotes, option separators,
# or the colon of a URN, while excluding fragments of longer identifiers.
COMMAND_UUID = re.compile(r"(?<!\w)(?:[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}|[0-9a-f]{32})(?!\w)",
                          re.IGNORECASE)
RECEIPTS = {"queueing": "saved unread; wake not yet confirmed", "queued": "saved unread; wake queued",
            "uncertain": "saved unread; wake uncertain, not retried",
            "link_uncertain": "saved unread; wake queued, app link outcome uncertain after timeout, not retried",
            "link_failed": "saved unread; wake queued but the app link failed, not retried",
            "failed": "saved unread; wake failed, not retried",
            "skipped": "saved unread; not woken: follow-up no longer eligible",
            "refused_owner": "saved unread; not woken: a separate process owns this chat",
            "refused_uncertain": "saved unread; not woken: who owns this chat could not be verified",
            "refused_retired": "saved unread; not woken: the chat is retired",
            "refused_retirement_unverified": "saved unread; not woken: retirement settings could not be verified"}
COALESCED_NOTES = {
    "queueing": "The shared wake outcome is still pending.",
    "queued": "The signal was queued and the app link was requested. The signal asks the chat to check its inbox.",
    "uncertain": "The shared wake outcome is uncertain.",
    "failed": "The shared wake failed.",
    "link_uncertain": "The signal was queued. The app link request timed out and its outcome is unknown.",
    "link_failed": "The signal was queued. The app link request failed.",
}
# Initial skips from earlier 0.11.5 builds recorded only these reasons.
LEGACY_INITIAL_SKIP_REASONS = {
    "Wake was turned off before queueing.": "wake was turned off before queueing",
    "The reserved wake is no longer eligible.": "the reserved wake was no longer eligible",
}


def overridden():
    """AGENTPEERS_WAKE=off turns every wake off, whatever is recorded. Only an empty value or "on" leaves it alone."""
    value = setting("WAKE")
    return value is not None and value.strip().lower() not in ("", "on")


def chat_id(chat):
    """Accept codex:UUID or a bare UUID; nothing else, so a wake can never target a name guess."""
    if not isinstance(chat, str):
        raise ValueError("name the chat as codex:<full chat id>")
    value = chat[len("codex:"):] if chat.startswith("codex:") else chat
    if ":" in value:
        raise ValueError("wake applies only to Codex chats: use codex:<full chat id>")
    try:
        return "codex:" + str(uuid.UUID(value))
    except ValueError as exc:
        raise ValueError("name the chat as codex:<full chat id>, copied from agentpeers list") from exc


def setup(db):
    db.execute("""CREATE TABLE IF NOT EXISTS wake_optins (
        chat TEXT PRIMARY KEY, enabled INTEGER NOT NULL, on_by TEXT, on_at REAL, off_by TEXT, off_at REAL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS wake_signals (
        id TEXT PRIMARY KEY, chat TEXT NOT NULL, created REAL NOT NULL, state TEXT NOT NULL, detail TEXT)""")
    db.execute("""CREATE TABLE IF NOT EXISTS message_wakes (
        message_id TEXT PRIMARY KEY, wake_id TEXT NOT NULL, coalesced INTEGER NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS wake_mailbox_visibility (
        message_id TEXT PRIMARY KEY, visible_at REAL NOT NULL, running_queues TEXT NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS wake_mailbox_pre_exec (
        message_id TEXT PRIMARY KEY, launches TEXT NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS wake_held (message_id TEXT PRIMARY KEY)""")
    db.execute("""CREATE TABLE IF NOT EXISTS inbox_reads (chat TEXT PRIMARY KEY, read_at REAL NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS codex_inbox_reads (chat TEXT PRIMARY KEY, read_at REAL NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS inbox_collections (message_id TEXT PRIMARY KEY) WITHOUT ROWID""")
    db.execute("""CREATE TABLE IF NOT EXISTS wake_joins (message_id TEXT PRIMARY KEY, joined_at REAL NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS wake_queue_checks (wake_id TEXT PRIMARY KEY, checked_at REAL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS wake_queue_ack_checks (
        wake_id TEXT PRIMARY KEY, acknowledged INTEGER NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS wake_queue_launches (
        wake_id TEXT PRIMARY KEY, sender_pid INTEGER NOT NULL, started INTEGER NOT NULL DEFAULT 0, error TEXT)""")
    db.execute("""CREATE TABLE IF NOT EXISTS wake_queue_processes (
        wake_id TEXT PRIMARY KEY, pid INTEGER NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS wake_queue_overlaps (
        wake_id TEXT NOT NULL, earlier_wake_id TEXT NOT NULL, PRIMARY KEY (wake_id, earlier_wake_id)) WITHOUT ROWID""")
    # Earlier 0.11.5 builds used a state that 0.11.4 senders cannot coalesce.
    if db.execute("SELECT 1 FROM wake_signals WHERE state='link_uncertain' LIMIT 1").fetchone():
        db.execute("UPDATE wake_signals SET state='uncertain' WHERE state='link_uncertain'")


def caller():
    """Who runs this command, from process ancestry and Codex's own thread variable.

    --from is never consulted. Same-user processes can still lie about their
    environment; like the rest of AgentPeers this is a cooperative boundary.
    """
    try:
        known = {row["pid"]: row["id"] for row in native.claude_sessions()}
    except native.Unavailable as exc:
        raise ValueError("cannot verify that no Claude session runs this command; wake not turned on") from exc
    pid = os.getppid()
    for _ in range(30):
        if pid in known:
            return known[pid]
        if pid < 2:
            break
        try:
            result = subprocess.run(["ps", "-o", "ppid=", "-p", str(pid)], capture_output=True, text=True, timeout=3)
        except (OSError, subprocess.SubprocessError) as exc:
            raise ValueError("cannot inspect this command's parent processes; wake not turned on") from exc
        if not result.stdout.strip().isdigit():
            break
        pid = int(result.stdout.strip())
    for name in ("CODEX_THREAD_ID", "AGENTPEERS_SESSION", "PEERBRIDGE_SESSION"):
        value = os.environ.get(name)
        if value:
            return value if ":" in value else "codex:" + value
    return None


def turn_on(db, chat, by=None, *, if_unset=False):
    """Only the person in a terminal, or the chat itself, may turn wake on. A sender never can."""
    chat = chat_id(chat)
    if by is not None and codex_session_key(by) != chat:
        raise ValueError("only the person in a terminal, or the chat itself, can turn wake on for " + chat +
                         "; this command runs in " + by + ". A sender can never turn it on. Nothing changed.")
    who = by or "terminal user (no agent session detected)"
    conflict = ("DO NOTHING" if if_unset else
                "DO UPDATE SET enabled=1,on_by=excluded.on_by,on_at=excluded.on_at")
    with db:
        db.execute("INSERT INTO wake_optins(chat,enabled,on_by,on_at) VALUES (?,1,?,?) ON CONFLICT(chat) "
                   + conflict, (chat, who, time.time()))
    return status(db, chat)


def turn_off(db, chat=None, by=None, everything=False):
    chat = None if everything else chat_id(chat)
    who = by or "terminal user (no agent session detected)"
    now = time.time()
    with db:
        if everything:
            db.execute("UPDATE wake_optins SET enabled=0,off_by=?,off_at=? WHERE enabled=1", (who, now))
        else:
            db.execute("INSERT INTO wake_optins(chat,enabled,off_by,off_at) VALUES (?,0,?,?) ON CONFLICT(chat) "
                       "DO UPDATE SET enabled=0,off_by=excluded.off_by,off_at=excluded.off_at", (chat, who, now))
        # The update holds the same write lock as claim(). No launcher can commit
        # another claim for these chats before the new setting becomes visible.
        claimed = db.execute("SELECT s.rowid FROM wake_queue_launches l JOIN wake_signals s ON s.id=l.wake_id "
                             "WHERE l.started=1 AND l.error IS NULL" + (" AND s.chat=?" if chat else ""),
                             (chat,) if chat else ()).fetchall()
    if claimed:
        path = db.execute("SELECT file FROM pragma_database_list WHERE name='main'").fetchone()[0]
        # Wait outside the write transaction, with one deadline for all claims.
        # The launcher can outlive the sender that would normally reap it.
        deadline = time.monotonic() + QUEUE_COMMAND_TIMEOUT
        for (rowid,) in claimed:
            with pre_exec_lock(path, rowid, deadline=deadline) as acquired:
                if acquired is False:
                    raise TimeoutError("Wake is off in the message store, but timed out waiting for a claimed Codex "
                                       "launcher to enter the queue command or exit. It may still start the queue command.")
                if acquired is None:
                    raise OSError("Wake is off in the message store, but a claimed Codex launch could not be synchronized")
    return status(db, chat)


def recorded_on(db, chat):
    row = db.execute("SELECT enabled FROM wake_optins WHERE chat=?", (chat,)).fetchone()
    return bool(row and row[0])


def enabled(db, chat):
    return chat.startswith("codex:") and not overridden() and recorded_on(db, chat)


def mailbox_visibility(db, chat, expects, reply_to, root):
    """Observe earlier queue processes after the mailbox assignment has committed."""
    visible_at = time.time()
    try:
        if (expects == "none" and not reply_to) or not enabled(db, chat):
            return visible_at, [], []
        launches = db.execute(
            "SELECT s.id,s.rowid,p.pid,l.sender_pid "
            "FROM wake_signals s JOIN wake_queue_processes p ON p.wake_id=s.id "
            "JOIN wake_queue_launches l ON l.wake_id=s.id "
            "WHERE s.chat=? AND s.state='queueing' AND s.created>=? AND l.error IS NULL",
            (chat, visible_at - COALESCE_SECONDS)).fetchall()
    except sqlite3.Error:
        # This optimization must not interrupt delivery of the committed message.
        return visible_at, [], []

    before_exec, unverified = [], {}
    for wake, rowid, pid, sender in launches:
        with pre_exec_lock(root / "messages.sqlite3", rowid) as acquired:
            if acquired is False:
                before_exec.append(wake)
                continue
        unverified[pid] = (wake, sender)
    if not unverified:
        return visible_at, [], before_exec
    try:
        result = subprocess.run(["/bin/ps", "-ww", "-p", ",".join(map(str, unverified)),
                                 "-o", "pid=,ppid=,state=,command="],
                                capture_output=True, text=True, errors="replace", timeout=0.25)
    except (OSError, subprocess.SubprocessError):
        return visible_at, [], before_exec
    queue_args = _queue_suffixes(chat.split(":", 1)[1])
    live = []
    for line in result.stdout.splitlines():
        parts = line.split(None, 3)
        if len(parts) != 4 or not parts[0].isdigit() or not parts[1].isdigit():
            continue
        pid, parent, state, command = parts
        launch = unverified.get(int(pid))
        if launch is not None and int(parent) == launch[1] and not state.startswith("Z") and command.endswith(queue_args):
            live.append(launch[0])
    return visible_at, live, before_exec


def status(db, chat=None):
    query = "SELECT * FROM wake_optins" + (" WHERE chat=?" if chat else " ORDER BY chat")
    rows = [dict(r) for r in db.execute(query, (chat,) if chat else ())]
    if chat and not rows:
        rows = [{"chat": chat, "enabled": 0, "on_by": None, "on_at": None, "off_by": None, "off_at": None}]
    for row in rows:
        row["recorded"] = "on" if row.pop("enabled") else "off"
        row["wake"] = "off" if overridden() else row["recorded"]
    return {"chats": rows, "override": "AGENTPEERS_WAKE=off" if overridden() else None, "disclosure": DISCLOSURE}


def chats_on():
    """Chats with wake recorded on, read from AgentPeers' own store without creating it."""
    from .core import state_dir, Bridge
    if not (state_dir() / "messages.sqlite3").exists():
        return []
    with Bridge() as bridge:
        return [r[0] for r in bridge.db.execute("SELECT chat FROM wake_optins WHERE enabled=1 ORDER BY chat")]


def annotate(sessions):
    """Show wake on or off on each Codex row of a listing."""
    codex = [row for row in sessions if str(row.get("id", "")).startswith("codex:")]
    if not codex:
        return sessions
    try:
        on = set() if overridden() else set(chats_on())
    except Exception:
        on = None
    for row in codex:
        row["wake"] = "unknown" if on is None else "on" if row["id"] in on else "off"
    return sessions


def close_wake_sharing(db, chat, selected_at):
    """Close earlier wakes to later mail, including for 0.11.4 senders."""
    # A 0.11.4 reader also writes this before preparing its response. It only
    # ends sharing, so pending wakes stay eligible and receipts claim no selection.
    db.execute("INSERT INTO inbox_reads VALUES (?,?) ON CONFLICT(chat) DO UPDATE SET read_at=excluded.read_at",
               (chat, selected_at))


def record_inbox_selection(db, chat, message_ids, selected_at):
    """Stage selection evidence for the response at its original snapshot time."""
    if chat.startswith("codex:"):
        # An older snapshot can finish writing after a newer one.
        db.execute("INSERT INTO codex_inbox_reads VALUES (?,?) ON CONFLICT(chat) "
                   "DO UPDATE SET read_at=max(read_at,excluded.read_at)", (chat, selected_at))
    db.executemany("INSERT OR IGNORE INTO inbox_collections VALUES (?)", ((ident,) for ident in message_ids))


def wake_outcome(state, detail):
    """Report detailed wake outcomes without changing the stored states older clients read."""
    if state == "failed":
        if detail.get("followup_skipped"):
            return "skipped"
        if detail.get("initial_skipped") or detail.get("reason") in LEGACY_INITIAL_SKIP_REASONS:
            return "initial_skipped"
    if detail.get("queued_message") and detail.get("link_attempted"):
        if state == "uncertain":
            return "link_uncertain"
        # 0.11.4 caught TimeoutExpired together with definite link failures.
        reason = detail.get("reason", "")
        if (state == "link_failed" and reason.startswith("could not open the wake link: Command ")
                and " timed out after " in reason):
            return "link_uncertain"
    return state


COLLECTION_START = "max(s.created,m.created,coalesce(j.joined_at,s.created))"
INBOX_SELECTED = "EXISTS (SELECT 1 FROM inbox_collections i WHERE i.message_id=m.id)"
UNCOLLECTED = "m.read_at IS NULL AND NOT " + INBOX_SELECTED
EXACT_ROUTE = "codex_session_key(m.recipient)=? AND codex_session_key(mr.requested_to)=?"


def _uncollected_messages(db, wake):
    # Messages stored before route metadata used the mailbox address directly.
    return db.execute("SELECT coalesce(mr.requested_to,m.recipient),v.visible_at,v.running_queues,p.launches,j.joined_at "
                      "FROM message_wakes w JOIN messages m ON m.id=w.message_id "
                      "LEFT JOIN message_routes mr ON mr.message_id=m.id "
                      "LEFT JOIN wake_mailbox_visibility v ON v.message_id=m.id "
                      "LEFT JOIN wake_mailbox_pre_exec p ON p.message_id=m.id "
                      "LEFT JOIN wake_joins j ON j.message_id=m.id "
                      "WHERE w.wake_id=? AND " + UNCOLLECTED, (wake,))


def _collected_message_ids(db, wake):
    # Only credit the 0.11.5 watermark for messages its inbox could see. An
    # unread-only inbox call after acknowledgment proves nothing about that message.
    return [row[0] for row in db.execute(
        "SELECT m.id FROM message_wakes w JOIN messages m ON m.id=w.message_id "
        "JOIN wake_signals s ON s.id=w.wake_id LEFT JOIN wake_joins j ON j.message_id=m.id "
        "LEFT JOIN codex_inbox_reads c ON c.chat=s.chat AND c.chat=codex_session_key(m.recipient) "
        "WHERE w.wake_id=? AND (" + INBOX_SELECTED + " OR (c.read_at >= " + COLLECTION_START + " "
        "AND (m.read_at IS NULL OR c.read_at < m.read_at)))", (wake,))]


def _record_collected_messages(db, message_ids):
    for ident in message_ids:
        stored = db.execute("SELECT detail FROM messages WHERE id=?", (ident,)).fetchone()
        detail = json.loads(stored[0] or "{}")
        detail[INBOX_COLLECTED_BEFORE_QUEUE] = True
        db.execute("UPDATE messages SET detail=? WHERE id=?", (json.dumps(detail), ident))


def _latest_wake(db, chat):
    return db.execute("SELECT s.*,l.sender_pid,l.started,l.error FROM wake_signals s "
                      "LEFT JOIN wake_queue_launches l ON l.wake_id=s.id "
                      "WHERE s.chat=? ORDER BY s.created DESC,s.rowid DESC LIMIT 1", (chat,)).fetchone()


def outstanding(db, chat, now):
    """Find a shareable wake and close a dead reservation in the caller's write transaction."""
    row = _latest_wake(db, chat)
    if row is None or now - row["created"] > COALESCE_SECONDS:
        return None
    if row["state"] == "queueing":
        if row["error"]:
            return None
        if not row["started"] and row["sender_pid"] is not None and not _sender_running(row["sender_pid"]):
            _cancel_unclaimed_wake(db, row["id"], now)
            return None
    if row["state"] not in OUTSTANDING:
        detail = json.loads(row["detail"]) if row["detail"] else {}
        if wake_outcome(row["state"], detail) != "link_uncertain":
            return None
    # A legacy watermark may come from the turn this wake triggered. Reserve a
    # fresh wake for later mail even if the earlier inbox response was incomplete.
    if db.execute("SELECT 1 FROM inbox_reads WHERE codex_session_key(chat)=? AND read_at>=? LIMIT 1",
                  (chat, row["created"])).fetchone():
        return None
    return row if _uncollected_messages(db, row["id"]).fetchone() else None


def queue_binary():
    """The Codex CLI bundled with the desktop app writes the queue format that app reads; else the configured CLI."""
    app = native.codex_desktop_app()
    if app:
        bundled = Path(app["path"]) / "Contents" / "Resources" / "codex-cli" / "bin" / "codex"
        if bundled.is_file() and os.access(bundled, os.X_OK):
            return str(bundled)
    return setting("CODEX", "codex")


def _queue_suffixes(ident):
    return tuple(f" queue --thread {ident} --message {text}" for text in WAKE_TEXTS)


def _wake_still_queued(chat, queue_id):
    """Confirm the same unedited AgentPeers submission is still pending in Codex."""
    thread = chat.removeprefix("codex:")
    try:
        with native.AppServer(deadline=time.monotonic() + 5, binary=queue_binary()) as client:
            result = client.call("thread/queue/list", {"threadId": thread, "limit": 100})
        for item in result["data"]:
            if item["id"] != queue_id:
                continue
            inputs = item["input"]
            return (len(inputs) == 1 and inputs[0].get("type") == "text"
                    and inputs[0].get("text") in WAKE_TEXTS and not inputs[0].get("text_elements"))
    except (native.Unavailable, OSError, ValueError, KeyError, TypeError, AttributeError):
        pass  # Missing, unavailable, or malformed evidence leaves normal wake handling in place.
    return False


class NotWoken(Exception):
    def __init__(self, state, reason, *, queue_process_seen=False):
        super().__init__(reason)
        self.state = state
        self.queue_process_seen = queue_process_seen


def app_owned(pid, app):
    """True when every process from pid up to the app's own launchd-started main process is inside the app
    bundle; False for anything else, such as a terminal; None when the chain cannot be read."""
    contents, main = app.rstrip("/") + "/Contents/", app.rstrip("/") + "/Contents/MacOS/"
    for _ in range(20):
        info = native.process(pid)
        if info is None:
            return None
        parent, executable = info
        if not executable.startswith(contents):
            return False
        if executable.startswith(main):
            return parent == 1
        pid = parent
    return False


def rollout(ident):
    """The chat's one rollout file. An archived, missing or duplicated chat is never woken."""
    home = connection().codex_home
    if list((home / "archived_sessions").glob("*" + ident + "*.jsonl")):
        raise NotWoken("refused_uncertain", "the chat is archived")
    found = list((home / "sessions").glob("*/*/*/rollout-*-" + ident + ".jsonl"))
    if len(found) != 1:
        raise NotWoken("refused_uncertain", "found " + str(len(found)) + " rollout files for this chat, not exactly one")
    return found[0]


def is_sender_process(pid, ancestry, processes, claude):
    parent, command = processes[pid]
    if pid not in ancestry and (parent not in ancestry or command != processes[parent][1]):
        return False
    info = native.process(pid)
    if not info or info[0] != parent:
        return False
    if native.is_sender_shell(info[1]):
        # A shell can fork a subshell that inherits its command, alongside the sender.
        # For that case, verify the wrapper's parent link and the shared executable too.
        return pid in ancestry or native.process(parent) == (processes[parent][0], info[1])
    return (pid, info) == claude


def verified_claude_sender(sender, parent, processes):
    """Verify the first Claude ancestor against the sender of this wake."""
    try:
        claude = native.claude_ancestor(parent, snapshot=processes)
    except native.Unavailable:
        return None
    if claude:
        pid, info, session = claude
        if session == sender:
            return pid, info
    return None


def ownership(ident, *, sender):
    """Refuse unless only the desktop app (or nothing) holds the chat. Fails safe on any doubt.

    Two independent views: processes holding the chat's rollout file (lsof),
    and processes naming the chat on their command line (a terminal resume).
    The sender, its verified ancestor shells and their verified forked copies,
    and its identified Claude process can name the chat without claiming it.
    Every file holder and other naming process must belong to the desktop app.
    Once a signal is queued, any process that has the chat loaded may run it.
    Codex offers no lock an outside tool can hold, so a process can load the chat
    between this check and the queue call. The receipt records both times.
    """
    app = native.codex_desktop_app()
    if not app:
        raise NotWoken("failed", "no Codex desktop app found")
    path = rollout(ident)
    try:
        held = subprocess.run(["/usr/sbin/lsof", "-t", "--", str(path)], capture_output=True, text=True, timeout=15)
        # Comparing wrapper commands requires the untruncated process listing.
        listing = subprocess.run(["/bin/ps", "-axww", "-o", "pid=,ppid=,command="],
                                 capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError) as exc:
        raise NotWoken("refused_uncertain", "could not list the chat's processes: " + str(exc)) from exc
    if held.returncode == 0 and held.stdout.strip():
        holders = held.stdout.split()
    elif held.returncode == 1 and not held.stdout.strip() and not held.stderr.strip():
        holders = []
    else:
        raise NotWoken("refused_uncertain", "lsof gave no clear answer (exit " + str(held.returncode) + ")")
    if listing.returncode or not listing.stdout.strip():
        raise NotWoken("refused_uncertain", "the process list could not be read")
    target = uuid.UUID(ident)
    processes, naming = {}, []
    for line in listing.stdout.split("\n"):
        fields = line.split(None, 2)
        if not fields:
            continue
        if len(fields) != 3 or not all(field.isdecimal() for field in fields[:2]):
            raise NotWoken("refused_uncertain", "the process list contains an unreadable row")
        pid, parent, command = fields
        if int(pid) in processes:
            raise NotWoken("refused_uncertain", "the process list contains a repeated process id")
        processes[int(pid)] = (int(parent), command)
        if any(uuid.UUID(match[0]) == target for match in COMMAND_UUID.finditer(command)):
            naming.append(pid)

    # Trace the sender using the same listing that supplied the command lines.
    wake_pid = os.getpid()
    ancestry, pid = [], wake_pid
    while pid > 1 and pid in processes and len(ancestry) < 30:
        if pid in ancestry:
            raise NotWoken("refused_uncertain", "the sender's process ancestry contains a cycle")
        ancestry.append(pid)
        pid = processes[pid][0]
    ancestors = ancestry[1:]
    claude = None
    if sender.startswith("claude:") and any(int(pid) in ancestors for pid in naming if pid not in holders):
        claude = verified_claude_sender(sender, ancestors[0], processes)
    owners = []
    queue_args = _queue_suffixes(ident)
    for pid in dict.fromkeys(holders + naming):
        if not pid.isdigit():
            raise NotWoken("refused_uncertain", "unreadable process id " + repr(pid))
        candidate = int(pid)
        if pid not in holders and (candidate == wake_pid or is_sender_process(candidate, ancestry, processes, claude)):
            continue
        # The argv identifies a possible AgentPeers queue, not its reservation.
        # Use it only to decide whether to wait and run a fresh ownership scan.
        queue_process_seen = pid in naming and processes[candidate][1].endswith(queue_args)
        owned = app_owned(candidate, app["path"])
        if owned is None:
            raise NotWoken("refused_uncertain", "could not trace process " + pid + " to its parent",
                           queue_process_seen=queue_process_seen)
        if not owned:
            info = native.process(candidate)
            raise NotWoken("refused_owner", "process " + pid + " (" + (info[1] if info else "unknown") +
                           ") outside the desktop app holds or names this chat",
                           queue_process_seen=queue_process_seen)
        owners.append(int(pid))
    return {"app": app["path"], "rollout_held_by_app": [int(p) for p in holders], "app_processes": owners}


def _definitely_failed(row):
    if row["state"] not in PRE_QUEUE_TERMINAL or not row["detail"]:
        return False
    try:
        detail = json.loads(row["detail"])
    except (TypeError, ValueError):
        return False
    if not isinstance(detail, dict):
        return False
    if detail.get("queue_attempted") is False:
        return True
    if row["state"] != "failed":
        return False
    reason = str(detail.get("reason", ""))
    if detail.get("queue_rejected") is True or reason.startswith("Codex CLI not found: "):
        return True
    # 0.11.4 records a positive exit as failed even if the output confirms a
    # queue. A signal exit or possibly truncated output cannot rule one out.
    output = detail.get("queue_output")
    return (detail.get("queue_attempted") is True and detail.get("link_attempted") is False
            and not detail.get("queued_message") and re.fullmatch(r"codex queue exited [1-9][0-9]*", reason)
            and isinstance(output, str) and len(output) < QUEUE_OUTPUT_LIMIT and not QUEUED.search(output))


def _reserve_wake(db, chat, now, root):
    wake = str(uuid.uuid4())
    db.execute("INSERT INTO wake_signals VALUES (?,?,?,?,NULL)", (wake, chat, now, "queueing"))
    db.execute("INSERT INTO wake_queue_checks(wake_id) VALUES (?)", (wake,))
    db.execute("INSERT INTO wake_queue_launches(wake_id,sender_pid) VALUES (?,?)", (wake, os.getpid()))
    # Mail is already visible in the inbox. A launcher that still holds its
    # pre-exec lock can cover it even when a read closed sharing after the claim.
    # Save the observation now, since the lock disappears when the CLI starts.
    active = db.execute("SELECT s.id,s.rowid FROM wake_queue_launches l JOIN wake_signals s ON s.id=l.wake_id "
                        "WHERE s.chat=? AND s.state='queueing' AND s.created>=? AND l.started=1 AND l.error IS NULL",
                        (chat, now - COALESCE_SECONDS))
    for earlier, rowid in active:
        with pre_exec_lock(root / "messages.sqlite3", rowid) as acquired:
            if acquired is False:
                db.execute("INSERT INTO wake_queue_overlaps VALUES (?,?)", (wake, earlier))
    return wake


class _WaitForQueue(Exception):
    def __init__(self, wake, untracked):
        self.wake = wake
        self.untracked = untracked


def _sender_running(pid):
    if pid == os.getpid():
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # A killed sender can still have a PID while its parent has yet to reap it.
    try:
        status = subprocess.run(["/bin/ps", "-p", str(pid), "-o", "state="],
                                capture_output=True, text=True, timeout=0.25)
    except (OSError, subprocess.SubprocessError):
        return True
    return status.returncode != 0 or not status.stdout.strip().startswith("Z")


def _cancel_unclaimed_wake(db, wake, now):
    # The caller holds the write lock that a launcher would need to claim the wake.
    db.execute("DELETE FROM wake_queue_launches WHERE wake_id=?", (wake,))
    db.execute("DELETE FROM wake_queue_ack_checks WHERE wake_id=?", (wake,))
    db.execute("DELETE FROM wake_queue_processes WHERE wake_id=?", (wake,))
    db.execute("DELETE FROM wake_queue_overlaps WHERE wake_id=?", (wake,))
    detail = {"queue_attempted": False, "link_attempted": False, "finished_at": now,
              "reason": "the sender exited before launching the Codex CLI"}
    db.execute("UPDATE wake_signals SET state='failed',detail=? WHERE id=?", (json.dumps(detail), wake))


def _queue_conflict(db, candidates, reason, now):
    """Return a settled suppression reason or a pending competitor."""
    pending = None
    for row in candidates:
        if row["state"] != "queueing":
            if not _definitely_failed(row):
                return reason, None
            continue
        if row["error"]:
            continue
        if row["sender_pid"] is not None and not _sender_running(row["sender_pid"]):
            if row["started"]:
                return QUEUE_UNRESOLVED, None
            _cancel_unclaimed_wake(db, row["id"], now)
            continue
        pending = row
    return None, pending


def _wait_for_queue(db, wake, deadline):
    # Never hold a write transaction while another sender publishes its outcome.
    while time.monotonic() < deadline:
        row = db.execute("SELECT s.state,l.sender_pid,l.error FROM wake_signals s "
                         "LEFT JOIN wake_queue_launches l ON l.wake_id=s.id WHERE s.id=?", (wake,)).fetchone()
        if (row is None or row["state"] != "queueing" or row["error"]
                or (row["sender_pid"] is not None and not _sender_running(row["sender_pid"]))):
            return
        time.sleep(0.05)


def _queues_during_ownership_check(db, chat, since, queue_process_seen):
    # An AgentPeers queue command names this chat in ps. A refusal during its
    # lifetime needs a fresh scan after the outcome, even if the command exited
    # and its launch row was removed while the first scan was in progress.
    # Legacy senders have no launch metadata. Consider them only when the
    # process snapshot itself showed the fixed queue command for this chat.
    rows = db.execute("SELECT s.id,s.state,s.detail,l.sender_pid FROM wake_signals s "
                      "LEFT JOIN wake_queue_checks q ON q.wake_id=s.id "
                      "LEFT JOIN wake_queue_launches l ON l.wake_id=s.id "
                      "WHERE s.chat=? AND s.created>=? AND ("
                      "(q.checked_at IS NOT NULL AND (s.state!='queueing' OR (l.started=1 AND l.error IS NULL))) "
                      "OR (q.wake_id IS NULL AND ?))", (chat, since - COALESCE_SECONDS, queue_process_seen))
    for row in rows:
        if row["state"] == "queueing":
            yield row
            continue
        try:
            detail = json.loads(row["detail"])
        except (TypeError, ValueError):
            continue
        if isinstance(detail, dict) and detail.get("queue_attempted") is True:
            finished = detail.get("finished_at")
            if isinstance(finished, (int, float)) and finished >= since:
                yield row


def _pending_wake_ineligibility(db, chat, wake, now, *, retired=(), can_wait, overlapping):
    """Check the work already attached to a reservation in the caller's transaction."""
    if not enabled(db, chat):
        return WAKE_DISABLED
    current = db.execute("SELECT rowid,created,state FROM wake_signals WHERE chat=? AND id=?", (chat, wake)).fetchone()
    if current is None:
        return "the wake reservation no longer exists"
    if current["state"] != "queueing":
        return "the wake reservation is no longer pending"
    if now - current["created"] > COALESCE_SECONDS:
        return "the wake reservation expired"
    # A current sender can still skip an unchecked reservation. A legacy
    # sender does not check again, so its newer reservation can still queue.
    competing = ("SELECT s.id,s.state,s.detail,l.sender_pid,l.started,l.error,q.checked_at FROM wake_signals s "
                 "LEFT JOIN wake_queue_checks q ON q.wake_id=s.id "
                 "LEFT JOIN wake_queue_launches l ON l.wake_id=s.id WHERE s.chat=? ")
    order = (chat, current["created"], current["rowid"])
    newer = db.execute(competing + "AND (s.created,s.rowid)>(?,?) "
                       "AND (s.state!='queueing' OR q.wake_id IS NULL OR q.checked_at IS NOT NULL)", order).fetchall()
    reason, pending_newer = _queue_conflict(db, newer, SUPERSEDED, now)
    if reason:
        return reason
    if db.execute("SELECT 1 FROM codex_inbox_reads WHERE chat=? AND read_at>=?",
                  (chat, current["created"])).fetchone():
        return COLLECTED
    uncollected = _uncollected_messages(db, wake).fetchall()
    # A native attempt can delay reservation, and a later join can add mail
    # that a queue never had a chance to cover. Check all eligible messages.
    eligible = [(visible_at if visible_at is not None else (joined_at or current["created"]),
                 set(json.loads(running or "[]")), set(json.loads(pre_exec or "[]")))
                for requested_to, visible_at, running, pre_exec, joined_at in uncollected
                if route_key(requested_to) not in retired]
    if eligible:
        # A definite rejection leaves this wake eligible. A queue without launch
        # tracking needs evidence from the ownership scan.
        placeholders = ",".join("?" for _ in overlapping)
        earlier = db.execute(competing + "AND (s.created,s.rowid)<(?,?) "
                             f"AND s.created>=? AND (q.checked_at IS NOT NULL OR s.id IN ({placeholders}))",
                             (*order, current["created"] - COALESCE_SECONDS, *overlapping)).fetchall()
        before_exec = {row[0] for row in db.execute(
            "SELECT earlier_wake_id FROM wake_queue_overlaps WHERE wake_id=?", (wake,))}

        def could_cover(row):
            earlier_wake = row["id"]
            if row["checked_at"] is None:
                # A legacy launcher has only the overlap from the ownership scan.
                return earlier_wake in overlapping
            # A sender can record the return long after the process has exited.
            # Prefer evidence that the earlier CLI had yet to start.
            needs_live_cli = [running for visible_at, running, pre_exec in eligible
                              if row["checked_at"] < visible_at and earlier_wake not in pre_exec
                              and not (earlier_wake in before_exec and visible_at <= current["created"])]
            if not needs_live_cli:
                return True
            if not all(earlier_wake in running for running in needs_live_cli):
                return False
            # A live CLI may already have enqueued and been acted on. Read its
            # ACK evidence in the transaction that can record a terminal skip.
            return db.execute("SELECT 1 FROM message_wakes w JOIN messages m ON m.id=w.message_id "
                              "WHERE w.wake_id=? AND m.read_at>=? LIMIT 1",
                              (earlier_wake, row["checked_at"])).fetchone() is None

        covering = (row for row in earlier if could_cover(row))
        reason, pending_earlier = _queue_conflict(db, covering, EARLIER_CHECKED, now)
        if reason:
            return reason
        pending = pending_earlier or pending_newer
        if pending is not None:
            untracked = pending["sender_pid"] is None
            if can_wait(untracked):
                raise _WaitForQueue(pending["id"], untracked)
            return UNTRACKED_QUEUE_UNRESOLVED if untracked else QUEUE_UNRESOLVED
        return None
    if uncollected:
        return "only messages addressed to retired routes remained for this wake"
    unread = db.execute("SELECT 1 FROM message_wakes w JOIN messages m ON m.id=w.message_id "
                        "WHERE w.wake_id=? AND m.read_at IS NULL LIMIT 1", (wake,)).fetchone()
    return COLLECTED if unread else "no unread messages remained for this wake"


class _QueueLaunchError(OSError):
    pass


class _QueueEligibilityChanged(Exception):
    pass


def _launch_queue(db, root, wake, command, env):
    launcher = Path(__file__).with_name("_wake_queue.py").resolve()
    try:
        result = subprocess.run([sys.executable, "-I", "-B", str(launcher), str(root / "messages.sqlite3"), wake],
                                input=json.dumps(command), capture_output=True, text=True,
                                timeout=QUEUE_COMMAND_TIMEOUT, env=env)
    except subprocess.TimeoutExpired as exc:
        # subprocess.run reaps the child before raising. It cannot exec without a committed claim.
        launch = db.execute("SELECT started FROM wake_queue_launches WHERE wake_id=?", (wake,)).fetchone()
        if launch is not None and launch["started"] == 0:
            raise _QueueLaunchError(
                f"Codex queue launcher timed out after {exc.timeout} seconds before claiming the wake") from exc
        raise
    if result.returncode:
        launch = db.execute("SELECT started,error FROM wake_queue_launches WHERE wake_id=?", (wake,)).fetchone()
        if launch is not None and launch["error"]:
            raise _QueueLaunchError(launch["error"])
        if launch is not None and not launch["started"] and result.returncode == RECHECK_ELIGIBILITY:
            raise _QueueEligibilityChanged
        if launch is None or not launch["started"]:
            raise _QueueLaunchError("Could not start the Codex queue launcher")
    return result


def run_wake(chat, *, sender, requested_to, root, queue, check_eligibility):
    """Check the route and wake eligibility before queueing. Never retry a queue attempt.

    Every refusal happens before the queue. Nothing runs between the queue and
    the link: the queued signal is already runnable by whatever holds the chat,
    so a later check could only hide that, never prevent it.
    """
    ident = chat.split(":", 1)[1]
    detail = {"queue_attempted": False, "link_attempted": False}
    if platform.system() != "Darwin":
        return "failed", {**detail, "reason": "wake requires macOS"}
    binary = queue_binary()
    try:
        detail["owner"] = ownership(ident, sender=sender)
    except NotWoken as exc:
        if exc.queue_process_seen:
            detail["queue_process_seen"] = True
        return exc.state, {**detail, "reason": str(exc)}
    detail["owner_checked_at"] = time.time()
    env = connection_env()
    try:
        retired = retired_routes(root)
    except ValueError as exc:
        return "refused_retirement_unverified", {**detail, "reason": str(exc)}
    if route_key(chat) in retired:
        return "refused_retired", {**detail, "reason": "The destination chat is retired."}
    if route_key(requested_to) in retired:
        return "refused_retired", {**detail, "reason": "The destination chat is retired.",
                                   "retired_name_only": True}
    command = [binary, "queue", "--thread", ident, "--message", WAKE_TEXT]
    try:
        skipped = check_eligibility(retired, detail)
    except sqlite3.Error as exc:
        return "failed", {**detail, "reason": "Could not verify wake eligibility: " + str(exc)}
    if skipped is not None:
        return "failed", skipped
    try:
        result = queue(command, env)
    except FileNotFoundError as exc:
        return "failed", {**detail, "codex": binary, "reason": "Codex CLI not found: " + str(exc)}
    except _QueueLaunchError as exc:
        return "failed", {**detail, "codex": binary, "reason": str(exc)}
    except (OSError, subprocess.SubprocessError) as exc:
        return "uncertain", {**detail, "queue_attempted": True, "codex": binary,
                             "reason": "codex queue outcome unknown: " + str(exc)}
    detail.update(queue_attempted=True, codex=binary)
    detail["queue_returned_at"] = time.time()
    output = ((result.stdout or "") + (result.stderr or "")).strip()[:QUEUE_OUTPUT_LIMIT]
    detail["queue_output"] = output
    found = QUEUED.search(result.stdout or "")
    if result.returncode:
        reason = "codex queue exited " + str(result.returncode)
        found = found or QUEUED.search(result.stderr or "")
        if found:
            detail["queued_message"] = found.group(1)
        if result.returncode < 0 or found:
            return "uncertain", {**detail, "reason": reason}
        return "failed", {**detail, "reason": reason, "queue_rejected": True}
    if not found:
        return "uncertain", {**detail, "reason": "codex queue exited 0 without confirming a queued message"}
    detail.update(queued_message=found.group(1), link_attempted=True)
    try:
        opened = subprocess.run(["/usr/bin/open", "-g", "codex://threads/wake/" + ident],
                                capture_output=True, timeout=10)
        if opened.returncode:
            return "link_failed", {**detail, "reason": "open exited " + str(opened.returncode)}
    except subprocess.TimeoutExpired as exc:
        # The app may have received the link before open timed out.
        # Use a persisted state that older senders recognize as outstanding.
        return "uncertain", {**detail, "reason": "app link outcome unknown: " + str(exc)}
    except (OSError, subprocess.SubprocessError) as exc:
        return "link_failed", {**detail, "reason": "could not open the wake link: " + str(exc)}
    return "queued", detail


def resolve_exact_followers(db, chat, refused_wake, refusal, now, *, root, can_wait, overlapping):
    """Resolve exact-ID followers in the transaction that records the name refusal."""
    # A resolved name or pinned named reply keeps the original refusal.
    exact = db.execute(
        "SELECT m.id,s.created,m.read_at,(" + UNCOLLECTED + " AND (c.read_at IS NULL OR c.read_at < s.created)) "
        "AS uncollected FROM message_wakes w JOIN messages m ON m.id=w.message_id "
        "JOIN message_routes mr ON mr.message_id=m.id JOIN wake_signals s ON s.id=w.wake_id "
        "LEFT JOIN codex_inbox_reads c ON c.chat=s.chat "
        "WHERE w.wake_id=? AND w.coalesced=1 AND " + EXACT_ROUTE + " ORDER BY m.created,m.id",
        (refused_wake, chat, chat)).fetchall()
    if not exact:
        return None

    reason = _pending_wake_ineligibility(db, chat, refused_wake, now, can_wait=can_wait, overlapping=overlapping)
    unseen = [row["id"] for row in exact if row["uncollected"]]
    followup = None
    links = []
    if unseen and reason is None:
        followup = _reserve_wake(db, chat, now, root)
        links.extend((followup, index != 0, ident) for index, ident in enumerate(unseen))
    elif unseen and reason == SUPERSEDED:
        newer = outstanding(db, chat, now)
        if newer is not None and newer["state"] != "queueing" and db.execute(
                "SELECT 1 FROM message_wakes w JOIN messages m ON m.id=w.message_id "
                "JOIN message_routes mr ON mr.message_id=m.id "
                "WHERE w.wake_id=? AND w.coalesced=0 AND " + EXACT_ROUTE + " LIMIT 1",
                (newer["id"], chat, chat)).fetchone():
            # Preserve legacy sharing for a confirmed queue with an uncertain app link.
            if newer["state"] not in OUTSTANDING:
                db.execute("UPDATE wake_signals SET state='uncertain' WHERE id=?", (newer["id"],))
            links.extend((newer["id"], True, ident) for ident in unseen)

    linked = {ident for _, _, ident in links}
    skipped = {}
    for row in exact:
        if row["id"] in linked:
            continue
        why = reason
        if not row["uncollected"]:
            why = COLLECTED if row["read_at"] is None else "the recipient acknowledged this message before queueing"
        skipped.setdefault(why, []).append(row["id"])
    # Skipped receipts describe work from the old reservation. Keep them behind
    # it in wake ordering, including for older clients that order only by created.
    created = math.nextafter(exact[0]["created"], -math.inf)
    for why, messages in skipped.items():
        wake = str(uuid.uuid4())
        detail = {"reason": why, "followup_skipped": True, "queue_attempted": False, "link_attempted": False,
                  "owner": refusal["owner"], "owner_checked_at": refusal["owner_checked_at"], "finished_at": now}
        db.execute("INSERT INTO wake_signals VALUES (?,?,?,?,?)", (wake, chat, created, "failed", json.dumps(detail)))
        links.extend((wake, False, ident) for ident in messages)
    db.executemany("UPDATE message_wakes SET wake_id=?,coalesced=? WHERE message_id=?",
                   links)
    return followup


def complete_wake(db, wake, chat, *, sender, requested_to, root, is_followup=False):
    collected = []
    skipped = None
    deadline = None
    untracked_deadline = None
    overlapping = set()
    skip_flag = "followup_skipped" if is_followup else "initial_skipped"

    def can_wait(untracked=False):
        now = time.monotonic()
        return ((deadline is None or now < deadline)
                and (not untracked or untracked_deadline is None or now < untracked_deadline))

    def await_competitor(other, untracked):
        nonlocal deadline, untracked_deadline
        now = time.monotonic()
        if deadline is None:
            deadline = now + QUEUE_OUTCOME_WAIT
        if untracked and untracked_deadline is None:
            untracked_deadline = now + UNTRACKED_QUEUE_OUTCOME_WAIT
        until = min(deadline, untracked_deadline) if untracked else deadline
        try:
            _wait_for_queue(db, other, until)
        except sqlite3.Error:
            deadline = time.monotonic()  # Recheck eligibility once without waiting.

    def record_outcome(state, detail, now):
        db.execute("UPDATE wake_signals SET state=?,detail=? WHERE id=?",
                   (state, json.dumps({**detail, "finished_at": now}), wake))
        db.execute("DELETE FROM wake_queue_launches WHERE wake_id=?", (wake,))
        db.execute("DELETE FROM wake_queue_ack_checks WHERE wake_id=?", (wake,))
        db.execute("DELETE FROM wake_queue_processes WHERE wake_id=?", (wake,))
        db.execute("DELETE FROM wake_queue_overlaps WHERE wake_id=?", (wake,))
        _record_collected_messages(db, collected)

    def check_eligibility(retired, detail):
        nonlocal collected, skipped
        # Commit any skip before another sender can coalesce into it. In
        # particular, 0.11.4 cannot see a named handoff's collection evidence.
        with db:
            db.execute("BEGIN IMMEDIATE")
            now = time.time()
            reason = _pending_wake_ineligibility(db, chat, wake, now, retired=retired, can_wait=can_wait,
                                                 overlapping=overlapping)
            collected = _collected_message_ids(db, wake)
            if reason is None:
                # Publish the decision so the launcher can claim it before exec.
                db.execute("UPDATE wake_queue_checks SET checked_at=? WHERE wake_id=?", (now, wake))
                db.execute("INSERT OR REPLACE INTO wake_queue_ack_checks VALUES (?,?)",
                           (wake, acknowledged_count(db, wake)))
                return None  # Release the transaction before invoking the queue.
            outcome = {**detail, skip_flag: True, "reason": reason}
            # Keep the terminal state readable by older clients.
            record_outcome("failed", outcome, now)
        skipped = outcome
        return skipped

    while True:
        checking_since = time.time()
        try:
            state, detail = run_wake(chat, sender=sender, requested_to=requested_to, root=root,
                                     queue=lambda argv, env: _launch_queue(db, root, wake, argv, env),
                                     check_eligibility=check_eligibility)
        except _QueueEligibilityChanged:
            # The launcher did not claim the wake. Refresh ownership and retirement too.
            continue
        except _WaitForQueue as other:
            await_competitor(other.wake, other.untracked)
            # Ownership and retirement may have changed while the other sender ran.
            continue
        except Exception as exc:  # Never let a wake failure change the stored message.
            state, detail = "uncertain", {"reason": "wake outcome unknown: " + str(exc)}
        queue_process_seen = detail.pop("queue_process_seen", False)
        if state in ("refused_owner", "refused_uncertain") and can_wait():
            try:
                others = [row for row in _queues_during_ownership_check(db, chat, checking_since, queue_process_seen)
                          if row["id"] != wake and row["id"] not in overlapping]
            except sqlite3.Error:
                break  # Keep the refusal if overlap could not be verified.
            if others:
                for row in others:
                    overlapping.add(row["id"])
                    untracked = row["sender_pid"] is None
                    if row["state"] == "queueing" and can_wait(untracked):
                        await_competitor(row["id"], untracked)
                continue
        break
    if skipped is not None:
        return None
    if state == "failed" and detail.get("reason") == WAKE_DISABLED:
        detail[skip_flag] = True
    recover_exact = (state == "refused_retired" and detail.get("retired_name_only")
                     and detail["queue_attempted"] is False)
    while True:
        try:
            with db:
                if state in ("refused_retired", "refused_retirement_unverified"):
                    db.execute("BEGIN IMMEDIATE")
                    # Capture selection evidence while the messages still point to this wake.
                    collected = _collected_message_ids(db, wake)
                now = time.time()
                followup = None
                if recover_exact:
                    followup = resolve_exact_followers(db, chat, wake, detail, now, root=root, can_wait=can_wait,
                                                       overlapping=overlapping)
                record_outcome(state, detail, now)
            return followup
        except _WaitForQueue as other:
            await_competitor(other.wake, other.untracked)


def after_unavailable(db, message_id, chat, expects, reply_to, *, sender, requested_to, root, visibility):
    """Called after a send to a codex: chat stored the message with no live route."""
    if not enabled(db, chat):
        return None
    if expects == "none" and not reply_to:
        with db:
            db.execute("INSERT OR IGNORE INTO wake_held VALUES (?)", (message_id,))
        return None
    visible_at, running, before_exec = visibility
    checked_wake = None
    confirmed = None
    while True:
        with db:
            db.execute("BEGIN IMMEDIATE")  # Concurrent senders and inbox reads see each other.
            if checked_wake is not None and not enabled(db, chat):
                return None
            # A message ID predates mailbox assignment. Compare the read that
            # could actually see this message with the time it became visible.
            already_seen = db.execute(
                "SELECT m.read_at, m.detail FROM messages m "
                "LEFT JOIN codex_inbox_reads c ON c.chat=? WHERE m.id=? "
                "AND (m.read_at IS NOT NULL OR c.read_at>=? OR " + INBOX_SELECTED + ")",
                (chat, message_id, visible_at)).fetchone()
            if already_seen:
                # Acknowledgment also suppresses wake. An unacknowledged match
                # here has inbox selection evidence.
                if already_seen["read_at"] is None:
                    # Keep the reason with the message since no wake was reserved.
                    detail = json.loads(already_seen["detail"] or "{}")
                    detail["wake_skip_reason"] = INBOX_COLLECTED_BEFORE_RESERVATION
                    db.execute("UPDATE messages SET detail=? WHERE id=?", (json.dumps(detail), message_id))
                return None
            now = time.time()
            # Keep the combined list readable by earlier builds and record which
            # observations proved that the CLI had yet to start.
            saved = db.execute("INSERT OR IGNORE INTO wake_mailbox_visibility VALUES (?,?,?)",
                               (message_id, visible_at, json.dumps(running + before_exec)))
            if saved.rowcount and before_exec:
                db.execute("INSERT INTO wake_mailbox_pre_exec VALUES (?,?)", (message_id, json.dumps(before_exec)))
            current = outstanding(db, chat, now)
            latest = _latest_wake(db, chat) if current is None else None
            if (latest is not None and latest["id"] == confirmed and latest["state"] == "queued"
                    and now - visible_at < QUEUE_SHARE_WINDOW):
                current = latest
            if current is not None:
                if current["state"] not in OUTSTANDING:
                    # Let older senders share a timeout we recognized from a legacy row.
                    db.execute("UPDATE wake_signals SET state='uncertain' WHERE id=?", (current["id"],))
                linked = db.execute("INSERT OR IGNORE INTO message_wakes VALUES (?,?,1)", (message_id, current["id"]))
                if linked.rowcount:
                    db.execute("INSERT INTO wake_joins VALUES (?,?)", (message_id, now))
                return current["id"]
            queue_id = None
            if (latest is not None and latest["id"] != checked_wake and latest["state"] == "queued"
                    and now - visible_at < QUEUE_SHARE_WINDOW):
                queue_id = json.loads(latest["detail"] or "{}").get("queued_message")
            if not queue_id:
                wake = _reserve_wake(db, chat, now, root)
                db.execute("INSERT INTO message_wakes VALUES (?,?,0)", (message_id, wake))
                break
        # The mail is visible before we inspect the queue. A signal still pending
        # at that point can cover it, even after an earlier inbox read or expiry.
        # Keep the app-server call outside the mailbox transaction.
        if _wake_still_queued(chat, queue_id):
            # Codex persists queued input across app exits. Require an active
            # desktop owner before relying on a note without opening a link.
            try:
                owner = ownership(chat.removeprefix("codex:"), sender=sender)
            except NotWoken:
                owner = {}
            if owner.get("rollout_held_by_app"):
                confirmed = latest["id"]
        checked_wake = latest["id"]
    followup = complete_wake(db, wake, chat, sender=sender, requested_to=requested_to, root=root)
    if followup is not None:
        # Only the owner of the refused wake can reserve this attempt. It uses
        # the exact chat ID and checks current eligibility after ownership and retirement.
        complete_wake(db, followup, chat, sender=sender, requested_to=chat, root=root, is_followup=True)
    return wake


def receipt(db, message_id, read_at, *, requested_to, recipient):
    """The wake part of a message receipt, or None when no wake was involved."""
    row = db.execute("SELECT w.coalesced,s.* FROM message_wakes w JOIN wake_signals s ON s.id=w.wake_id "
                     "WHERE w.message_id=?", (message_id,)).fetchone()
    if row is None:
        if db.execute("SELECT 1 FROM wake_held WHERE message_id=?", (message_id,)).fetchone():
            return {"state": "no_reply_expected", "receipt": "read" if read_at else
                    "saved unread; not woken: no reply expected"}
        return None
    detail = json.loads(row["detail"]) if row["detail"] else {}
    if detail.get("reason") == "the recipient collected its inbox before queueing":
        detail["reason"] = COLLECTED
    state = wake_outcome(row["state"], detail)
    if (state == "refused_retired" and detail.get("retired_name_only") and row["coalesced"]
            and codex_session_key(requested_to) == row["chat"] == codex_session_key(recipient)):
        # Earlier builds could leave exact followers linked to the name refusal.
        state = "skipped"
        detail.pop("retired_name_only")
        detail.update(followup_skipped=True,
                      reason="the shared wake used a retired name and no exact-ID wake was associated with this message")
    receipt_text = RECEIPTS.get(state, "saved unread")
    if state in ("initial_skipped", "skipped"):
        reason = detail.get("reason", FOLLOWUP_INELIGIBLE)
        if state == "initial_skipped":
            reason = LEGACY_INITIAL_SKIP_REASONS.get(reason, reason)
        if reason == UNTRACKED_QUEUE_UNRESOLVED:
            receipt_text = "saved unread; no separate wake queued because " + reason
        elif state == "initial_skipped" or reason != FOLLOWUP_INELIGIBLE:
            receipt_text = "saved unread; not woken: " + reason
    wake = {"id": row["id"], "chat": row["chat"], "state": state, "queued_at": row["created"],
            "coalesced": bool(row["coalesced"]), "detail": detail,
            "receipt": "read" if read_at else receipt_text}
    if wake["coalesced"]:
        note = ["AgentPeers associated this message with a shared wake and made no separate wake attempt."]
        if read_at:
            note.append("The recipient has acknowledged this message.")
        else:
            if state == "initial_skipped":
                note.append("The shared wake was skipped because " + reason + ".")
            elif state in COALESCED_NOTES:
                note.append(COALESCED_NOTES[state])
            if detail.get("link_attempted") is False:
                note.append("The app link was never attempted.")
            if state in ("uncertain", "failed", "initial_skipped", "link_uncertain", "link_failed"):
                note.append("AgentPeers will never retry it automatically.")
        wake["note"] = " ".join(note)
    wake["proof"] = "A queued wake is not delivery or a read. The receiving chat marks the peer message read by acknowledging or replying."
    return wake
