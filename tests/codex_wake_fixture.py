"""Run one fixture MCP request with gated wakes and no live routes."""
import importlib
import json
import os
from pathlib import Path
import runpy
import shlex
import signal
import subprocess
import sys
import time


def hold(root, message_id, point, release):
    (root / f"{message_id}.{point}").touch()
    release = root / f"{message_id}.{release}"
    deadline = time.monotonic() + 10
    while not release.exists():
        if time.monotonic() >= deadline:
            raise AssertionError(f"fixture did not release {point} gate")
        time.sleep(0.005)


def main(source, package, actor, message_id, named, outcome, gates):
    sys.path.insert(0, source)
    mcp = importlib.import_module(package + ".mcp")
    native = mcp.native
    wake = importlib.import_module(package + ".codex_wake")
    # The fixture sender's command line must not look like a terminal owner.
    chat = os.environ["FIXTURE_CODEX_CHAT"]
    root = Path.cwd()
    gates = gates.split(",")
    owners = 0
    run_command = subprocess.run
    binary = root / f"{message_id}.codex" if "real-queue" in gates else Path("/fixture/codex")
    scan_ownership = wake.ownership
    listed = {}

    if "assignment-commit" in gates:
        bridge_init = mcp.Bridge.__init__

        def init_with_assignment_gate(self, *args, **kwargs):
            bridge_init(self, *args, **kwargs)
            assigning = False

            def trace(statement):
                nonlocal assigning
                if statement.startswith("UPDATE messages SET recipient="):
                    assigning = True
                elif statement == "COMMIT" and assigning:
                    assigning = False
                    hold(root, message_id, "assignment-commit", "release-assignment-commit")

            self.db.set_trace_callback(trace)

        mcp.Bridge.__init__ = init_with_assignment_gate

    def ownership(ident, **kwargs):
        nonlocal owners
        assert ident == chat.split(":", 1)[1], ident
        owners += 1
        gate = str(owners)
        if gate in gates:
            hold(root, message_id, f"owner{gate}", f"release{gate}")
        if outcome == "kill at ownership":
            os.kill(os.getpid(), signal.SIGKILL)
        if outcome == "refusal":
            raise wake.NotWoken("refused_uncertain", "fixture could not verify ownership")
        if "scan-queue" in gates or "scan-host" in gates:
            return scan_ownership(ident, **kwargs)
        return {"app": "/Fixture/ChatGPT.app"}

    def no_route(*args, **kwargs):
        if "delivery" in gates:
            hold(root, message_id, "delivery", "releasedelivery")
        raise native.Unavailable("fixture has no live route", code="desktop_ipc_unsupported",
                                 live_delivery_attempted=False)

    def receive_route(sender):
        if "preassignment" in gates:
            hold(root, message_id, "preassignment", "release-preassignment")
        return {"session_id": sender, "status": "available"}

    def listed_process(pid):
        if owners == 1 and "owner-snapshot" in gates:
            return None
        row = listed.get(str(pid))
        return (int(row[0]), row[1]) if row else None

    def command(argv, **kwargs):
        ident = chat.split(":", 1)[1]
        if "visibility-scan" in gates and argv[0] == "/bin/ps" and argv[-1] == "pid=,ppid=,state=,command=":
            hold(root, message_id, "visibility-scan", "release-visibility-scan")
            result = run_command(argv, **kwargs)
            (root / f"{message_id}.visibility-scan-output").write_text(result.stdout)
            return result
        if argv[0] == sys.executable and len(argv) > 3 and Path(argv[3]).name == "_wake_queue.py":
            for point in ("preclaim", "postclaim"):
                if point in gates:
                    argv = [*argv[:3], __file__, "--launcher", point, message_id, *argv[3:]]
                    break
            if "queue-return" in gates:
                result = run_command(argv, **kwargs)
                hold(root, message_id, "queue-return", "release-queue-return")
                return result
        if "scan-queue" in gates:
            if argv[0] == "/usr/sbin/lsof":
                return subprocess.CompletedProcess(argv, 1, "", "")
            if argv[0] == "/bin/ps" and argv[-1] == "pid=,ppid=,command=":
                listed.clear()
                for path in root.glob("*.queue-child"):
                    pid, parent = path.read_text().split()
                    args = f"/bin/sh {path.with_suffix('.codex')} queue --thread {ident} --message {wake.WAKE_TEXT}"
                    listed[pid] = (parent, "/bin/sh", args)
                if "terminal-owner" in gates:
                    listed["900000"] = ("1", "/fixture/codex", f"/fixture/codex resume {ident}")
                if owners == 1 and "owner-snapshot" in gates:
                    hold(root, message_id, "owner-snapshot", "release-owner-snapshot")
                rows = ["1 0 /sbin/launchd", *(f"{pid} {parent} {args}" for pid, (parent, _, args) in listed.items())]
                return subprocess.CompletedProcess(argv, 0, "\n".join(rows), "")
            if argv[:3] == ["/bin/ps", "-o", "ppid=,comm="]:
                # The 0.11.4 fixture still reads the parent and comm from ps.
                row = listed_process(int(argv[-1]))
                return subprocess.CompletedProcess(argv, 0 if row else 1, "%d %s\n" % row if row else "", "")

        if argv[0] in (sys.executable, "/bin/ps", "/usr/sbin/lsof"):
            return run_command(argv, **kwargs)
        if "real-queue" in gates and argv[0] == str(binary):
            if "prelaunch" in gates:
                hold(root, message_id, "prelaunch", "release-prelaunch")
            return run_command(argv, **kwargs)
        if argv[0] == "/usr/bin/open" and "opening" in gates:
            hold(root, message_id, "opening", "release-opening")
            if outcome == "kill after launch":
                os.kill(os.getpid(), signal.SIGKILL)
        with (root / "queue-effects.jsonl").open("a") as effects:
            if argv == ["/fixture/codex", "queue", "--thread", ident, "--message", wake.WAKE_TEXT]:
                effects.write(json.dumps([message_id, "queue"]) + "\n")
                if outcome == "queue timeout":
                    raise subprocess.TimeoutExpired(argv, 20)
                return subprocess.CompletedProcess(argv, 0, f"Queued message {message_id} for thread {ident}.\n", "")
            assert argv == ["/usr/bin/open", "-g", "codex://threads/wake/" + ident], argv
            effects.write(json.dumps([message_id, "open"]) + "\n")
            if outcome == "link timeout":
                raise subprocess.TimeoutExpired(argv, 10)
            return subprocess.CompletedProcess(argv, int(outcome == "link failure"), b"", b"")

    native.claude_sessions = lambda: []
    native.codex_sessions = lambda **kwargs: (
        [{"id": chat, "runtime": "codex", "name_address": named, "surface": "shared-server"}] if named else [])
    native.receive_route = receive_route
    native.send_codex = no_route
    if "scan-queue" in gates or "scan-host" in gates:
        native.codex_desktop_app = lambda: {"path": "/Fixture/ChatGPT.app"}
    if "scan-queue" in gates:
        native.process = listed_process
    wake.platform.system = lambda: "Darwin"
    if "real-queue" in gates and outcome != "missing binary":
        effect = shlex.quote(json.dumps([message_id, "queue"]))
        effects = shlex.quote(str(root / "queue-effects.jsonl"))
        confirmation = shlex.quote(f"Queued message {message_id}")
        truncated = shlex.quote("x" * 500)
        ending = {"unconfirmed queue": "", "queue rejection": "exit 2\n", "queue killed": "kill -KILL $$\n",
                  "queue error with confirmation": f"printf '%s\\n' {confirmation} >&2\nexit 2\n",
                  "queue error with truncated confirmation": f"printf '%s\\n' {truncated} {confirmation}\nexit 2\n"}
        gate = ""
        if "queue-child" in gates:
            running = shlex.quote(str(root / f"{message_id}.queue-child"))
            release = shlex.quote(str(root / f"{message_id}.release-queue-child"))
            gate = (f"printf '%s %s\\n' \"$$\" \"$PPID\" > {running}.tmp\n"
                    f"mv {running}.tmp {running}\n"
                    f"while [ ! -e {release} ]; do sleep 0.01; done\nrm {running}\n")
        record = f"printf '%s\\n' {effect} >> {effects}\n"
        steps = gate + record if "before-enqueue" in gates else record + gate
        binary.write_text("#!/bin/sh\n[ \"$1\" = queue ] || exit 2\n"
                          + steps + ending.get(outcome, f"printf '%s\\n' {confirmation}\n"))
        binary.chmod(0o700)
    wake.queue_binary = lambda: str(binary)
    wake.ownership = ownership
    wake.subprocess.run = command
    run_wake = wake.run_wake
    if hasattr(wake, "_launch_queue"):
        launch_queue = wake._launch_queue
        wait_for_queue = wake._wait_for_queue

        def launch(db, root, ident, argv, env):
            if "prelaunch" in gates:
                hold(root, message_id, "prelaunch", "release-prelaunch")
                if outcome == "kill before launch":
                    os.kill(os.getpid(), signal.SIGKILL)
            if "real-queue" in gates:
                return launch_queue(db, root, ident, argv, env)
            return command(argv)

        def wait(db, ident, deadline):
            if "waiting" in gates:
                (root / f"{message_id}.waiting").touch()
            wait_for_queue(db, ident, deadline)

        wake._launch_queue = launch
        wake._wait_for_queue = wait

    def run(*args, **kwargs):
        result = run_wake(*args, **kwargs)
        point = f"finalizing{owners}"
        if point in gates:
            hold(root, message_id, point, f"release-{point}")
        return result

    wake.run_wake = run
    mcp.serve(actor=actor)


if __name__ == "__main__":
    if sys.argv[1] == "--launcher":
        point, message_id = sys.argv[2:4]
        if point == "preclaim":
            hold(Path.cwd(), message_id, point, f"release-{point}")
        else:
            execvp = os.execvp

            def gated_execvp(*args):
                (Path.cwd() / f"{message_id}.launcher-pid").write_text(str(os.getpid()))
                hold(Path.cwd(), message_id, point, f"release-{point}")
                execvp(*args)

            os.execvp = gated_execvp
        sys.argv = sys.argv[4:]
        runpy.run_path(sys.argv[0], run_name="__main__")
    else:
        main(*sys.argv[1:])
