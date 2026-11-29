"""Run disposable macOS processes through the real registry and ownership checks."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import select
import socket
import subprocess
import sys
from unittest.mock import patch


def launch_as(name, *args, python=sys.executable):
    # macOS ps reports the argv[0] supplied by the launcher as the command name.
    return ["/bin/bash", "-c", 'exec -a "$1" "${@:2}"', "launcher", "/fixture/" + name,
            python, __file__, *args]


def ownership_probe(session, ident):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from agentpeers import codex_wake, native
    from agentpeers.core import current_actor

    result = {"claude_pids": []}
    try:
        result["actor"] = current_actor()
    except (native.Unavailable, ValueError) as exc:
        result["actor"] = None
        result["identity_error"] = str(exc)
    # The CLI permits an explicit sender when inference fails. That address
    # alone must never grant the process exemption.
    with patch.object(native, "codex_desktop_app", return_value={"path": "/fixture/ChatGPT.app"}):
        try:
            codex_wake.ownership(ident, sender=result["actor"] or "claude:" + session)
        except codex_wake.NotWoken as exc:
            result.update(state=exc.state, reason=str(exc))
        else:
            result["state"] = "allowed"
    return result


def claude_process(mode, session, ident):
    pid = os.getpid()
    home = Path(os.environ["CLAUDE_CONFIG_DIR"])
    python = os.environ["FIXTURE_PYTHON"]
    with ExitStack() as stack:
        if mode != "absent":
            sock = stack.enter_context(socket.socket(socket.AF_UNIX))
            socket_path = home / (str(pid) + ".sock")
            sock.bind(str(socket_path))
            entry = {"pid": pid, "sessionId": session, "messagingSocketPath": str(socket_path)}
            if mode == "stale":
                entry["procStart"] = "Sat Jan  1 00:00:00 2000"
            elif mode != "missing_start":
                entry["procStart"] = subprocess.check_output(
                    ["/bin/ps", "-o", "lstart=", "-p", str(pid)], text=True, timeout=3).strip()
            (home / "sessions" / (str(pid) + ".json")).write_text(json.dumps(entry))
        if mode == "holder":
            stack.enter_context(open(os.environ["FIXTURE_ROLLOUT"]))
        rival = None
        if mode == "competitor":
            rival = stack.enter_context(subprocess.Popen(launch_as("codex", "wait", session, ident, python=python),
                                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True))
            stack.callback(rival.stdin.close)
            if not select.select([rival.stdout], [], [], 5)[0] or rival.stdout.readline().strip() != "ready":
                raise AssertionError("competing process did not start")
        if mode == "nested":
            command = launch_as("claude", "current", os.environ["FIXTURE_INNER_SESSION"], ident, python=python)
        else:
            command = [python, __file__, "probe", session, ident]
        # Keep a real Bash parent in the tree for the sender's ownership scan.
        output = subprocess.check_output(["/bin/bash", "-c", '"$@"; exit $?', "bash", *command],
                                         text=True, timeout=15)
        result = json.loads(output)
        result["claude_pids"].insert(0, pid)
        if rival is not None:
            result["competitor"] = rival.pid
        return result


if __name__ == "__main__":
    mode, session, ident = sys.argv[1:]
    if mode == "wait":
        print("ready", flush=True)
        sys.stdin.read()
    elif mode == "probe":
        print(json.dumps(ownership_probe(session, ident)))
    else:
        print(json.dumps(claude_process(mode, session, ident)))
