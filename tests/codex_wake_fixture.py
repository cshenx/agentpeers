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


def main(source, package, actor, chat, message_id, named, outcome, gates):
    sys.path.insert(0, source)
    mcp = importlib.import_module(package + ".mcp")
    native = mcp.native
    wake = importlib.import_module(package + ".codex_wake")
    root = Path.cwd()
    gates = gates.split(",")
    owners = 0
    run_command = subprocess.run
    binary = root / f"{message_id}.codex" if "real-queue" in gates else Path("/fixture/codex")

    def ownership(ident):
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
        return {"app": "/Fixture/ChatGPT.app"}

    def no_route(*args, **kwargs):
        if "delivery" in gates:
            hold(root, message_id, "delivery", "releasedelivery")
        raise native.Unavailable("fixture has no live route", code="desktop_ipc_unsupported",
                                 live_delivery_attempted=False)

    def command(argv, **kwargs):
        ident = chat.split(":", 1)[1]
        if argv[0] == sys.executable and "preclaim" in gates:
            # Pause in the spawned child before entering the actual launcher.
            argv = [*argv[:3], __file__, "--preclaim", message_id, *argv[3:]]
        if argv[0] in (sys.executable, "/bin/ps"):
            return run_command(argv, **kwargs)
        if "real-queue" in gates and argv[0] == str(binary):
            if "prelaunch" in gates:
                hold("prelaunch", "release-prelaunch")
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
    native.receive_route = lambda sender: {"session_id": sender, "status": "available"}
    native.send_codex = no_route
    wake.platform.system = lambda: "Darwin"
    if "real-queue" in gates and outcome != "missing binary":
        effect = shlex.quote(json.dumps([message_id, "queue"]))
        effects = shlex.quote(str(root / "queue-effects.jsonl"))
        confirmation = shlex.quote(f"Queued message {message_id}")
        ending = {"unconfirmed queue": "", "queue rejection": "exit 2\n", "queue killed": "kill -KILL $$\n",
                  "queue error with confirmation": f"printf '%s\\n' {confirmation} >&2\nexit 2\n"}
        binary.write_text(f"#!/bin/sh\nprintf '%s\\n' {effect} >> {effects}\n"
                          + ending.get(outcome, f"printf '%s\\n' {confirmation}\n"))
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
    if sys.argv[1] == "--preclaim":
        hold(Path.cwd(), sys.argv[2], "preclaim", "release-preclaim")
        sys.argv = sys.argv[3:]
        runpy.run_path(sys.argv[0], run_name="__main__")
    else:
        main(*sys.argv[1:])
