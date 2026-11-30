"""Orchestrate macOS ownership probes from outside the fixture's process tree."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import select
import shutil
import signal
import subprocess
import sys
from unittest.mock import patch


def fixture_alias(alias):
    return alias if alias.startswith("/") else "/fixture/" + alias


@contextmanager
def fixture_process(executable, argv, env):
    with subprocess.Popen(argv, executable=executable, env=env, start_new_session=True,
                          cwd=Path(__file__).resolve().parent.parent,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as process:
        try:
            yield process
        finally:
            process.stdin.close()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()


def ready_pid(process):
    if select.select([process.stdout], [], [], 5)[0]:
        ready = process.stdout.readline().split()
        if len(ready) == 2 and ready[0] == "ready":
            return int(ready[1])
    raise AssertionError(f"ownership fixture {process.pid} did not start")


def start_child(process):
    process.stdin.write("x")
    process.stdin.flush()
    return ready_pid(process)


def register(pid, session, mode, socket, env):
    if mode == "absent":
        return
    entry = {"pid": pid, "sessionId": session, "messagingSocketPath": str(socket),
             "name": "fixture-legacy" if mode == "legacy-peer" else "fixture-sender"}
    if mode == "stale":
        entry["procStart"] = "Sat Jan  1 00:00:00 2000"
    elif mode not in ("missing_start", "legacy-peer"):
        entry["procStart"] = subprocess.check_output(
            ["/bin/ps", "-o", "lstart=", "-p", str(pid)], text=True, timeout=3, env=env).strip()
    (Path(env["CLAUDE_CONFIG_DIR"]) / "sessions" / f"{pid}.json").write_text(json.dumps(entry))


def run_ownership_fixture(mode, *, launcher, claude, inner_executable, outer_alias, inner_alias, shell,
                          outer, inner, ident, rollout, env):
    home = Path(env["CLAUDE_CONFIG_DIR"])
    outer_socket = "" if mode == "absent" else home / "outer.sock"
    nested = mode == "nested" or mode.startswith("nested-")
    probe = [sys.executable, str(Path(__file__).resolve()), inner if nested else outer]
    # In the unverified nested cases only the outer Claude names the target.
    # Bash must stay in the ancestry after starting its child.
    shell_command = [shell, "-c", '"$@"; exit $?', "bash"]
    if not nested or mode == "nested":
        probe.append(ident)
    child = [*shell_command, *probe]
    if nested:
        inner_mode = "current" if mode == "nested" else mode.removeprefix("nested-")
        inner_socket = "" if inner_mode == "absent" else home / "inner.sock"
        if mode != "nested":
            env = {**env, "FIXTURE_SENDER": "claude:" + outer}
        # The outer Bash keeps waiting while its subshell becomes the inner Claude.
        child = [shell, "-c", '(exec -a "$1" "${@:2}"); exit $?', "bash",
                 fixture_alias(inner_alias), str(inner_executable), str(inner_socket), "", "", *child]

    peer = []
    if mode == "competitor":
        codex = claude.parent / "codex"
        shutil.copy(launcher, codex)
        peer = ["--peer", str(codex), fixture_alias("codex"), "", ident]
    elif mode == "unrelated":
        legacy_socket = home / "legacy.sock"
        peer = ["--peer", str(claude), fixture_alias("claude"), str(legacy_socket), ""]

    argv = [fixture_alias(outer_alias), str(outer_socket), str(rollout) if mode == "holder" else "",
            ident, *peer, *child]
    competitor = None
    with fixture_process(claude, argv, env) as process:
        outer_pid = ready_pid(process)
        register(outer_pid, outer, "current" if nested else mode, outer_socket, env)
        pids = [outer_pid]
        if mode == "competitor":
            competitor = start_child(process)
        elif mode == "unrelated":
            register(start_child(process), inner, "legacy-peer", legacy_socket, env)
        if nested:
            inner_pid = start_child(process)
            register(inner_pid, inner, inner_mode, inner_socket, env)
            pids.append(inner_pid)
        commands = [subprocess.check_output(["/bin/ps", "-o", "comm=", "-p", str(pid)],
                                            text=True, timeout=3).strip() for pid in pids]
        output, _ = process.communicate(input="x", timeout=30)
        if process.returncode:
            raise subprocess.CalledProcessError(process.returncode, argv, output=output)

    result = json.loads(output)
    result.update(claude_pids=pids, claude_commands=commands)
    if competitor is not None:
        result["competitor"] = competitor
    return result


def ownership_probe(session, ident):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from agentpeers import codex_wake, native
    from agentpeers.core import current_actor

    result = {}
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


if __name__ == "__main__":
    print(json.dumps(ownership_probe(sys.argv[1], os.environ["FIXTURE_TARGET"])))
