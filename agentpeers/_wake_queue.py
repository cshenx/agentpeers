"""Claim a Codex queue launch in the child before executing the CLI."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import sys


def main(path, wake):
    command = json.load(sys.stdin)
    uri = Path(path).absolute().as_uri() + "?mode=rw"
    with closing(sqlite3.connect(uri, uri=True, timeout=5)) as db, db:
        claim = db.execute("UPDATE wake_queue_launches SET started=1 WHERE wake_id=? AND started=0 "
                           "AND EXISTS (SELECT 1 FROM wake_queue_checks WHERE wake_id=? AND checked_at IS NOT NULL)",
                           (wake, wake))
        if not claim.rowcount:
            return 1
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
