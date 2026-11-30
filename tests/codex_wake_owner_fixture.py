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
    return ["/bin/bash", "-c", 'exec -a "$1" "${@:2}"', "launcher", name if name.startswith("/") else "/fixture/" + name,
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
    sender = os.environ.get("FIXTURE_SENDER") or result["actor"] or "claude:" + session
    with patch.object(native, "codex_desktop_app", return_value={"path": "/fixture/ChatGPT.app"}):
        try:
            codex_wake.ownership(ident, sender=sender)
        except codex_wake.NotWoken as exc:
            result.update(state=exc.state, reason=str(exc))
        else:
            result["state"] = "allowed"
    if os.environ.get("FIXTURE_DISCOVERY"):
        from agentpeers import addressing, mcp

        codex = {"id": "codex:" + ident, "runtime": "codex", "surface": "shared-server",
                 "name": "fixture-codex", "name_address": "fixture-codex"}
        with patch.object(native, "codex_sessions", return_value=[codex]):
            result["mcp"] = mcp.dispatch("list_sessions", {})
            result["names"] = {name: addressing.resolve_name(name)[0]["id"]
                               for name in ("fixture-sender", "fixture-legacy", "fixture-codex")}
        output = subprocess.check_output([sys.executable, "-m", "agentpeers", "list", "--runtime", "claude"],
                                         text=True, timeout=10)
        result["cli"] = json.loads(output)
    return result


def claude_process(mode, session, ident):
    pid = os.getpid()
    home = Path(os.environ["CLAUDE_CONFIG_DIR"])
    python = os.environ["FIXTURE_PYTHON"]
    claude = os.environ["FIXTURE_CLAUDE"]
    with ExitStack() as stack:
        if mode != "absent":
            sock = stack.enter_context(socket.socket(socket.AF_UNIX))
            socket_path = home / (str(pid) + ".sock")
            sock.bind(str(socket_path))
            sock.listen(1)
            entry = {"pid": pid, "sessionId": session, "messagingSocketPath": str(socket_path),
                     "name": "fixture-legacy" if mode == "legacy-peer" else "fixture-sender"}
            if mode == "stale":
                entry["procStart"] = "Sat Jan  1 00:00:00 2000"
            elif mode not in ("missing_start", "legacy-peer"):
                entry["procStart"] = subprocess.check_output(
                    ["/bin/ps", "-o", "lstart=", "-p", str(pid)], text=True, timeout=3).strip()
            (home / "sessions" / (str(pid) + ".json")).write_text(json.dumps(entry))
        if mode == "legacy-peer":
            print("ready", flush=True)
            sys.stdin.read()
            return
        if mode == "holder":
            stack.enter_context(open(os.environ["FIXTURE_ROLLOUT"]))
        rival = None
        if mode in ("competitor", "unrelated"):
            if mode == "competitor":
                command = launch_as("codex", "wait", session, ident, python=python)
            else:
                command = launch_as("claude", "legacy-peer", os.environ["FIXTURE_INNER_SESSION"], python=claude)
            rival = stack.enter_context(subprocess.Popen(command, stdin=subprocess.PIPE,
                                                        stdout=subprocess.PIPE, text=True))
            stack.callback(rival.stdin.close)
            if not select.select([rival.stdout], [], [], 5)[0] or rival.stdout.readline().strip() != "ready":
                raise AssertionError("competing process did not start")
        if mode == "nested" or mode.startswith("nested-"):
            inner_args = [os.environ["FIXTURE_INNER_SESSION"]]
            if mode == "nested":
                inner_args.append(ident)
            else:
                os.environ["FIXTURE_SENDER"] = "claude:" + session
            command = launch_as(os.environ["FIXTURE_INNER_ALIAS"],
                                "current" if mode == "nested" else mode.removeprefix("nested-"), *inner_args,
                                python=os.environ.get("FIXTURE_INNER_EXECUTABLE", claude))
        else:
            command = [python, __file__, "probe", session, ident]
        # Keep a real Bash parent in the tree for the sender's ownership scan.
        output = subprocess.check_output([os.environ["FIXTURE_SHELL"], "-c", '"$@"; exit $?', "bash", *command],
                                         text=True, timeout=15)
        result = json.loads(output)
        result["claude_pids"].insert(0, pid)
        comm = subprocess.check_output(["/bin/ps", "-o", "comm=", "-p", str(pid)], text=True, timeout=3).strip()
        result.setdefault("claude_commands", []).insert(0, comm)
        if rival is not None:
            result["competitor"] = rival.pid
        return result


if __name__ == "__main__":
    mode, session, *_ = sys.argv[1:]
    ident = os.environ["FIXTURE_TARGET"]
    if mode == "wait":
        print("ready", flush=True)
        sys.stdin.read()
    elif mode == "probe":
        print(json.dumps(ownership_probe(session, ident)))
    elif mode == "legacy-peer":
        claude_process(mode, session, ident)
    else:
        print(json.dumps(claude_process(mode, session, ident)))
