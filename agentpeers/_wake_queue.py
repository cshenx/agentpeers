"""Claim a Codex queue launch in the child before executing the CLI."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import sys

WAKE_DISABLED = "wake was turned off before queueing"


def main(path, wake):
    command = json.load(sys.stdin)
    uri = Path(path).absolute().as_uri() + "?mode=rw"
    with closing(sqlite3.connect(uri, uri=True, timeout=5)) as db, db:
        # Serialize the opt-in read and launch claim with wake off.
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
        db.execute("UPDATE wake_queue_launches SET started=1 WHERE wake_id=?", (wake,))
    try:
        os.execvp(command[0], command)
    except OSError as exc:
        # Publish the exec failure even if the sender exits before recording its receipt.
        reason = "Codex CLI not found: " if isinstance(exc, FileNotFoundError) else "Could not start Codex CLI: "
        with closing(sqlite3.connect(uri, uri=True, timeout=5)) as db, db:
            db.execute("UPDATE wake_queue_launches SET error=? WHERE wake_id=?", (reason + str(exc), wake))
    return 1


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
