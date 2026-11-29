"""Claim a Codex queue launch in the child before executing the CLI."""
from contextlib import closing, contextmanager, ExitStack
import errno
import fcntl
import json
import os
from pathlib import Path
import sqlite3
import sys
import time

WAKE_DISABLED = "wake was turned off before queueing"
RECHECK_ELIGIBILITY = 75
LOCK_UNAVAILABLE = "Could not lock the Codex queue launcher"


@contextmanager
def pre_exec_lock(path, rowid, *, create=False, deadline=None):
    """Yield True for an acquired lock, False for contention, or None if unavailable.

    With a monotonic deadline, retry only on contention.
    """
    flags = os.O_WRONLY | os.O_NOFOLLOW
    if create:
        flags |= os.O_CREAT
    try:
        fd = os.open(Path(path).with_name("wake-launch.lock"), flags, 0o600)
    except OSError:
        yield None
        return
    with os.fdopen(fd, "wb"):
        # Each reservation uses one byte beyond EOF. The non-inheritable fd
        # releases the child's lock on exec, even if the CLI has yet to return.
        while True:
            try:
                fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB, 1, rowid)
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN):
                    yield None
                    return
                remaining = deadline - time.monotonic() if deadline is not None else 0
                if remaining <= 0:
                    yield False
                    return
                time.sleep(min(0.05, remaining))
            else:
                yield True
                return


def acknowledged_count(db, wake):
    return db.execute("SELECT count(*) FROM message_wakes w JOIN messages m ON m.id=w.message_id "
                      "WHERE w.wake_id=? AND m.read_at IS NOT NULL", (wake,)).fetchone()[0]


def claim(path, wake, locks):
    uri = Path(path).absolute().as_uri() + "?mode=rw"
    with closing(sqlite3.connect(uri, uri=True, timeout=5)) as db, db:
        # Serialize the opt-in and mailbox checks with wake off and ACK writes.
        db.execute("BEGIN IMMEDIATE")
        opt_in = db.execute(
            "SELECT o.enabled FROM wake_queue_launches l JOIN wake_queue_checks q USING (wake_id) "
            "JOIN wake_signals s ON s.id=l.wake_id LEFT JOIN wake_optins o ON o.chat=s.chat "
            "WHERE l.wake_id=? AND l.started=0 AND l.error IS NULL AND q.checked_at IS NOT NULL",
            (wake,)).fetchone()
        if opt_in is None:
            return 1
        if not opt_in[0]:
            db.execute("UPDATE wake_queue_launches SET error=? WHERE wake_id=?", (WAKE_DISABLED, wake))
            return 1
        reservation = db.execute(
            "SELECT s.chat,s.created,s.rowid,q.checked_at,a.acknowledged FROM wake_queue_launches l "
            "JOIN wake_queue_checks q ON q.wake_id=l.wake_id JOIN wake_signals s ON s.id=l.wake_id "
            "LEFT JOIN wake_queue_ack_checks a ON a.wake_id=l.wake_id "
            "WHERE l.wake_id=? AND l.started=0 AND s.state='queueing' AND q.checked_at IS NOT NULL",
            (wake,)).fetchone()
        if reservation is None:
            return 1
        chat, created, rowid, checked_at, acknowledged = reservation
        # A read can close sharing while this sender is between its check and
        # this claim. Let the sender resolve any newer reservation (even a
        # legacy one) or newly confirmed collection before attempting a queue.
        changed = db.execute(
            "SELECT 1 FROM wake_signals WHERE chat=? AND created>=? AND (created,rowid)>(?,?) "
            "UNION ALL SELECT 1 FROM codex_inbox_reads WHERE chat=? AND read_at>=? LIMIT 1",
            (chat, checked_at, created, rowid, chat, created)).fetchone()
        # Compare committed ACK state rather than wall-clock times. An ACK
        # changes only the attached reservation, and the sender can recheck
        # whether its other messages still need a wake.
        if changed or (acknowledged is not None and acknowledged_count(db, wake) != acknowledged):
            return RECHECK_ELIGIBILITY

        # Wake off relies on every committed claim holding this lock until exec or exit.
        if not locks.enter_context(pre_exec_lock(path, rowid, create=True)):
            db.execute("UPDATE wake_queue_launches SET error=? WHERE wake_id=?", (LOCK_UNAVAILABLE, wake))
            return 1
        db.execute("INSERT INTO wake_queue_processes VALUES (?,?)", (wake, os.getpid()))
        db.execute("UPDATE wake_queue_launches SET started=1 WHERE wake_id=?", (wake,))
    return 0


def main(path, wake):
    command = json.load(sys.stdin)
    with ExitStack() as locks:
        result = claim(path, wake, locks)
        if result:
            return result
        try:
            os.execvp(command[0], command)
        except OSError as exc:
            # Publish the exec failure even if the sender exits before recording its receipt.
            reason = "Codex CLI not found: " if isinstance(exc, FileNotFoundError) else "Could not start Codex CLI: "
            uri = Path(path).absolute().as_uri() + "?mode=rw"
            with closing(sqlite3.connect(uri, uri=True, timeout=5)) as db, db:
                db.execute("UPDATE wake_queue_launches SET error=? WHERE wake_id=?", (reason + str(exc), wake))
    return 1


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
