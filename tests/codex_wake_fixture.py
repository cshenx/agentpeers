"""Run one fixture send through a real MCP server with gated wakes and no live routes."""
import importlib
import json
from pathlib import Path
import subprocess
import sys
import time


def main(source, package, actor, chat, message_id, named, outcome, gates):
    sys.path.insert(0, source)
    mcp = importlib.import_module(package + ".mcp")
    native = mcp.native
    wake = importlib.import_module(package + ".codex_wake")
    root = Path.cwd()
    gates = gates.split(",")
    owners = 0

    def hold(point, release):
        (root / f"{message_id}.{point}").touch()
        release = root / f"{message_id}.{release}"
        deadline = time.monotonic() + 10
        while not release.exists():
            if time.monotonic() >= deadline:
                raise AssertionError(f"fixture did not release {point} gate")

            time.sleep(0.005)

    def ownership(ident):
        nonlocal owners
        assert ident == chat.split(":", 1)[1], ident
        owners += 1
        gate = str(owners)
        if gate in gates:
            hold(f"owner{gate}", f"release{gate}")
        if outcome == "refusal":
            raise wake.NotWoken("refused_uncertain", "fixture could not verify ownership")
        return {"app": "/Fixture/ChatGPT.app"}

    def no_route(*args, **kwargs):
        if "delivery" in gates:
            hold("delivery", "releasedelivery")
        raise native.Unavailable("fixture has no live route", code="desktop_ipc_unsupported",
                                 live_delivery_attempted=False)

    def command(argv, **kwargs):
        ident = chat.split(":", 1)[1]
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
    wake.queue_binary = lambda: "/fixture/codex"
    wake.ownership = ownership
    wake.subprocess.run = command
    run_wake = wake.run_wake

    def run(*args, **kwargs):
        result = run_wake(*args, **kwargs)
        point = f"finalizing{owners}"
        if point in gates:
            hold(point, f"release-{point}")
        return result

    wake.run_wake = run
    mcp.serve(actor=actor)


if __name__ == "__main__":
    main(*sys.argv[1:])
