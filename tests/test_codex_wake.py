"""Opt-in wake for Codex chats with no live route (0.11). codex queue and open are always stubbed."""
from concurrent.futures import ThreadPoolExecutor
import errno
from contextlib import closing
import hashlib
import importlib
import io
import json
import os
from pathlib import Path
import select
import shutil
import signal
import sqlite3
import subprocess
from subprocess import run as run_process
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import uuid
import zipfile

from agentpeers import codex_wake, native
from agentpeers import __version__
from agentpeers.codex_wake import _launch_queue as launch_queue
from agentpeers.core import Bridge, AUTHORITY
from agentpeers.desktop_wake import enabled as desktop_wake_enabled, policy
from agentpeers.wake_filter import stale_wake
from codex_wake_owner_fixture import run_ownership_fixture

ROOT = Path(__file__).resolve().parent.parent
C = "codex:" + str(uuid.uuid4())
IDENT = C.split(":", 1)[1]
OTHER = "codex:" + str(uuid.uuid4())
A = "claude:" + str(uuid.uuid4())
QUEUE_ID = str(uuid.uuid4())
APP = "/Applications/ChatGPT.app"
NAME = "fixture-builder"
INBOX_SELECTION = "An AgentPeers inbox check selected this message for its response"

PINNED = "AgentPeers automatic wake (no new authority). Check unread AgentPeers inbox messages for this chat. If empty, stop."
PINNED_SHA256 = "3f4c4a3f743e89eced412b0cd8d1ab7996a11ae3d65eab14a25aeeaa11d4d847"


def no_route():
    return native.Unavailable("Desktop IPC connection failed", code="desktop_ipc_unsupported",
                              live_delivery_attempted=False)


def fake_launch(db, root, wake, command, env):
    return codex_wake.subprocess.run(command, capture_output=True, text=True, timeout=20, env=env)


class Fake:
    """Stub codex queue and open while allowing real sender liveness checks."""

    def __init__(self, queue=0, opened=0, queue_out=None, queue_error=None, open_error=None):
        self.calls, self.queue, self.opened, self.queue_error = [], queue, opened, queue_error
        self.queue_out = ("Queued message " + QUEUE_ID + " for thread " + IDENT + ".\n") if queue_out is None else queue_out
        self.open_error = open_error

    def __call__(self, argv, **kwargs):
        if argv[:2] == ["/bin/ps", "-p"] and argv[3:] == ["-o", "state="]:
            return run_process(argv, **kwargs)
        self.calls.append(list(argv))
        if argv[1:3] == ["queue", "--thread"]:
            if self.queue_error:
                raise self.queue_error
            return subprocess.CompletedProcess(argv, self.queue, self.queue_out if self.queue == 0 else "", "")
        if argv[0] == "/usr/bin/open":
            if self.open_error:
                raise self.open_error
            return subprocess.CompletedProcess(argv, self.opened, b"", b"")
        raise AssertionError("unexpected command " + repr(argv))


class Base(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        os.chmod(self.folder.name, 0o700)
        self.environment = patch.dict(os.environ, {"AGENTPEERS_HOME": self.folder.name})
        self.environment.start()
        os.environ.pop("AGENTPEERS_WAKE", None)
        os.environ.pop("PEERBRIDGE_WAKE", None)
        self.bridge = Bridge()
        self.patches = [patch.object(native, "send_codex", side_effect=no_route()),
                        patch.object(native, "codex_sessions", return_value=[]),
                        patch.object(native, "claude_sessions", return_value=[]),
                        patch.object(native, "receive_route", return_value={"session_id": A, "status": "available"}),
                        patch.object(codex_wake.platform, "system", return_value="Darwin"),
                        patch.object(codex_wake, "queue_binary", return_value="/fixture/codex"),
                        patch.object(codex_wake, "_launch_queue", side_effect=fake_launch),
                        patch.object(codex_wake, "ownership", return_value={"app": APP})]
        for item in self.patches:
            item.start()

    def tearDown(self):
        for item in self.patches:
            item.stop()
        self.bridge.db.close()
        self.environment.stop()
        self.folder.cleanup()

    def send(self, fake, text="fixture body", to=C, **options):
        with patch.object(codex_wake.subprocess, "run", side_effect=fake):
            return self.bridge.send(A, to, text, "test only", **({"expects": "ack", **options}))

    def queue_argv(self):
        return ["/fixture/codex", "queue", "--thread", IDENT, "--message", PINNED]

    def open_argv(self):
        return ["/usr/bin/open", "-g", "codex://threads/wake/" + IDENT]

    def set_retirement_registry(self, settings):
        registry = self.bridge.root / "retired-routes.json"
        registry.touch(mode=0o600)
        registry.write_text(json.dumps(settings))

    def send_with_pending_initial_wake(self, fake, during_ownership, *, body="first exact send"):
        entered, resume = threading.Event(), threading.Event()
        message_id = str(uuid.uuid4())

        def owner(ident, *, sender):
            if not entered.is_set():
                entered.set()
                if not resume.wait(10):
                    raise AssertionError("pending initial wake fixture did not resume")
            return {"app": APP}

        def send():
            with Bridge() as bridge:
                return bridge.send(A, C, body, "test only", expects="ack", ident=message_id)

        with patch.object(codex_wake, "ownership", side_effect=owner), \
             patch.object(codex_wake.subprocess, "run", side_effect=fake), \
             ThreadPoolExecutor(max_workers=1) as worker:
            pending = worker.submit(send)
            try:
                self.assertTrue(entered.wait(5))
                self.assertEqual(self.bridge.get(message_id)["wake"]["state"], "queueing")
                self.assertEqual(fake.calls, [])
                during_ownership(message_id)
            finally:
                resume.set()
            return pending.result(timeout=10)

    def send_with_pending_named_wake(self, fake, during_ownership, *, during_followup=None):
        entered, resume = threading.Event(), threading.Event()
        inventory = [{"id": C, "runtime": "codex", "name_address": NAME, "surface": "shared-server"}]

        def owner(ident, *, sender):
            if not entered.is_set():
                entered.set()
                if not resume.wait(10):
                    raise AssertionError("pending name fixture did not resume")
            elif during_followup is not None:
                during_followup()
            return {"app": APP}

        def send():
            with Bridge() as bridge:
                return bridge.send(A, NAME, "first named send", "test only", expects="ack")

        with patch.object(native, "codex_sessions", return_value=inventory), \
             patch.object(native, "claude_sessions", return_value=[]), \
             patch.object(codex_wake, "ownership", side_effect=owner), \
             patch.object(codex_wake.subprocess, "run", side_effect=fake), \
             ThreadPoolExecutor(max_workers=1) as worker:
            named = worker.submit(send)
            try:
                self.assertTrue(entered.wait(5))
                during_ownership()
            finally:
                resume.set()
            return named.result(timeout=10)

    def fixture_send(self, root, ident, to, *, legacy=False, chat=C, named="", outcome="queued", gates=""):
        return self.fixture_mcp(root, A, "send_message", fixture_id=ident, legacy=legacy, chat=chat, named=named,
                                outcome=outcome, gates=gates, to=to, id=ident, message="fixture message",
                                scope="test only", expects="ack")

    def fixture_mcp(self, root, actor, tool, *, fixture_id="", legacy=False, chat=C, named="",
                    outcome="queued", gates="", **arguments):
        source, package, version = ROOT, "agentpeers", __version__
        if legacy:
            source = Path(self.legacy.__file__).resolve().parents[1]
            package, version = "_agentpeers_0114", "0.11.4"
        requests = [{"jsonrpc": "2.0", "id": 1, "method": "initialize"},
                    {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                     "params": {"name": tool, "arguments": arguments}}]
        proc = run_process([sys.executable, "-I", "-B", str(Path(__file__).with_name("codex_wake_fixture.py")),
                            str(source), package, actor, fixture_id, named, outcome, gates],
                           input="".join(json.dumps(request) + "\n" for request in requests),
                           env={"AGENTPEERS_HOME": str(root), "CODEX_HOME": str(root / "codex"),
                                "CLAUDE_CONFIG_DIR": str(root / "claude"), "FIXTURE_CODEX_CHAT": chat},
                           cwd=root, check=True, text=True, capture_output=True, timeout=20)
        initialized, response = map(json.loads, proc.stdout.splitlines())
        self.assertEqual(initialized["result"]["serverInfo"]["version"], version)
        result = response["result"]
        self.assertFalse(result.get("isError"), result)
        return json.loads(result["content"][0]["text"])

    def wait_for_fixture_owner(self, root, ident, gate, pending):
        self.wait_for_fixture_gate(root, ident, f"owner{gate}", pending)

    def create_fixture_rollout(self, root):
        rollout = root / "codex" / "sessions" / "2026" / "11" / "29" / f"rollout-fixture-{IDENT}.jsonl"
        rollout.parent.mkdir(parents=True)
        rollout.touch()

    def wait_for_fixture_gate(self, root, ident, gate, pending):
        reached = root / f"{ident}.{gate}"
        deadline = time.monotonic() + 5
        while not reached.exists() and not pending.done() and time.monotonic() < deadline:
            time.sleep(0.005)
        self.assertTrue(reached.exists(), pending.result() if pending.done() else f"{gate} gate timed out")


class WakeText(unittest.TestCase):
    def test_wake_text_is_pinned_byte_for_byte(self):
        self.assertEqual(codex_wake.WAKE_TEXT, PINNED)
        self.assertEqual(codex_wake.WAKE_TEXT.encode("utf-8"), PINNED.encode("utf-8"))
        self.assertEqual(len(codex_wake.WAKE_TEXT.encode("utf-8")), 115)
        self.assertEqual(hashlib.sha256(codex_wake.WAKE_TEXT.encode("utf-8")).hexdigest(), PINNED_SHA256)
        for placeholder in ("{", "}", "%s", "<", ">"):
            self.assertNotIn(placeholder, codex_wake.WAKE_TEXT)


class OptIn(Base):
    def test_off_by_default_and_nothing_runs(self):
        fake = Fake()
        message = self.send(fake)
        self.assertEqual(fake.calls, [])
        self.assertIsNone(message["wake"])
        self.assertNotIn("receipt", message)
        self.assertTrue(message["mailbox_available"])
        self.assertFalse(message["local_recipient_verified"])
        self.assertTrue(message["delivery_note"].startswith("Saved locally under the exact session ID"))
        self.assertEqual(codex_wake.status(self.bridge.db, C)["chats"][0]["wake"], "off")

    def test_on_records_who_and_when(self):
        result = codex_wake.turn_on(self.bridge.db, C, None)["chats"][0]
        self.assertEqual((result["wake"], result["recorded"]), ("on", "on"))
        self.assertEqual(result["on_by"], "terminal user (no agent session detected)")
        self.assertIsInstance(result["on_at"], float)
        result = codex_wake.turn_on(self.bridge.db, IDENT, C)["chats"][0]
        self.assertEqual((result["chat"], result["on_by"]), (C, C))

    def test_caller_can_opt_in_with_equivalent_codex_uuid_spellings(self):
        compact = uuid.UUID(IDENT).hex
        for spelling in (IDENT.upper(), compact, compact.upper()):
            caller = "codex:" + spelling
            with self.subTest(caller=caller):
                result = codex_wake.turn_on(self.bridge.db, C, caller)["chats"][0]
                self.assertEqual((result["chat"], result["on_by"], result["recorded"]), (C, caller, "on"))
        self.assertEqual(len(codex_wake.status(self.bridge.db)["chats"]), 1)

    def test_a_sender_can_never_turn_it_on(self):
        other_compact = OTHER.removeprefix("codex:").replace("-", "").upper()
        for sender in (A, OTHER, "codex:" + other_compact,
                       "claude:" + IDENT, "claude:" + IDENT.replace("-", "").upper(), "codex:invalid"):
            with self.subTest(sender=sender), self.assertRaisesRegex(ValueError, "A sender can never turn it on"):
                codex_wake.turn_on(self.bridge.db, C, sender)
        self.assertEqual(codex_wake.status(self.bridge.db)["chats"], [])
        for bad in ("claude:" + IDENT, "reviewer", IDENT[:8], "codex:" + IDENT[:8]):
            with self.assertRaises(ValueError):
                codex_wake.turn_on(self.bridge.db, bad, None)

    def test_caller_comes_from_process_ancestry_not_from(self):
        parent = os.getppid()
        with patch.object(native, "claude_sessions", return_value=[{"pid": parent, "id": A}]), \
             patch.dict(os.environ, {"CODEX_THREAD_ID": IDENT, "AGENTPEERS_SESSION": C}):
            self.assertEqual(codex_wake.caller(), A)
        fake_ps = lambda argv, **k: subprocess.CompletedProcess(argv, 0, "1\n", "")
        with patch.object(native, "claude_sessions", return_value=[]), \
             patch.object(codex_wake.subprocess, "run", side_effect=fake_ps):
            with patch.dict(os.environ, {"CODEX_THREAD_ID": IDENT}):
                self.assertEqual(codex_wake.caller(), C)
            with patch.dict(os.environ, {}, clear=False):
                for name in ("CODEX_THREAD_ID", "AGENTPEERS_SESSION", "PEERBRIDGE_SESSION"):
                    os.environ.pop(name, None)
                self.assertIsNone(codex_wake.caller())
        with patch.object(native, "claude_sessions", side_effect=native.Unavailable("sandbox")):
            with self.assertRaisesRegex(ValueError, "wake not turned on"):
                codex_wake.caller()

    def test_cli_ignores_sender_override_and_records_the_chat_itself(self):
        from agentpeers import cli
        def run(*argv, by=None):
            out, err = io.StringIO(), io.StringIO()
            with patch.object(sys, "argv", ["agentpeers", *argv]), patch.object(codex_wake, "caller", return_value=by), \
                 patch("sys.stdout", out), patch("sys.stderr", err):
                try:
                    cli.main()
                    code = 0
                except SystemExit as exc:
                    code = exc.code
            return code, out.getvalue(), err.getvalue()
        for sender in ("claude:" + IDENT, OTHER):
            with self.subTest(sender=sender):
                code, _, err = run("--from", C, "wake", "on", C, by=sender)
                self.assertEqual(code, 1)
                self.assertIn("A sender can never turn it on", err)
        self.assertEqual(codex_wake.status(self.bridge.db)["chats"], [])
        caller = "codex:" + uuid.UUID(IDENT).hex.upper()
        code, out, _ = run("wake", "on", C, by=caller)
        self.assertEqual(code, 0)
        row = json.loads(out)["chats"][0]
        self.assertEqual((row["chat"], row["on_by"], row["recorded"]), (C, caller, "on"))
        self.assertEqual(run("wake", "on", "--all")[0], 1)
        self.assertEqual(run("wake", "off")[0], 1)
        code, out, _ = run("wake", "off", "--all", by=A)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["chats"][0]["off_by"], A)
        code, out, _ = run("wake", "status", C)
        self.assertEqual(json.loads(out)["chats"][0]["wake"], "off")
        self.assertIn("AGENTPEERS_WAKE=off", json.loads(out)["disclosure"])
        code, out, _ = run("wake", "on", C, "--if-unset", by=caller)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["chats"][0]["recorded"], "off")
        code, out, _ = run("wake", "on", OTHER, "--if-unset", by=OTHER)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["chats"][0]["recorded"], "on")
        self.assertEqual(run("wake", "on", OTHER, "--if-unset", by=A)[0], 1)

    def test_off_for_one_chat_and_for_all(self):
        codex_wake.turn_on(self.bridge.db, C, None)
        codex_wake.turn_on(self.bridge.db, OTHER, None)
        codex_wake.turn_off(self.bridge.db, C, A)
        self.assertFalse(codex_wake.enabled(self.bridge.db, C))
        self.assertTrue(codex_wake.enabled(self.bridge.db, OTHER))
        self.assertEqual(codex_wake.status(self.bridge.db, C)["chats"][0]["off_by"], A)
        codex_wake.turn_off(self.bridge.db, by=None, everything=True)
        self.assertFalse(codex_wake.enabled(self.bridge.db, OTHER))
        fake = Fake()
        self.send(fake)
        self.assertEqual(fake.calls, [])

    def test_cli_opt_out_before_launcher_claim_leaves_message_unread(self):
        for target in (C, "--all"):
            with self.subTest(target=target), tempfile.TemporaryDirectory() as directory, \
                 patch.dict(os.environ, {"AGENTPEERS_HOME": directory}), Bridge() as bridge, \
                 ThreadPoolExecutor(max_workers=1) as worker:
                root = bridge.root
                ident = str(uuid.uuid4())
                codex_wake.turn_on(bridge.db, C)
                pending = worker.submit(self.fixture_send, root, ident, C, gates="real-queue,preclaim")
                try:
                    self.wait_for_fixture_gate(root, ident, "preclaim", pending)
                    wake = bridge.get(ident)["wake"]
                    self.assertEqual(wake["state"], "queueing")
                    checked_at, started = bridge.db.execute(
                        "SELECT q.checked_at,l.started FROM wake_queue_checks q "
                        "JOIN wake_queue_launches l USING (wake_id) WHERE wake_id=?", (wake["id"],)).fetchone()
                    self.assertIsNotNone(checked_at)
                    self.assertEqual(started, 0)
                    off = run_process([sys.executable, "-B", "-m", "agentpeers", "wake", "off", target],
                                      env={"AGENTPEERS_HOME": str(root), "CLAUDE_CONFIG_DIR": str(root / "claude")},
                                      cwd=ROOT, check=True, text=True, capture_output=True, timeout=5)
                    self.assertEqual(json.loads(off.stdout)["chats"][0]["wake"], "off")
                finally:
                    (root / f"{ident}.release-preclaim").touch()

                saved = pending.result(timeout=10)
                self.assertFalse((root / "queue-effects.jsonl").exists())
                self.assertIsNone(saved["read_at"])
                self.assertEqual(saved["wake"]["id"], wake["id"])
                self.assertEqual(saved["wake"]["state"], "initial_skipped")
                self.assertEqual(saved["wake"]["detail"]["reason"], "wake was turned off before queueing")
                self.assertIs(saved["wake"]["detail"]["queue_attempted"], False)
                self.assertIs(saved["wake"]["detail"]["link_attempted"], False)
                self.assertEqual(saved["wake"], bridge.get(ident)["wake"])

    def test_cli_opt_out_waits_for_claimed_launchers_to_exec(self):
        for target in (C, "--all"):
            with self.subTest(target=target), tempfile.TemporaryDirectory() as directory, \
                 patch.dict(os.environ, {"AGENTPEERS_HOME": directory}), Bridge() as bridge, \
                 ThreadPoolExecutor(max_workers=2) as workers:
                root = bridge.root
                effects = root / "queue-effects.jsonl"
                pending = {}
                for chat in (C, OTHER):
                    ident = str(uuid.uuid4())
                    codex_wake.turn_on(bridge.db, chat)
                    sender = workers.submit(self.fixture_send, root, ident, chat, chat=chat,
                                            gates="real-queue,postclaim,queue-child")
                    pending[chat] = ident, sender
                    self.wait_for_fixture_gate(root, ident, "postclaim", sender)
                    wake = bridge.get(ident)["wake"]
                    self.assertEqual(wake["state"], "queueing")
                    self.assertEqual(bridge.db.execute("SELECT started FROM wake_queue_launches WHERE wake_id=?",
                                                       (wake["id"],)).fetchone()[0], 1)
                self.assertFalse(effects.exists())

                argv = [sys.executable, "-B", "-m", "agentpeers", "wake", "off", target]
                env = {"AGENTPEERS_HOME": str(root), "CLAUDE_CONFIG_DIR": str(root / "claude")}
                with subprocess.Popen(argv, env=env, cwd=ROOT, text=True, stdout=subprocess.PIPE,
                                      stderr=subprocess.PIPE) as off:
                    try:
                        deadline = time.monotonic() + 5
                        while codex_wake.recorded_on(bridge.db, C) and off.poll() is None and time.monotonic() < deadline:
                            time.sleep(0.005)
                        self.assertFalse(codex_wake.recorded_on(bridge.db, C))
                        self.assertEqual(codex_wake.recorded_on(bridge.db, OTHER), target == C)
                        self.assertFalse(select.select([off.stdout], [], [], 0.2)[0])
                        self.assertFalse(effects.exists())

                        ident, sender = pending[C]
                        (root / f"{ident}.release-postclaim").touch()
                        self.wait_for_fixture_gate(root, ident, "queue-child", sender)
                        other_id, other_sender = pending[OTHER]
                        if target == "--all":
                            self.assertFalse(select.select([off.stdout], [], [], 0.2)[0])
                            (root / f"{other_id}.release-postclaim").touch()
                            self.wait_for_fixture_gate(root, other_id, "queue-child", other_sender)

                        out, err = off.communicate(timeout=5)
                        self.assertEqual(off.returncode, 0, err)
                        disabled = (C, OTHER) if target == "--all" else (C,)
                        self.assertEqual({row["chat"]: row["wake"] for row in json.loads(out)["chats"]},
                                         dict.fromkeys(disabled, "off"))
                        self.assertEqual([json.loads(line) for line in effects.read_text().splitlines()],
                                         [[pending[chat][0], "queue"] for chat in disabled])
                        for chat in disabled:
                            fresh = self.fixture_send(root, str(uuid.uuid4()), chat, chat=chat, gates="real-queue")
                            self.assertIsNone(fresh["wake"])
                            self.assertIsNone(fresh["read_at"])
                    finally:
                        for ident, _ in pending.values():
                            (root / f"{ident}.release-postclaim").touch()
                            (root / f"{ident}.release-queue-child").touch()

                saved_messages = {ident: sender.result(timeout=5) for ident, sender in pending.values()}
                calls = [json.loads(line) for line in effects.read_text().splitlines()]
                for ident, saved in saved_messages.items():
                    self.assertIsNone(saved["read_at"])
                    self.assertEqual(saved["wake"]["state"], "queued")
                    self.assertEqual(saved["wake"], bridge.get(ident)["wake"])
                    self.assertEqual([action for message, action in calls if message == ident], ["queue", "open"])

    def test_cli_opt_out_times_out_for_suspended_launcher_after_sender_dies(self):
        root = self.bridge.root
        ident = str(uuid.uuid4())
        codex_wake.turn_on(self.bridge.db, C)
        with ThreadPoolExecutor(max_workers=1) as worker:
            pending = worker.submit(self.fixture_send, root, ident, C, gates="real-queue,postclaim")
            self.wait_for_fixture_gate(root, ident, "postclaim", pending)
            launcher = int((root / f"{ident}.launcher-pid").read_text())
            try:
                wake = self.bridge.get(ident)["wake"]
                sender, started, rowid = self.bridge.db.execute(
                    "SELECT l.sender_pid,l.started,s.rowid FROM wake_queue_launches l "
                    "JOIN wake_signals s ON s.id=l.wake_id WHERE l.wake_id=?", (wake["id"],)).fetchone()
                self.assertEqual(started, 1)
                os.kill(launcher, signal.SIGSTOP)
                os.kill(sender, signal.SIGKILL)
                with self.assertRaises(subprocess.CalledProcessError) as killed:
                    pending.result(timeout=5)
                self.assertEqual(killed.exception.returncode, -signal.SIGKILL)

                off = run_process([sys.executable, "-B", "-m", "agentpeers", "wake", "off", "--all"],
                                  env={"AGENTPEERS_HOME": str(root), "CLAUDE_CONFIG_DIR": str(root / "claude")},
                                  cwd=ROOT, text=True, capture_output=True, timeout=25)
                self.assertEqual(off.returncode, 1, (off.stdout, off.stderr))
                self.assertEqual(off.stdout, "")
                error = json.loads(off.stderr)["error"]
                self.assertIn("Wake is off in the message store", error)
                self.assertIn("timed out waiting for a claimed Codex launcher", error)
                self.assertIn("may still start the queue command", error)
                self.assertFalse(codex_wake.recorded_on(self.bridge.db, C))
                with codex_wake.pre_exec_lock(root / "messages.sqlite3", rowid) as acquired:
                    self.assertIs(acquired, False)
                fresh = self.fixture_send(root, str(uuid.uuid4()), C, gates="real-queue")
                self.assertIsNone(fresh["wake"])
                self.assertIsNone(fresh["read_at"])
                effects = root / "queue-effects.jsonl"
                self.assertFalse(effects.exists())

                (root / f"{ident}.release-postclaim").touch()
                os.kill(launcher, signal.SIGCONT)
                launcher = None
                deadline = time.monotonic() + 5
                while (not effects.exists() or not effects.stat().st_size) and time.monotonic() < deadline:
                    time.sleep(0.005)
                self.assertEqual([json.loads(line) for line in effects.read_text().splitlines()], [[ident, "queue"]])
                self.assertEqual(self.bridge.get(ident)["wake"], wake)
            finally:
                if launcher is not None:
                    try:
                        os.kill(launcher, signal.SIGKILL)
                    except ProcessLookupError:
                        pass

    def test_launcher_refuses_to_queue_without_its_pre_exec_lock(self):
        root = self.bridge.root
        codex_wake.turn_on(self.bridge.db, C)
        (root / "wake-launch.lock").mkdir()
        saved = self.fixture_send(root, str(uuid.uuid4()), C, gates="real-queue")
        self.assertFalse((root / "queue-effects.jsonl").exists())
        self.assertIsNone(saved["read_at"])
        self.assertEqual(saved["wake"]["state"], "failed")
        self.assertEqual(saved["wake"]["detail"]["reason"], "Could not lock the Codex queue launcher")
        self.assertIs(saved["wake"]["detail"]["queue_attempted"], False)

    def test_environment_off_overrides_everything(self):
        codex_wake.turn_on(self.bridge.db, C, None)
        policy(True)
        with patch.dict(os.environ, {"AGENTPEERS_WAKE": "off"}):
            fake = Fake()
            message = self.send(fake)
            self.assertEqual(fake.calls, [])
            self.assertIsNone(message["wake"])
            state = codex_wake.status(self.bridge.db, C)
            self.assertEqual((state["chats"][0]["recorded"], state["chats"][0]["wake"]), ("on", "off"))
            self.assertEqual(state["override"], "AGENTPEERS_WAKE=off")
            self.assertFalse(desktop_wake_enabled())
            rows = codex_wake.annotate([{"id": C}])
            self.assertEqual(rows[0]["wake"], "off")
        for value in ("OFF", "0", "no"):
            with patch.dict(os.environ, {"AGENTPEERS_WAKE": value}):
                self.assertTrue(codex_wake.overridden())
        with patch.dict(os.environ, {"AGENTPEERS_WAKE": "on"}):
            self.assertFalse(codex_wake.overridden())
            self.assertTrue(desktop_wake_enabled())


class WakeOnSend(Base):
    def setUp(self):
        super().setUp()
        codex_wake.turn_on(self.bridge.db, C, None)

    def test_already_retired_chat_with_stored_wake_on_cannot_queue(self):
        self.set_retirement_registry([{"retired": C, "replacement": OTHER}])
        self.assertTrue(codex_wake.enabled(self.bridge.db, C))
        fake = Fake()
        with self.assertRaisesRegex(ValueError, "is retired"):
            self.send(fake)
        self.assertEqual(fake.calls, [])
        self.assertEqual(self.bridge.inbox(C), [])
        self.assertEqual(self.bridge.db.execute("SELECT count(*) FROM wake_signals").fetchone()[0], 0)

    def test_fresh_roster_check_blocks_queue_after_ownership_check(self):
        root = Path(self.folder.name)
        roster = root / "roster.json"
        self.set_retirement_registry({"roster_file": str(roster)})
        name = "fixture-builder"
        sessions = [{"id": C, "runtime": "codex", "name_address": name, "surface": "shared-server"}]
        retired_chat = json.dumps([{"retired": C, "replacement": OTHER}])
        retired_name = json.dumps([{"retired": name, "replacement": OTHER}])
        cases = [
            (C, retired_chat, "refused_retired"),
            (name, retired_chat, "refused_retired"),
            (C, "{", "refused_retirement_unverified"),
            (name, retired_name, "refused_retired"),
        ]
        for address, contents, state in cases:
            with self.subTest(address=address, roster=contents):
                roster.write_text("[]")
                update = root / "next.json"
                update.write_text(contents)

                def owner(ident, *, sender):
                    # Replace the active roster during ownership, after the send's earlier checks.
                    update.replace(roster)
                    return {"app": APP}

                fake = Fake()
                with patch.object(codex_wake, "ownership", side_effect=owner) as ownership, \
                     patch.object(native, "codex_sessions", return_value=sessions), \
                     patch.object(native, "claude_sessions", return_value=[]):
                    message = self.send(fake, to=address)
                    self.assertEqual(message["wake"]["state"], state)
                    roster.write_text("[]")
                    reused = self.send(fake, to=address, ident=message["id"])
                ownership.assert_called_once_with(IDENT, sender=A)
                self.assertEqual(fake.calls, [])
                self.assertFalse(message["wake"]["detail"]["queue_attempted"])
                self.assertFalse(message["wake"]["detail"]["link_attempted"])
                self.assertTrue(message["mailbox_available"])
                self.assertIsNone(message["read_at"])
                self.assertEqual((message["requested_to"], message["recipient"]), (address, C))
                self.assertEqual(message["wake"]["chat"], C)
                self.assertTrue(codex_wake.enabled(self.bridge.db, C))
                self.assertTrue(reused["reused_id"])
                self.assertEqual(reused["wake"], message["wake"])

    def test_retired_name_does_not_block_exact_id_wake(self):
        name = "fixture-builder"
        sessions = [{"id": C, "runtime": "codex", "name_address": name, "surface": "shared-server"}]
        self.set_retirement_registry([{"retired": name, "replacement": OTHER}])
        fake = Fake()
        with patch.object(native, "codex_sessions", return_value=sessions), \
             patch.object(native, "claude_sessions", return_value=[]):
            active = self.send(fake)
        self.assertEqual(active["wake"]["state"], "queued")
        self.assertEqual(fake.calls, [self.queue_argv(), self.open_argv()])

    def test_saves_then_queues_the_constant_then_opens_the_link(self):
        fake = Fake()
        message = self.send(fake)
        self.assertEqual(fake.calls, [self.queue_argv(), self.open_argv()])
        self.assertEqual(message["status"], "unavailable")
        self.assertTrue(message["local_recipient_verified"])
        self.assertIsNone(message["read_at"])
        self.assertEqual(message["receipt"], "saved unread; wake queued")
        self.assertEqual(message["wake"]["state"], "queued")
        self.assertEqual(message["wake"]["detail"]["queued_message"], QUEUE_ID)
        self.assertFalse(message["wake"]["coalesced"])
        self.assertTrue(message["delivery_note"].startswith("Saved unread; wake queued. Not delivered"))
        self.assertIn("recipient's AgentPeers mailbox", message["delivery_note"])
        self.assertIn("uses codex queue for a fixed signal", message["delivery_note"])
        self.assertIn("ChatGPT app's wake link", message["delivery_note"])
        self.assertIn("wake signal asks the chat", message["destination_note"])
        for field in ("receipt", "delivery"):
            self.assertNotIn("delivered", message[field])
        self.assertEqual(self.bridge.inbox(C)[0]["body"], "fixture body")
        read = self.bridge.ack(message["id"], C)
        self.assertEqual((read["delivery"], read["receipt"]), ("read", "read"))

    def test_no_reply_is_saved_without_wake(self):
        fake = Fake()
        message = self.send(fake, expects="none")
        self.assertEqual(fake.calls, [])
        self.assertEqual(message["receipt"], "saved unread; not woken: no reply expected")
        self.assertIn("Saved locally under the exact session ID", message["delivery_note"])
        self.assertFalse(message["local_recipient_verified"])
        self.assertNotIn("delivered", message["receipt"])
        self.assertIsNone(message["read_at"])
        self.assertEqual(self.bridge.get(message["id"])["receipt"], message["receipt"])
        self.assertEqual(self.bridge.inbox(C, unread=True)[0]["id"], message["id"])

    def test_reply_expected_still_wakes(self):
        fake = Fake()
        message = self.send(fake, expects="reply")
        self.assertEqual(fake.calls, [self.queue_argv(), self.open_argv()])
        self.assertEqual(message["receipt"], "saved unread; wake queued")

    def test_action_without_written_reply_wakes_once_and_keeps_fyi_quiet(self):
        from agentpeers.mcp import dispatch

        fake = Fake()
        with patch.object(codex_wake.subprocess, "run", side_effect=fake):
            args = {"to": C, "scope": "test only"}
            fyi = dispatch("send_message", {**args, "message": "FYI", "expects": "none"}, A)
            self.assertEqual(fake.calls, [])
            self.assertEqual(fyi["wake"]["state"], "no_reply_expected")
            action = {**args, "id": str(uuid.uuid4()), "message": "do the work", "expects": "action"}
            first = dispatch("send_message", action, A)
            second = dispatch("send_message", {**action, "id": str(uuid.uuid4())}, A)
            self.assertEqual(fake.calls, [self.queue_argv(), self.open_argv()])
            self.assertEqual(first["expects"], "action")
            self.assertEqual(first["wake"]["id"], second["wake"]["id"])
            self.assertTrue(second["wake"]["coalesced"])
            for row in self.bridge.inbox(C, unread=True):
                self.bridge.ack(row["id"], C)
            repeated = dispatch("send_message", action, A)
            self.assertEqual(repeated["receipt"], "read")
            self.assertEqual(fake.calls, [self.queue_argv(), self.open_argv()])

    def test_alternate_uuid_spelling_uses_the_opted_in_codex_mailbox(self):
        from agentpeers.mcp import dispatch

        identifier = uuid.UUID(IDENT)
        for spelling in (IDENT.upper(), identifier.hex, identifier.urn):
            with self.subTest(spelling=spelling):
                args = {"to": "codex:" + spelling, "message": "fixture", "scope": "test only",
                        "expects": "reply", "id": str(uuid.uuid4())}
                fake = Fake()
                with patch.object(codex_wake.subprocess, "run", side_effect=fake):
                    message = dispatch("send_message", args, actor=A)
                    repeated = dispatch("send_message", args, actor=A)
                    canonical_retry = dispatch("send_message", {**args, "to": C}, actor=A)
                    self.assertTrue(canonical_retry["reused_id"])
                    self.assertFalse(canonical_retry["submission_attempted"])
                    self.assertEqual(canonical_retry["requested_to"], args["to"])
                self.assertEqual(message["requested_to"], args["to"])
                self.assertTrue(message["mailbox_available"])
                self.assertIsNotNone(message["wake"])
                self.assertEqual(message["wake"]["state"], "queued")
                self.assertEqual(message["recipient"], args["to"])
                self.assertTrue(repeated["reused_id"])
                self.assertFalse(repeated["submission_attempted"])
                self.assertEqual(repeated["wake"], message["wake"])
                self.assertIn("Do not resend", repeated["delivery_note"])
                self.assertEqual(repeated["reuse_note"],
                                 "Existing receipt returned. No message was resent and no new wake was queued.")
                self.assertEqual(fake.calls, [self.queue_argv(), self.open_argv()])
                self.assertIsNotNone(codex_wake.outstanding(self.bridge.db, C, time.time()))
                inbox = dispatch("inbox", {"unread": True}, actor=args["to"])
                self.assertEqual([row["id"] for row in inbox], [message["id"]])
                self.assertIsNone(codex_wake.outstanding(self.bridge.db, C, time.time()))
                read = dispatch("acknowledge", {"id": message["id"]}, actor=C)
                self.assertEqual(read["read_by"], C)

    def test_no_reply_then_reply_wakes_and_collects_both(self):
        fake = Fake()
        first = self.send(fake, "held", expects="none")
        second = self.send(fake, "request", expects="reply")
        self.assertEqual(fake.calls, [self.queue_argv(), self.open_argv()])
        self.assertFalse(second["wake"]["coalesced"])
        self.assertEqual({m["id"] for m in self.bridge.inbox(C, unread=True)},
                         {first["id"], second["id"]})

    def test_default_reply_to_chat_queues_wake(self):
        with patch.object(native, "claude_sessions", return_value=[{"id": A}]), \
             patch.object(native, "send_claude", return_value={"transport": "claude-native-inbox"}):
            question = self.bridge.send(C, A, "question", "test only", expects="reply")
        fake = Fake()
        with patch.object(codex_wake.subprocess, "run", side_effect=fake):
            reply = self.bridge.reply(question["id"], A, "answer")
        self.assertEqual(reply["expects"], "none")
        self.assertEqual(fake.calls, [self.queue_argv(), self.open_argv()])
        self.assertEqual(reply["receipt"], "saved unread; wake queued")

    def test_held_note_then_default_reply_wakes_and_collects_both(self):
        with patch.object(native, "claude_sessions", return_value=[{"id": A}]), \
             patch.object(native, "send_claude", return_value={"transport": "claude-native-inbox"}):
            question = self.bridge.send(C, A, "question", "test only", expects="reply")
        fake = Fake()
        note = self.send(fake, "held", expects="none")
        with patch.object(codex_wake.subprocess, "run", side_effect=fake):
            reply = self.bridge.reply(question["id"], A, "answer")
        self.assertEqual(fake.calls, [self.queue_argv(), self.open_argv()])
        self.assertEqual(reply["receipt"], "saved unread; wake queued")
        self.assertEqual({m["id"] for m in self.bridge.inbox(C, unread=True)},
                         {note["id"], reply["id"]})

    def test_no_peer_content_ever_goes_into_the_wake(self):
        marker = "PEER-" + uuid.uuid4().hex
        fake = Fake()
        message = self.send(fake, text="body " + marker + " $(touch x) `id`", summary="summary " + marker,
                            record_ref="ref-" + marker, decision_id="decision-" + marker)
        flat = json.dumps(fake.calls)
        for value in (marker, A, "test only", message["id"]):
            self.assertNotIn(value, flat)
        self.assertEqual(fake.calls[0][-1], PINNED)
        self.assertEqual(fake.calls[0][:4], ["/fixture/codex", "queue", "--thread", IDENT])

    def test_live_route_unconfirmed_and_claude_recipients_never_wake(self):
        fake = Fake()
        with patch.object(native, "send_codex", return_value={"transport": "codex-shared-server"}):
            self.assertEqual(self.send(fake)["status"], "submitted")
        with patch.object(native, "send_codex", side_effect=native.Unconfirmed("maybe")):
            self.assertEqual(self.send(fake)["status"], "unconfirmed")
        with patch.object(native, "claude_sessions", return_value=[]):
            self.assertEqual(self.send(fake, to=A.replace(A.split(":")[1], str(uuid.uuid4())))["status"], "unavailable")
        self.assertEqual(fake.calls, [])

    def test_coalesces_until_the_chat_reads_its_inbox(self):
        fake = Fake()
        first = self.send(fake, "one")
        second = self.send(fake, "two")
        third = self.send(fake, "three")
        self.assertEqual(fake.calls, [self.queue_argv(), self.open_argv()])
        self.assertEqual(second["wake"]["id"], first["wake"]["id"])
        self.assertTrue(second["wake"]["coalesced"] and third["wake"]["coalesced"])
        self.assertEqual(second["receipt"], "saved unread; wake queued")
        self.assertIn("The signal was queued and the app link was requested.", second["wake"]["note"])
        self.assertIn("asks the chat to check its inbox", second["wake"]["note"])
        self.assertIn("shares a wake", second["delivery_note"])
        # The woken chat reads its inbox: later messages may arrive after that read, so they get a new wake.
        self.assertEqual([m["body"] for m in self.bridge.inbox(C, unread=True)], ["three", "two", "one"])
        self.assertEqual(self.bridge.get(second["id"])["receipt"], "saved unread; wake queued")
        read = self.bridge.ack(second["id"], C)
        self.assertEqual((read["receipt"], read["wake"]["receipt"]), ("read", "read"))
        self.assertTrue(read["wake"]["coalesced"])
        self.assertEqual(read["wake"]["id"], first["wake"]["id"])
        self.assertIn("The recipient has acknowledged this message.", read["wake"]["note"])
        self.assertNotIn("check its inbox", read["wake"]["note"])
        fourth = self.send(fake, "four")
        self.assertEqual(len(fake.calls), 4)
        self.assertNotEqual(fourth["wake"]["id"], first["wake"]["id"])
        self.assertFalse(fourth["wake"]["coalesced"])

    def test_coalescing_uses_equivalent_legacy_reads_and_ignores_other_chats(self):
        fake = Fake()
        identifier = uuid.UUID(IDENT)
        with patch.object(codex_wake.time, "time", return_value=100):
            first = self.send(fake, "one")
        # Older clients store the literal actor in the shared inbox_reads table.
        with self.bridge.db:
            self.bridge.db.executemany("INSERT INTO inbox_reads VALUES (?,?)", [
                (C, 90), (OTHER, 101), ("claude:" + IDENT, 102),
            ])
        with patch.object(codex_wake.time, "time", return_value=103):
            shared = self.send(fake, "two")
        self.assertTrue(shared["wake"]["coalesced"])
        self.assertEqual(shared["wake"]["id"], first["wake"]["id"])

        with self.bridge.db:
            self.bridge.db.execute("INSERT INTO inbox_reads VALUES (?,?)", ("codex:" + identifier.hex.upper(), 104))
        with patch.object(codex_wake.time, "time", return_value=105):
            fresh = self.send(fake, "three")
        self.assertIsNone(self.bridge.get(first["id"])["read_at"])
        self.assertFalse(fresh["wake"]["coalesced"])
        self.assertNotEqual(fresh["wake"]["id"], first["wake"]["id"])
        self.assertEqual(fake.calls, [self.queue_argv(), self.open_argv()] * 2)

    def test_every_covered_message_read_ends_coalescing(self):
        fake = Fake()
        first = self.send(fake, "one")
        self.bridge.ack(first["id"], C)
        self.send(fake, "two")
        self.assertEqual(len(fake.calls), 4)

    def test_fresh_mail_shares_an_older_wake_confirmed_pending_in_codex(self):
        desktop = Fake()
        first = self.send(desktop, "first")
        self.bridge.inbox(C, unread=True)
        self.bridge.ack(first["id"], C)
        with (patch.object(native, "AppServer") as server,
              patch.object(codex_wake, "ownership", return_value={"rollout_held_by_app": [123]})):
            rpc = server.return_value.__enter__.return_value
            rpc.call.return_value = {"data": [{"id": QUEUE_ID, "input": [{"type": "text", "text": PINNED}]}]}
            second = self.send(desktop, "second")
            self.assertTrue(second["wake"]["coalesced"])
            self.assertEqual(second["wake"]["id"], first["wake"]["id"])
            rpc.call.return_value["data"][0]["input"][0]["text"] = codex_wake.LEGACY_WAKE_TEXT
            sent_later = time.time() + codex_wake.COALESCE_SECONDS + 1
            with patch.object(codex_wake.time, "time", return_value=sent_later):
                third = self.send(desktop, "third")
                self.assertEqual(third["wake"]["id"], first["wake"]["id"])
            rpc.call.assert_called_with("thread/queue/list", {"threadId": IDENT, "limit": 100})
            self.assertEqual(desktop.calls, [self.queue_argv(), self.open_argv()])
            for row in self.bridge.inbox(C, unread=True):
                self.bridge.ack(row["id"], C)
            rpc.call.return_value = {"data": [{"id": QUEUE_ID, "input": [{"type": "text", "text": "Edited"}]}]}
            fresh = self.send(desktop, "fresh")
            self.assertNotEqual(fresh["wake"]["id"], first["wake"]["id"])
            self.assertEqual(desktop.calls, [self.queue_argv(), self.open_argv()] * 2)

    def test_persisted_wake_cannot_replace_opening_an_inactive_chat(self):
        desktop = Fake()
        first = self.send(desktop, "first")
        row, = self.bridge.inbox(C, unread=True)
        self.bridge.ack(row["id"], C)
        with patch.object(codex_wake, "_wake_still_queued", return_value=True) as pending:
            fresh = self.send(desktop, "fresh")
        pending.assert_called_once_with(C, QUEUE_ID)
        self.assertNotEqual(fresh["wake"]["id"], first["wake"]["id"])
        self.assertEqual(desktop.calls, [self.queue_argv(), self.open_argv()] * 2)

    def test_inbox_check_during_queue_lookup_avoids_another_wake(self):
        desktop = Fake()
        first = self.send(desktop, "first")
        self.bridge.inbox(C, unread=True)
        self.bridge.ack(first["id"], C)

        def read_during_lookup(_chat, _queue):
            # Use a second connection. The lookup must leave the mailbox unlocked.
            with Bridge() as recipient:
                row, = recipient.inbox(C, unread=True)
                self.assertEqual(row["body"], "second")
                recipient.ack(row["id"], C)
            return False

        with patch.object(codex_wake, "_wake_still_queued", side_effect=read_during_lookup):
            second = self.send(desktop, "second")
        self.assertIsNone(second["wake"])
        self.assertIsNotNone(second["read_at"])
        self.assertEqual(desktop.calls, [self.queue_argv(), self.open_argv()])

    def test_stale_wake_stops_coalescing(self):
        fake = Fake()
        self.send(fake, "one")
        later = codex_wake.time.time() + codex_wake.COALESCE_SECONDS + 1
        with patch.object(codex_wake.time, "time", return_value=later):
            self.send(fake, "two")
        self.assertEqual(len(fake.calls), 4)

    def test_failed_queue_is_recorded_and_never_retried(self):
        fake = Fake(queue=1)
        message = self.send(fake)
        self.assertEqual(fake.calls, [self.queue_argv()])
        self.assertEqual(message["wake"]["state"], "failed")
        self.assertEqual(message["receipt"], "saved unread; wake failed, not retried")
        self.assertTrue(message["delivery_note"].startswith("Saved unread; wake failed, not retried. Not delivered."))
        self.assertIn("recipient's AgentPeers mailbox", message["delivery_note"])
        # Only a later, different message makes a new attempt; the failed one is not repeated.
        self.send(Fake(queue=1))
        self.assertEqual(len(fake.calls), 1)

    def test_uncertain_queue_never_opens_or_retries_and_still_coalesces(self):
        for fake in (Fake(queue_error=subprocess.TimeoutExpired("codex", 20)), Fake(queue_out="something else\n")):
            with self.subTest(fake=fake):
                message = self.send(fake)
                following = self.send(fake)
                wake = following["wake"]
                self.assertTrue(wake["coalesced"])
                self.assertEqual(wake["id"], message["wake"]["id"])
                self.assertEqual(wake["state"], "uncertain")
                self.assertFalse(wake["detail"]["link_attempted"])
                self.assertEqual(following["receipt"], "saved unread; wake uncertain, not retried")
                self.assertIn("The shared wake outcome is uncertain.", wake["note"])
                self.assertIn("The app link was never attempted.", wake["note"])
                self.assertIn("AgentPeers will never retry it automatically.", wake["note"])
                self.assertNotIn("check its inbox", wake["note"])
                self.assertEqual(self.bridge.get(following["id"])["wake"], wake)
                self.assertEqual(fake.calls, [self.queue_argv()])
                self.bridge.inbox(C, unread=True)

    def test_timeout_before_launcher_claim_allows_new_wake(self):
        self.check_launcher_timeout(claimed=False)

    def test_timeout_after_launcher_claim_shares_uncertain_wake(self):
        self.check_launcher_timeout(claimed=True)

    def check_launcher_timeout(self, *, claimed):
        root = self.bridge.root
        binary = root / "codex"
        effects = root / "queue-effects"
        script = "#!/bin/sh\nprintf 'queue\\n' >> queue-effects\n"
        success = f"printf 'Queued message {QUEUE_ID}\\n'\n"
        binary.write_text(script + ("exec /bin/sleep 30\n" if claimed else success))
        binary.chmod(0o700)
        fake = Fake()
        timeout_claims = []

        def command(argv, **kwargs):
            if argv[0] != sys.executable:
                return fake(argv, **kwargs)
            if timeout_claims:
                return run_process(argv, cwd=root, **kwargs)
            kwargs["timeout"] = 3 if claimed else 0.5
            try:
                with closing(sqlite3.connect(root / "messages.sqlite3")) as blocker:
                    if not claimed:
                        # Block the real launcher's write until the subprocess timeout reaps it.
                        blocker.execute("BEGIN IMMEDIATE")
                    return run_process(argv, cwd=root, **kwargs)
            except subprocess.TimeoutExpired:
                (started,), = self.bridge.db.execute("SELECT started FROM wake_queue_launches")
                timeout_claims.append(started)
                raise

        with patch.object(codex_wake, "_launch_queue", launch_queue), \
             patch.object(codex_wake, "queue_binary", return_value=str(binary)):
            first = self.send(command)
            wake = first["wake"]
            self.assertEqual(timeout_claims, [int(claimed)], wake)
            self.assertEqual(wake["state"], "uncertain" if claimed else "failed")
            self.assertIs(wake["detail"]["queue_attempted"], claimed)
            self.assertIs(wake["detail"]["link_attempted"], False)
            self.assertEqual(effects.exists(), claimed)
            self.assertEqual(fake.calls, [])

            binary.write_text(script + success)
            retry = self.send(command, ident=first["id"])
            self.assertTrue(retry["reused_id"])
            self.assertEqual(retry["wake"], wake)
            following = self.send(command, "later message")

        following_wake = following["wake"]
        self.assertEqual(following_wake["id"] == wake["id"], claimed)
        self.assertEqual(following_wake["state"], "uncertain" if claimed else "queued")
        self.assertEqual(following_wake["coalesced"], claimed)
        self.assertEqual(effects.read_text().splitlines(), ["queue"])
        self.assertEqual(fake.calls, [] if claimed else [self.open_argv()])
        inbox = self.bridge.inbox(C, unread=True)
        self.assertEqual({row["id"] for row in inbox}, {first["id"], following["id"]})

    def test_coalesced_pending_receipt_reflects_later_queue_or_link_failure(self):
        for fake, state, receipt, note, calls in (
            (Fake(queue=1), "failed", "wake failed, not retried", "The shared wake failed.", [self.queue_argv()]),
            (Fake(opened=1), "link_failed", "wake queued but the app link failed, not retried",
             "The app link request failed.", [self.queue_argv(), self.open_argv()]),
        ):
            with self.subTest(state=state):
                pending = []

                def run(argv, **kwargs):
                    if argv == self.queue_argv():
                        with Bridge() as bridge:
                            pending.append(bridge.send(A, C, "joins pending wake", "test only", expects="ack"))
                    return fake(argv, **kwargs)

                first = self.send(run)
                self.assertEqual(len(pending), 1)
                following = pending[0]
                self.assertEqual(following["receipt"], "saved unread; wake not yet confirmed")
                self.assertTrue(following["wake"]["coalesced"])
                with patch.object(codex_wake.subprocess, "run", side_effect=fake):
                    updated = self.bridge.get(following["id"])
                    self.assertEqual(updated["wake"]["id"], first["wake"]["id"])
                    self.assertEqual(updated["wake"]["state"], state)
                    self.assertEqual(updated["receipt"], "saved unread; " + receipt)
                    self.assertIn(note, updated["wake"]["note"])
                    self.assertIn("AgentPeers will never retry it automatically.", updated["wake"]["note"])
                    self.assertNotIn("check its inbox", updated["wake"]["note"])
                    self.assertEqual(fake.calls, calls)

    def test_link_timeout_updates_pending_receipts_and_coalesces_later_sends(self):
        fake = Fake(open_error=subprocess.TimeoutExpired(self.open_argv(), 10))
        pending = []

        def run(argv, **kwargs):
            if argv == self.open_argv():
                with Bridge() as bridge:
                    pending.append(bridge.send(A, C, "joins pending link", "test only", expects="ack"))
            return fake(argv, **kwargs)

        first = self.send(run, "first")
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["wake"]["state"], "queueing")
        self.assertTrue(pending[0]["wake"]["coalesced"])
        self.assertEqual(pending[0]["receipt"], "saved unread; wake not yet confirmed")
        self.assertIn("The shared wake outcome is still pending.", pending[0]["wake"]["note"])

        later = self.send(fake, "joins timed-out link")
        updated = self.bridge.get(pending[0]["id"])
        wake_id = first["wake"]["id"]
        saved_state, detail = self.bridge.db.execute(
            "SELECT state,detail FROM wake_signals WHERE id=?", (wake_id,)).fetchone()
        self.assertEqual(saved_state, "uncertain")
        self.assertEqual(json.loads(detail), first["wake"]["detail"])
        receipt = "saved unread; wake queued, app link outcome uncertain after timeout, not retried"
        for message in (first, updated, later):
            wake = message["wake"]
            self.assertEqual((wake["id"], wake["state"]), (wake_id, "link_uncertain"))
            self.assertEqual(wake["detail"]["queued_message"], QUEUE_ID)
            self.assertTrue(wake["detail"]["link_attempted"])
            self.assertIn("timed out", wake["detail"]["reason"])
            self.assertEqual(message["receipt"], receipt)
            self.assertIn("app link outcome uncertain after timeout", message["delivery_note"])
            self.assertIn("a wake signal asks the chat", message["destination_note"])
            self.assertIsNone(message["read_at"])
        for message in (updated, later):
            self.assertTrue(message["wake"]["coalesced"])
            note = message["wake"]["note"]
            self.assertIn("The signal was queued. The app link request timed out and its outcome is unknown.", note)
            self.assertIn("AgentPeers will never retry it automatically.", note)
            self.assertNotIn("The app link was never attempted.", note)
        self.assertEqual(fake.calls, [self.queue_argv(), self.open_argv()])

        expires = first["wake"]["queued_at"] + codex_wake.COALESCE_SECONDS
        with patch.object(codex_wake.time, "time", return_value=expires + 1):
            reused = self.send(fake, "first", ident=first["id"])
            self.assertTrue(reused["reused_id"])
            self.assertEqual(reused["wake"]["id"], wake_id)
            self.assertEqual(fake.calls, [self.queue_argv(), self.open_argv()])
            fresh = Fake()
            new = self.send(fresh, "new wake after expiry")
        self.assertNotEqual(new["wake"]["id"], wake_id)
        self.assertFalse(new["wake"]["coalesced"])
        self.assertEqual(fresh.calls, [self.queue_argv(), self.open_argv()])

    def test_reopening_store_converts_earlier_link_timeout_state(self):
        fake = Fake(open_error=subprocess.TimeoutExpired(self.open_argv(), 10))
        message = self.send(fake)
        wake = message["wake"]
        with self.bridge.db:
            self.bridge.db.execute("UPDATE wake_signals SET state='link_uncertain' WHERE id=?", (wake["id"],))
        with Bridge() as reopened:
            row = reopened.db.execute("SELECT state FROM wake_signals WHERE id=?", (wake["id"],)).fetchone()
            self.assertEqual(row["state"], "uncertain")
            self.assertEqual(reopened.get(message["id"])["wake"], wake)
        self.assertEqual(fake.calls, [self.queue_argv(), self.open_argv()])

    def test_missing_cli_and_failed_link_are_recorded(self):
        message = self.send(Fake(queue_error=FileNotFoundError("codex")))
        self.assertEqual(message["wake"]["state"], "failed")
        fake = Fake(opened=1)
        message = self.send(fake)
        self.assertEqual(fake.calls, [self.queue_argv(), self.open_argv()])
        self.assertEqual(message["wake"]["state"], "link_failed")
        self.assertIn("app link failed", message["receipt"])
        following = self.send(fake, "follows failed app link")
        self.assertNotEqual(following["wake"]["id"], message["wake"]["id"])
        self.assertEqual(fake.calls, [self.queue_argv(), self.open_argv()] * 2)

    def test_other_systems_never_run_anything(self):
        fake = Fake()
        with patch.object(codex_wake.platform, "system", return_value="Linux"):
            message = self.send(fake)
        self.assertEqual(fake.calls, [])
        self.assertEqual(message["wake"]["state"], "failed")

    def test_wake_errors_never_change_the_stored_message(self):
        with patch.object(codex_wake, "run_wake", side_effect=RuntimeError("boom")):
            message = self.send(Fake())
        self.assertEqual((message["status"], message["body"]), ("unavailable", "fixture body"))
        self.assertEqual(message["wake"]["state"], "uncertain")

    def test_reused_id_does_not_wake_again(self):
        fake = Fake()
        ident = str(uuid.uuid4())
        self.send(fake, ident=ident)
        again = self.send(fake, ident=ident)
        self.assertTrue(again["reused_id"])
        self.assertEqual(len(fake.calls), 2)

    def test_sender_with_wake_on_gets_an_accurate_reply_warning(self):
        route = {"session_id": C, "status": "unavailable"}
        with patch.object(native, "receive_route", return_value=route), \
             patch.object(native, "claude_sessions", return_value=[{"id": A}]), \
             patch.object(native, "send_claude", return_value={"transport": "claude-native-inbox"}):
            message = self.bridge.send(C, A, "to claude", "test only")
            self.assertIn("wake is on for it", message["warnings"][0])
            codex_wake.turn_off(self.bridge.db, C, None)
            self.assertIn("must collect them", self.bridge.get(message["id"])["warnings"][0])


class WakeFilter(Base):
    def filter_prompt(self, prompt=PINNED, chat=IDENT, **env):
        hook = json.loads((ROOT / "hooks/codex-wake.json").read_text())["hooks"]["UserPromptSubmit"][0]["hooks"][0]
        result = run_process(["/bin/sh", "-c", hook["command"]], text=True, capture_output=True, check=True,
                             input=json.dumps({"hook_event_name": "UserPromptSubmit", "prompt": prompt,
                                               "session_id": chat}),
                             env={**os.environ, "PLUGIN_ROOT": str(ROOT), **env}, timeout=3)
        return json.loads(result.stdout) if result.stdout else None

    def test_only_stale_wakes_block_before_the_model(self):
        codex_wake.turn_on(self.bridge.db, C, C)
        self.assertIsNone(self.filter_prompt())  # No AgentPeers wake on record.
        fake = Fake()
        expired = time.time() - codex_wake.COALESCE_SECONDS - 1
        with patch.object(codex_wake.time, "time", return_value=expired):
            first = self.send(fake, "first")
        second = self.send(fake, "second")
        self.assertEqual(fake.calls, [self.queue_argv(), self.open_argv()] * 2)
        self.assertIsNone(self.filter_prompt())
        self.assertEqual(len(self.bridge.inbox(C, unread=True)), 2)
        self.assertIsNone(self.filter_prompt())  # Collection alone is not acknowledgment.
        self.bridge.ack_many([first["id"], second["id"]], C)
        self.assertEqual(self.filter_prompt()["decision"], "block")
        self.assertEqual(self.filter_prompt(prompt=codex_wake.LEGACY_WAKE_TEXT)["decision"], "block")
        self.assertIsNone(self.filter_prompt(prompt=PINNED + "\nUser follow-up"))
        self.assertIsNone(self.filter_prompt(chat=OTHER.split(":")[1]))
        self.assertIsNone(self.filter_prompt(AGENTPEERS_HOME=str(self.bridge.root / "missing")))
        self.assertFalse((self.bridge.root / "missing").exists())
        held = self.send(fake, "unread without a wake", expects="none")
        self.assertEqual(self.filter_prompt()["decision"], "block")
        self.assertIsNone(self.bridge.get(held["id"])["read_at"])
        self.send(fake, "fresh wake")
        self.assertEqual(fake.calls, [self.queue_argv(), self.open_argv()] * 3)
        self.assertIsNone(self.filter_prompt())

    def test_pending_queue_can_run_before_fresh_mail_joins_it(self):
        codex_wake.turn_on(self.bridge.db, C, C)
        desktop = Fake()
        old = self.send(desktop, "old action", expects="action")
        self.bridge.ack(old["id"], C)
        event = {"hook_event_name": "UserPromptSubmit", "prompt": PINNED, "session_id": IDENT}

        def owns_chat(*args, **kwargs):
            self.assertFalse(stale_wake(event))
            return {"rollout_held_by_app": [123]}

        with (patch.object(codex_wake, "_wake_still_queued", return_value=True),
              patch.object(codex_wake, "ownership", side_effect=owns_chat)):
            fresh = self.send(desktop, "fresh action", expects="action")
        self.assertTrue(fresh["wake"]["coalesced"])
        self.assertEqual(old["wake"]["id"], fresh["wake"]["id"])
        self.assertEqual(desktop.calls, [self.queue_argv(), self.open_argv()])

    def test_hook_does_not_block_while_sender_commits_a_queue_join(self):
        codex_wake.turn_on(self.bridge.db, C, C)
        desktop = Fake()
        old = self.send(desktop, "old action", expects="action")
        self.bridge.ack(old["id"], C)
        event = {"hook_event_name": "UserPromptSubmit", "prompt": PINNED, "session_id": IDENT}
        outstanding = codex_wake.outstanding

        def owns_chat(*args, **kwargs):
            return {"rollout_held_by_app": [123]}

        def check_during_write(db, chat, now):
            # Make the tentative message too old to count in the hook. The
            # hook must still fail open because the sender holds the write lock.
            with patch.object(codex_wake.time, "time",
                              return_value=now + codex_wake.QUEUE_SHARE_WINDOW + 1):
                self.assertFalse(stale_wake(event))
            return outstanding(db, chat, now)

        with (patch.object(codex_wake, "_wake_still_queued", return_value=True),
              patch.object(codex_wake, "ownership", side_effect=owns_chat),
              patch.object(codex_wake, "outstanding", side_effect=check_during_write)):
            fresh = self.send(desktop, "fresh action", expects="action")
        self.assertTrue(fresh["wake"]["coalesced"])
        self.assertEqual(old["wake"]["id"], fresh["wake"]["id"])

    def test_unread_mail_follows_a_name_to_its_new_chat(self):
        codex_wake.turn_on(self.bridge.db, C, C)
        cleared = self.send(Fake(), "already handled")
        self.bridge.ack(cleared["id"], C)
        quiet = self.send(Fake(), "unread FYI", to=OTHER, expects="none")
        with self.bridge.db:
            self.bridge.db.execute("UPDATE message_routes SET recipient_name=? WHERE message_id=?",
                                   ("moved-name", quiet["id"]))
        with patch("agentpeers.wake_filter.AppServer") as server:
            self.assertTrue(stale_wake({"hook_event_name": "UserPromptSubmit",
                                        "prompt": PINNED, "session_id": IDENT}))
            server.assert_not_called()
        codex_wake.turn_on(self.bridge.db, OTHER, OTHER)
        named = self.send(Fake(), "still unread", to=OTHER, expects="action")
        with self.bridge.db:
            self.bridge.db.execute("UPDATE message_routes SET recipient_name=? WHERE message_id=?",
                                   ("moved-name", named["id"]))
        event = {"hook_event_name": "UserPromptSubmit", "prompt": PINNED, "session_id": IDENT}
        with patch("agentpeers.wake_filter.AppServer") as server:
            rpc = server.return_value.__enter__.return_value
            rpc.call.return_value = {"thread": {"id": IDENT, "name": "moved-name"}}
            self.assertFalse(stale_wake(event))
            rpc.call.assert_called_once_with("thread/read", {"threadId": IDENT, "includeTurns": False})
            rpc.call.return_value = {"thread": {"id": IDENT, "name": "another-name"}}
            self.assertTrue(stale_wake(event))
            rpc.call.side_effect = native.Unavailable("test metadata outage")
            self.assertFalse(stale_wake(event))
        self.assertIsNone(self.bridge.get(named["id"])["read_at"])


class LaunchOverlap(Base):
    def test_acknowledgment_invalidates_live_queue_overlap_until_the_final_skip(self):
        for ack_at in ("visibility-scan", "delivery", "waiting", "unrelated", "after-skip"):
            expected = "initial_skipped" if ack_at in ("unrelated", "after-skip") else "queued"
            with self.subTest(ack_at=ack_at), tempfile.TemporaryDirectory() as directory, \
                 patch.dict(os.environ, {"AGENTPEERS_HOME": directory}), Bridge() as bridge, \
                 ThreadPoolExecutor(max_workers=2) as workers:
                root = Path(directory)
                older_id, newer_id = str(uuid.uuid4()), str(uuid.uuid4())
                release_queue = root / f"{older_id}.release-queue-child"
                release_open = root / f"{older_id}.release-opening"
                release_scan = root / f"{newer_id}.release-visibility-scan"
                release_delivery = root / f"{newer_id}.releasedelivery"
                effects_file = root / "queue-effects.jsonl"
                codex_wake.turn_on(bridge.db, C)
                older = workers.submit(self.fixture_send, root, older_id, C, outcome="link failure",
                                       gates="real-queue,queue-child,opening")
                try:
                    self.wait_for_fixture_gate(root, older_id, "queue-child", older)
                    inbox = self.fixture_mcp(root, C, "inbox", unread=True)
                    self.assertEqual([row["id"] for row in inbox], [older_id])
                    self.assertIsNone(bridge.get(older_id)["read_at"])

                    gates = "real-queue,visibility-scan,delivery,waiting"
                    if ack_at == "waiting" and sys.platform == "darwin":
                        self.create_fixture_rollout(root)
                        gates += ",scan-host"
                    newer = workers.submit(self.fixture_send, root, newer_id, C, gates=gates)
                    self.wait_for_fixture_gate(root, newer_id, "visibility-scan", newer)
                    saved = bridge.get(newer_id)
                    self.assertEqual(saved["recipient"], C)
                    self.assertIsNone(saved["wake"])
                    if ack_at == "visibility-scan":
                        self.assertEqual(self.fixture_mcp(root, C, "acknowledge", id=older_id)["receipt"], "read")
                    release_scan.touch()
                    self.wait_for_fixture_gate(root, newer_id, "delivery", newer)
                    scan = (root / f"{newer_id}.visibility-scan-output").read_text()
                    self.assertIn(f" queue --thread {IDENT} --message {PINNED}", scan)
                    self.assertIsNone(bridge.get(newer_id)["wake"])

                    if ack_at in ("delivery", "unrelated"):
                        ack_id = older_id
                        if ack_at == "unrelated":
                            held = self.fixture_mcp(root, A, "send_message", to=C, message="held",
                                                    scope="test only", expects="none")
                            self.assertEqual(held["wake"]["state"], "no_reply_expected")
                            ack_id = held["id"]
                        self.assertEqual(self.fixture_mcp(root, C, "acknowledge", id=ack_id)["receipt"], "read")
                        self.assertTrue((root / f"{older_id}.queue-child").exists())

                    release_queue.touch()
                    self.wait_for_fixture_gate(root, older_id, "opening", older)
                    if ack_at == "waiting":
                        release_delivery.touch()
                        self.wait_for_fixture_gate(root, newer_id, "waiting", newer)
                        self.assertEqual(bridge.get(newer_id)["wake"]["state"], "queueing")
                        self.assertFalse((root / f"{older_id}.queue-child").exists())
                        self.assertEqual(self.fixture_mcp(root, C, "acknowledge", id=older_id)["receipt"], "read")
                        self.assertEqual(bridge.get(older_id)["wake"]["state"], "queueing")
                    release_open.touch()
                    first = older.result(timeout=10)["wake"]
                    self.assertEqual(first["state"], "link_failed")
                    release_delivery.touch()
                    result = newer.result(timeout=10)
                    if ack_at in ("unrelated", "after-skip"):
                        self.assertIsNone(bridge.get(older_id)["read_at"])
                        self.assertEqual(self.fixture_mcp(root, C, "acknowledge", id=older_id)["receipt"], "read")
                finally:
                    for gate in (release_queue, release_open, release_scan, release_delivery):
                        gate.touch()

                wake = result["wake"]
                self.assertEqual(wake["state"], expected, wake)
                self.assertLess(first["detail"]["finished_at"], wake["detail"]["owner_checked_at"])
                self.assertIsNone(result["read_at"])
                effects = [[older_id, "queue"], [older_id, "open"]]
                if expected == "queued":
                    effects.extend([[newer_id, "queue"], [newer_id, "open"]])
                else:
                    self.assertEqual(wake["detail"]["reason"], codex_wake.EARLIER_CHECKED)
                retry = self.fixture_send(root, newer_id, C, gates="real-queue")
                self.assertTrue(retry["reused_id"])
                self.assertEqual(retry["wake"], wake)
                self.assertEqual([json.loads(line) for line in effects_file.read_text().splitlines()], effects)
                inbox = self.fixture_mcp(root, C, "inbox", unread=True)
                self.assertEqual([row["id"] for row in inbox], [newer_id])

    def test_acknowledgment_preserves_a_lock_observed_before_reservation(self):
        root = self.bridge.root
        older_id, newer_id = str(uuid.uuid4()), str(uuid.uuid4())
        release_claim = root / f"{older_id}.release-postclaim"
        release_delivery = root / f"{newer_id}.releasedelivery"
        codex_wake.turn_on(self.bridge.db, C)
        with ThreadPoolExecutor(max_workers=2) as workers:
            older = workers.submit(self.fixture_send, root, older_id, C, gates="real-queue,postclaim")
            try:
                self.wait_for_fixture_gate(root, older_id, "postclaim", older)
                self.assertEqual(self.fixture_mcp(root, C, "acknowledge", id=older_id)["receipt"], "read")
                newer = workers.submit(self.fixture_send, root, newer_id, C, gates="real-queue,delivery")
                self.wait_for_fixture_gate(root, newer_id, "delivery", newer)
                self.assertIsNone(self.bridge.get(newer_id)["wake"])
                self.assertFalse((root / "queue-effects.jsonl").exists())
                release_claim.touch()
                first = older.result(timeout=10)["wake"]
                release_delivery.touch()
                second = newer.result(timeout=10)["wake"]
            finally:
                release_claim.touch()
                release_delivery.touch()

        self.assertEqual(first["state"], "queued")
        self.assertLess(first["detail"]["finished_at"], second["queued_at"])
        self.assertEqual(second["state"], "initial_skipped", second)
        self.assertEqual(second["detail"]["reason"], codex_wake.EARLIER_CHECKED)
        effects = (root / "queue-effects.jsonl").read_text().splitlines()
        self.assertEqual([json.loads(line) for line in effects], [[older_id, "queue"], [older_id, "open"]])

    def test_late_assignment_gets_a_wake_after_collection_exit_or_open_transaction(self):
        cases = (("collected", "queue-child,opening", "delivery"),
                 ("reaped", "before-enqueue,queue-child,queue-return,opening", "delivery"),
                 ("uncommitted", "before-enqueue,queue-child,opening", "assignment-commit,delivery"))
        for boundary, earlier_gates, later_gates in cases:
            with self.subTest(boundary=boundary), tempfile.TemporaryDirectory() as directory, \
                 patch.dict(os.environ, {"AGENTPEERS_HOME": directory}), Bridge() as bridge, \
                 ThreadPoolExecutor(max_workers=2) as workers:
                root = Path(directory)
                older_id, newer_id = str(uuid.uuid4()), str(uuid.uuid4())
                release_queue = root / f"{older_id}.release-queue-child"
                release_return = root / f"{older_id}.release-queue-return"
                release_open = root / f"{older_id}.release-opening"
                release_commit = root / f"{newer_id}.release-assignment-commit"
                release_delivery = root / f"{newer_id}.releasedelivery"
                codex_wake.turn_on(bridge.db, C)
                older = workers.submit(self.fixture_send, root, older_id, C, outcome="link failure",
                                       gates=f"real-queue,{earlier_gates}")
                try:
                    self.wait_for_fixture_gate(root, older_id, "queue-child", older)
                    if boundary == "reaped":
                        release_queue.touch()
                        self.wait_for_fixture_gate(root, older_id, "queue-return", older)
                    inbox = self.fixture_mcp(root, C, "inbox", unread=True)
                    self.assertEqual([row["id"] for row in inbox], [older_id])
                    if boundary == "collected":
                        self.fixture_mcp(root, C, "acknowledge", id=older_id)

                    newer = workers.submit(self.fixture_send, root, newer_id, C, gates=f"real-queue,{later_gates}")
                    if boundary == "uncommitted":
                        self.wait_for_fixture_gate(root, newer_id, "assignment-commit", newer)
                        self.assertIsNone(bridge.get(newer_id)["recipient"])
                        release_queue.touch()
                        self.wait_for_fixture_gate(root, older_id, "opening", older)
                        self.assertIsNone(bridge.get(newer_id)["recipient"])
                        release_commit.touch()
                    self.wait_for_fixture_gate(root, newer_id, "delivery", newer)
                    self.assertEqual(bridge.get(newer_id)["recipient"], C)
                    release_queue.touch()
                    release_return.touch()
                    release_open.touch()
                    self.assertEqual(older.result(timeout=10)["wake"]["state"], "link_failed")
                    release_delivery.touch()
                    result = newer.result(timeout=10)
                finally:
                    for gate in (release_queue, release_return, release_open, release_commit, release_delivery):
                        gate.touch()

                self.assertEqual(result["wake"]["state"], "queued", result["wake"])
                self.assertIsNone(result["read_at"])
                effects = [json.loads(line) for line in (root / "queue-effects.jsonl").read_text().splitlines()]
                self.assertEqual(effects, [[older_id, "queue"], [older_id, "open"],
                                           [newer_id, "queue"], [newer_id, "open"]])

    def test_native_route_delays_reservation_past_earlier_queue_return(self):
        cases = (("queued", "before return", "initial_skipped"),
                 ("queued", "after return", "queued"),
                 ("queued", "both", "queued"),
                 ("queue rejection", "before return", "queued"),
                 ("unconfirmed queue", "before return", "initial_skipped"))
        for outcome, assignment, expected in cases:
            with self.subTest(outcome=outcome, assignment=assignment), \
                 tempfile.TemporaryDirectory() as directory, \
                 patch.dict(os.environ, {"AGENTPEERS_HOME": directory}), Bridge() as bridge, \
                 ThreadPoolExecutor(max_workers=2) as workers:
                root = Path(directory)
                older_id, newer_id = str(uuid.uuid4()), str(uuid.uuid4())
                release_queue = root / f"{older_id}.release-queue-child"
                release_open = root / f"{older_id}.release-opening"
                release_assignment = root / f"{newer_id}.release-preassignment"
                release_delivery = root / f"{newer_id}.releasedelivery"
                release_owner = root / f"{newer_id}.release1"
                unread_ids = {older_id, newer_id}
                codex_wake.turn_on(bridge.db, C)
                older = workers.submit(self.fixture_send, root, older_id, C, outcome=outcome,
                                       gates="real-queue,queue-child,before-enqueue,opening")
                try:
                    self.wait_for_fixture_gate(root, older_id, "queue-child", older)
                    inbox = self.fixture_mcp(root, C, "inbox", unread=True)
                    self.assertEqual([row["id"] for row in inbox], [older_id])

                    gates = "real-queue,delivery"
                    if assignment == "after return":
                        gates += ",preassignment"
                    elif assignment == "both":
                        gates += ",1"
                    newer = workers.submit(self.fixture_send, root, newer_id, C, gates=gates)
                    if assignment == "after return":
                        self.wait_for_fixture_gate(root, newer_id, "preassignment", newer)
                        self.assertIsNone(bridge.get(newer_id)["recipient"])
                        release_queue.touch()
                        self.wait_for_fixture_gate(root, older_id, "opening", older)
                        release_assignment.touch()
                    self.wait_for_fixture_gate(root, newer_id, "delivery", newer)
                    saved = bridge.get(newer_id)
                    self.assertEqual(saved["recipient"], C)
                    self.assertIsNone(saved["read_at"])
                    self.assertIsNone(saved["wake"])

                    release_queue.touch()
                    if assignment == "both":
                        self.wait_for_fixture_gate(root, older_id, "opening", older)
                        release_delivery.touch()
                        self.wait_for_fixture_owner(root, newer_id, 1, newer)
                        late_id = str(uuid.uuid4())
                        unread_ids.add(late_id)
                        shared = self.fixture_send(root, late_id, C, gates="real-queue")["wake"]
                        self.assertTrue(shared["coalesced"])
                        self.assertEqual(shared["id"], bridge.get(newer_id)["wake"]["id"])
                    release_open.touch()
                    first = older.result(timeout=10)["wake"]
                    release_delivery.touch()
                    release_owner.touch()
                    wake = newer.result(timeout=10)["wake"]
                finally:
                    for gate in (release_queue, release_open, release_assignment, release_delivery, release_owner):
                        gate.touch()

                self.assertLess(first["detail"]["queue_returned_at"], wake["queued_at"])
                self.assertEqual(wake["state"], expected, wake)
                if expected == "initial_skipped":
                    self.assertEqual(wake["detail"]["reason"], codex_wake.EARLIER_CHECKED)
                effects = [[older_id, "queue"]]
                if outcome == "queued":
                    effects.append([older_id, "open"])
                if expected == "queued":
                    effects.extend([[newer_id, "queue"], [newer_id, "open"]])
                actual = (root / "queue-effects.jsonl").read_text().splitlines()
                self.assertEqual([json.loads(line) for line in actual], effects)
                reused = self.fixture_send(root, newer_id, C, gates="real-queue")
                self.assertTrue(reused["reused_id"])
                self.assertEqual(reused["wake"], wake)
                inbox = self.fixture_mcp(root, C, "inbox", unread=True)
                self.assertEqual({row["id"] for row in inbox}, unread_ids)

    def test_inbox_after_claim_checks_when_the_earlier_queue_returned(self):
        cases = (("postclaim", "queued", "queued", "initial_skipped", False, False),
                 ("postclaim", "queue rejection", "failed", "queued", False, False),
                 ("queue-child", "queued", "queued", "initial_skipped", False, False),
                 ("queue-child", "queued", "queued", "initial_skipped", False, True),
                 ("queue-child", "queue rejection", "failed", "queued", False, False),
                 ("queue-child", "queue killed", "uncertain", "initial_skipped", False, False),
                 ("queue-child", "queued", "queued", "initial_skipped", True, False),
                 ("opening", "queued", "queued", "queued", False, False))
        for point, outcome, old_state, new_state, scan_queue, while_opening in cases:
            with self.subTest(point=point, outcome=outcome, scan_queue=scan_queue, while_opening=while_opening), \
                 tempfile.TemporaryDirectory() as directory, \
                 patch.dict(os.environ, {"AGENTPEERS_HOME": directory}), Bridge() as bridge, \
                 ThreadPoolExecutor(max_workers=2) as workers:
                root = Path(directory)
                older_id, newer_id = str(uuid.uuid4()), str(uuid.uuid4())
                effects_file = root / "queue-effects.jsonl"
                release_older = root / f"{older_id}.release-{point}"
                release_newer = root / f"{newer_id}.release1"
                release_open = root / f"{older_id}.release-opening"
                codex_wake.turn_on(bridge.db, C)
                if scan_queue:
                    self.create_fixture_rollout(root)
                old_gates = f"real-queue,{point}"
                if point == "queue-child" and not scan_queue:
                    old_gates += ",before-enqueue"
                if while_opening:
                    old_gates += ",opening"
                older = workers.submit(self.fixture_send, root, older_id, C, gates=old_gates, outcome=outcome)
                try:
                    self.wait_for_fixture_gate(root, older_id, point, older)
                    first = bridge.get(older_id)["wake"]
                    (checked_at, started), = bridge.db.execute(
                        "SELECT checked_at,started FROM wake_queue_checks JOIN wake_queue_launches USING(wake_id) "
                        "WHERE wake_id=?", (first["id"],))
                    self.assertEqual(started, 1)
                    inbox = self.fixture_mcp(root, C, "inbox", unread=True)
                    self.assertEqual([row["id"] for row in inbox], [older_id])

                    gates = "1,waiting,real-queue" + (",scan-queue" if scan_queue else "")
                    newer = workers.submit(self.fixture_send, root, newer_id, C, gates=gates)
                    self.wait_for_fixture_owner(root, newer_id, 1, newer)
                    second = bridge.get(newer_id)["wake"]
                    self.assertNotEqual(first["id"], second["id"])
                    self.assertLess(checked_at, second["queued_at"])
                    self.assertEqual(bridge.db.execute("SELECT earlier_wake_id FROM wake_queue_overlaps WHERE wake_id=?",
                                                       (second["id"],)).fetchone() is not None, point == "postclaim")
                    self.assertEqual(effects_file.exists(), point == "opening" or scan_queue)
                    if (point == "postclaim" and outcome == "queue rejection") or scan_queue:
                        release_newer.touch()
                        self.wait_for_fixture_gate(root, newer_id, "waiting", newer)
                        self.assertEqual(effects_file.exists(), scan_queue)
                    release_older.touch()
                    if while_opening:
                        self.wait_for_fixture_gate(root, older_id, "opening", older)
                        release_newer.touch()
                        self.wait_for_fixture_gate(root, newer_id, "waiting", newer)
                        self.assertEqual(bridge.get(newer_id)["wake"]["state"], "queueing")
                        release_open.touch()
                    first = older.result(timeout=10)["wake"]
                    self.assertEqual(first["state"], old_state)
                    if point == "opening":
                        self.assertLess(first["detail"]["queue_returned_at"], second["queued_at"])
                        self.assertLess(second["queued_at"], first["detail"]["finished_at"])
                    else:
                        self.assertLess(second["queued_at"], first["detail"]["queue_returned_at"])
                    release_newer.touch()
                    wake = newer.result(timeout=10)["wake"]
                finally:
                    release_older.touch()
                    release_newer.touch()
                    release_open.touch()

                self.assertEqual(wake["state"], new_state, wake)
                if not (scan_queue or while_opening or (point == "postclaim" and outcome == "queue rejection")):
                    self.assertLess(first["detail"]["finished_at"], wake["detail"]["owner_checked_at"])
                if new_state == "initial_skipped":
                    self.assertEqual(wake["detail"]["reason"], codex_wake.EARLIER_CHECKED)
                    self.assertIs(wake["detail"]["queue_attempted"], False)
                    self.assertIs(wake["detail"]["link_attempted"], False)
                self.assertIsNone(bridge.get(newer_id)["read_at"])
                retry = self.fixture_send(root, newer_id, C, gates="real-queue")
                self.assertTrue(retry["reused_id"])
                self.assertEqual(retry["wake"], wake)
                effects = [[older_id, "queue"]]
                if old_state == "queued":
                    effects.append([older_id, "open"])
                if new_state == "queued":
                    effects.extend([[newer_id, "queue"], [newer_id, "open"]])
                self.assertEqual([json.loads(line) for line in effects_file.read_text().splitlines()], effects)
                inbox = self.fixture_mcp(root, C, "inbox", unread=True)
                self.assertEqual({row["id"] for row in inbox if row["read_at"] is None}, {older_id, newer_id})


class MixedVersionWake(Base):
    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        root = Path(folder.name)
        package = "_agentpeers_0114"
        source = os.environ.get("AGENTPEERS_0114_SOURCE")
        if source:
            shutil.copytree(Path(source) / "agentpeers", root / package)
        else:
            release = "b078807ab3a92ae4935041d9fb002eba90f98f4f"
            try:
                archive = subprocess.check_output(
                    ["git", "archive", "--format=zip", release, "agentpeers"], cwd=ROOT, stderr=subprocess.PIPE)
            except (FileNotFoundError, subprocess.CalledProcessError) as exc:
                raise unittest.SkipTest("0.11.4 source unavailable; set AGENTPEERS_0114_SOURCE") from exc
            with zipfile.ZipFile(io.BytesIO(archive)) as files:
                files.extractall(root)
            (root / "agentpeers").rename(root / package)
        with patch.object(sys, "path", [str(root), *sys.path]):
            cls.legacy = importlib.import_module(package + ".core")
        if sys.modules[package].__version__ != "0.11.4":
            raise AssertionError("mixed wake fixture requires an AgentPeers 0.11.4 source tree")

    def legacy_mcp(self, actor, tool, *, render_gate=None, **arguments):
        child = """
from pathlib import Path
import sys
import time
sys.path.insert(0, sys.argv[1])
from _agentpeers_0114 import mcp, native
native.claude_sessions = native.codex_sessions = lambda: []
if sys.argv[3]:
    from _agentpeers_0114.core import Bridge
    get = Bridge.get
    reached = Path(sys.argv[3])
    release = reached.with_suffix('.release_render')

    def gated_get(self, *args, **kwargs):
        self.db.execute('PRAGMA busy_timeout=0')
        reached.touch()
        deadline = time.monotonic() + 5
        while not release.exists():
            if time.monotonic() >= deadline:
                raise AssertionError('fixture did not release inbox rendering')
            time.sleep(0.005)
        return get(self, *args, **kwargs)

    Bridge.get = gated_get
mcp.serve(actor=sys.argv[2])
"""
        requests = [{"jsonrpc": "2.0", "id": 1, "method": "initialize"},
                    {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                     "params": {"name": tool, "arguments": arguments}}]
        source = Path(self.legacy.__file__).resolve().parents[1]
        proc = run_process([sys.executable, "-I", "-B", "-c", child, str(source), actor, str(render_gate or "")],
                           input="".join(json.dumps(request) + "\n" for request in requests),
                           env={"AGENTPEERS_HOME": str(self.bridge.root)}, cwd=self.bridge.root,
                           check=True, text=True, capture_output=True, timeout=10)
        initialized, response = map(json.loads, proc.stdout.splitlines())
        self.assertEqual(initialized["result"]["serverInfo"]["version"], "0.11.4")
        result = response["result"]
        if render_gate:
            return result
        self.assertFalse(result.get("isError"), result)
        return json.loads(result["content"][0]["text"])

    def test_overlapping_exact_and_named_wakes_queue_once(self):
        alternate = "codex:" + uuid.UUID(IDENT).hex.upper()
        cases = (("handoff before queue", codex_wake.COLLECTED), ("handoff after queue", codex_wake.COLLECTED),
                 ("exact first", codex_wake.EARLIER_CHECKED), ("named first", codex_wake.SUPERSEDED))
        for scenario, reason in cases:
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as directory, \
                 patch.dict(os.environ, {"AGENTPEERS_HOME": directory}), Bridge() as bridge, \
                 patch.object(self, "bridge", bridge), ThreadPoolExecutor(max_workers=2) as workers:
                root = Path(directory)
                exact_id, named_id = str(uuid.uuid4()), str(uuid.uuid4())
                named_first = scenario == "named first"
                winner, other = (named_id, exact_id) if named_first else (exact_id, named_id)
                release_winner = root / f"{winner}.release1"
                release_other = root / f"{other}.release1"
                release_finalizing = root / f"{winner}.release-finalizing1"
                codex_wake.turn_on(bridge.db, C)
                exact = workers.submit(self.fixture_send, root, exact_id, alternate,
                                       gates="1,waiting" if named_first else "1,finalizing1")
                try:
                    self.wait_for_fixture_owner(root, exact_id, 1, exact)
                    self.assertEqual(self.legacy_mcp(C, "inbox", unread=True), [])
                    named = workers.submit(self.fixture_send, root, named_id, NAME, named=NAME,
                                           gates="1,finalizing1" if named_first else "1,waiting")
                    self.wait_for_fixture_owner(root, named_id, 1, named)
                    exact_wake, named_wake = (bridge.get(ident)["wake"] for ident in (exact_id, named_id))
                    self.assertEqual((exact_wake["state"], named_wake["state"]), ("queueing", "queueing"))
                    self.assertNotEqual(exact_wake["id"], named_wake["id"])

                    def check_name_inbox():
                        rows = self.fixture_mcp(root, OTHER, "inbox", chat=OTHER, named=NAME, unread=True)
                        self.assertEqual([row["id"] for row in rows], [named_id])
                        self.assertIsNone(rows[0]["read_at"])

                    if scenario == "handoff before queue":
                        check_name_inbox()
                    release_winner.touch()
                    winner_job, other_job = (named, exact) if named_first else (exact, named)
                    self.wait_for_fixture_gate(root, winner, "finalizing1", winner_job)
                    self.assertEqual(bridge.get(winner)["wake"]["state"], "queueing")
                    if scenario == "handoff after queue":
                        check_name_inbox()
                    release_other.touch()
                    if reason != codex_wake.COLLECTED:
                        self.wait_for_fixture_gate(root, other, "waiting", other_job)
                        release_finalizing.touch()
                    skipped = other_job.result(timeout=10)
                finally:
                    release_winner.touch()
                    release_other.touch()
                    release_finalizing.touch()

                queued = winner_job.result(timeout=10)
                self.assertEqual(queued["wake"]["state"], "queued", queued["wake"])
                self.assertNotIn(INBOX_SELECTION, queued["delivery_note"])
                self.assertEqual(skipped["wake"]["state"], "initial_skipped")
                self.assertEqual(skipped["wake"]["detail"]["reason"], reason)
                self.assertIs(skipped["wake"]["detail"]["queue_attempted"], False)
                self.assertEqual(INBOX_SELECTION in skipped["destination_note"], reason == codex_wake.COLLECTED)
                exact_sent, named_sent = (skipped, queued) if named_first else (queued, skipped)
                for sent, reserved in ((exact_sent, exact_wake), (named_sent, named_wake)):
                    self.assertEqual(sent["wake"]["id"], reserved["id"])
                    self.assertEqual(sent["wake"], bridge.get(sent["id"])["wake"])
                    self.assertIsNone(sent["read_at"])
                retry = self.fixture_send(root, exact_id, alternate)
                self.assertTrue(retry["reused_id"])
                self.assertEqual(retry["wake"], exact_sent["wake"])
                legacy = self.fixture_send(root, exact_id, alternate, legacy=True)
                self.assertTrue(legacy["reused_id"])
                self.assertEqual(legacy["wake"]["state"], "failed" if named_first else "queued")
                self.assertEqual(legacy["wake"]["id"], exact_wake["id"])
                rows = self.fixture_mcp(root, C, "inbox", unread=True)
                self.assertEqual({row["id"] for row in rows if row["read_at"] is None}, {exact_id, named_id})
                effects = (root / "queue-effects.jsonl").read_text().splitlines()
                self.assertEqual([json.loads(line) for line in effects], [[winner, "queue"], [winner, "open"]])

    def test_inbox_between_eligibility_and_launch_uses_one_wake(self):
        alternate = "codex:" + uuid.UUID(IDENT).hex.upper()
        cases = ((False, False, "queued"), (False, True, "queued"), (True, False, "queued"),
                 (False, False, "queue rejection"), (True, False, "missing binary"))
        for legacy_sender, current_reader, outcome in cases:
            with self.subTest(legacy_sender=legacy_sender, current_reader=current_reader, outcome=outcome), \
                 tempfile.TemporaryDirectory() as directory, \
                 patch.dict(os.environ, {"AGENTPEERS_HOME": directory}), Bridge() as bridge, \
                 ThreadPoolExecutor(max_workers=2) as workers:
                root = Path(directory)
                older_id, newer_id = str(uuid.uuid4()), str(uuid.uuid4())
                release_older = root / f"{older_id}.release-prelaunch"
                release_newer = root / f"{newer_id}.release-prelaunch"
                effects_file = root / "queue-effects.jsonl"
                codex_wake.turn_on(bridge.db, C)
                older = workers.submit(self.fixture_send, root, older_id, alternate,
                                       gates="prelaunch,real-queue,waiting")
                try:
                    self.wait_for_fixture_gate(root, older_id, "prelaunch", older)
                    inbox = self.fixture_mcp(root, C, "inbox", legacy=not current_reader, unread=True)
                    self.assertEqual([row["id"] for row in inbox], [older_id] if current_reader else [])
                    newer = workers.submit(self.fixture_send, root, newer_id, C, legacy=legacy_sender,
                                           gates="prelaunch,real-queue", outcome=outcome)
                    self.wait_for_fixture_gate(root, newer_id, "prelaunch", newer)
                    self.assertNotEqual(bridge.get(older_id)["wake"]["id"], bridge.get(newer_id)["wake"]["id"])
                    self.assertFalse(effects_file.exists())

                    release_older.touch()
                    if current_reader:
                        older.result(timeout=10)
                    else:
                        self.wait_for_fixture_gate(root, older_id, "waiting", older)
                    self.assertFalse(effects_file.exists())
                finally:
                    release_older.touch()
                    release_newer.touch()

                old_wake = older.result(timeout=10)["wake"]
                new_wake = newer.result(timeout=10)["wake"]
                if outcome == "queued":
                    self.assertEqual(old_wake["state"], "initial_skipped")
                    self.assertEqual(old_wake["detail"]["reason"],
                                     codex_wake.COLLECTED if current_reader else codex_wake.SUPERSEDED)
                    self.assertIs(old_wake["detail"]["queue_attempted"], False)
                    self.assertEqual(new_wake["state"], "queued")
                    expected = [[newer_id, "queue"], [newer_id, "open"]]
                else:
                    self.assertEqual(new_wake["state"], "failed")
                    self.assertEqual(old_wake["state"], "queued")
                    expected = ([[newer_id, "queue"]] if outcome == "queue rejection" else [])
                    expected.extend([[older_id, "queue"], [older_id, "open"]])
                self.assertEqual([json.loads(line) for line in effects_file.read_text().splitlines()], expected)
                for ident in (older_id, newer_id):
                    self.assertIsNone(bridge.get(ident)["read_at"])

    def test_launcher_claim_orders_with_acknowledgment(self):
        cases = (("preclaim", "only", False), ("preclaim", "only", True),
                 ("preclaim", "shared", False), ("preclaim", "unrelated", False),
                 ("postclaim", "only", False))
        for gate, mail, legacy in cases:
            with self.subTest(gate=gate, mail=mail, legacy=legacy), tempfile.TemporaryDirectory() as directory, \
                 patch.dict(os.environ, {"AGENTPEERS_HOME": directory}), Bridge() as bridge, \
                 ThreadPoolExecutor(max_workers=1) as worker:
                root = Path(directory)
                message_id = str(uuid.uuid4())
                release = root / f"{message_id}.release-{gate}"
                effects_file = root / "queue-effects.jsonl"
                codex_wake.turn_on(bridge.db, C)
                pending = worker.submit(self.fixture_send, root, message_id, C, gates=f"real-queue,{gate}")
                ack_id = message_id
                other = None
                try:
                    self.wait_for_fixture_gate(root, message_id, gate, pending)
                    reservation = bridge.get(message_id)["wake"]
                    self.assertEqual(reservation["state"], "queueing")
                    checked_at, started = bridge.db.execute(
                        "SELECT checked_at,started FROM wake_queue_checks JOIN wake_queue_launches USING(wake_id) "
                        "WHERE wake_id=?", (reservation["id"],)).fetchone()
                    self.assertIsNotNone(checked_at)
                    self.assertEqual(started, int(gate == "postclaim"))
                    if mail == "shared":
                        other = self.fixture_send(root, str(uuid.uuid4()), C, gates="real-queue")
                        self.assertEqual(other["wake"]["id"], reservation["id"])
                        self.assertTrue(other["wake"]["coalesced"])
                    if mail == "unrelated":
                        held = self.fixture_mcp(root, A, "send_message", to=C, message="held",
                                                scope="test only", expects="none")
                        self.assertEqual(held["wake"]["state"], "no_reply_expected")
                        ack_id = held["id"]
                    status = self.fixture_mcp(root, C, "message_status", id=ack_id, legacy=legacy)
                    self.assertEqual(status["id"], ack_id)
                    self.assertIsNone(status["read_at"])
                    ack = self.fixture_mcp(root, C, "acknowledge", id=ack_id, legacy=legacy)
                    self.assertEqual(ack["receipt"], "read")
                    self.assertEqual(bridge.get(ack_id)["read_at"], ack["read_at"])
                    self.assertIsNone(bridge.db.execute("SELECT 1 FROM codex_inbox_reads").fetchone())
                    self.assertFalse(effects_file.exists())
                finally:
                    release.touch()
                sent = pending.result(timeout=10)

                wake = sent["wake"]
                self.assertEqual(wake["id"], reservation["id"])
                if gate == "preclaim" and mail == "only":
                    self.assertEqual(wake["state"], "initial_skipped", wake)
                    self.assertEqual(wake["detail"]["reason"], "no unread messages remained for this wake")
                    self.assertFalse(wake["detail"]["queue_attempted"])
                    self.assertFalse(wake["detail"]["link_attempted"])
                    self.assertFalse(effects_file.exists())
                else:
                    self.assertEqual(wake["state"], "queued", wake)
                    self.assertEqual([json.loads(line) for line in effects_file.read_text().splitlines()],
                                     [[message_id, "queue"], [message_id, "open"]])
                self.assertEqual(sent["read_at"], ack["read_at"] if ack_id == message_id else None)
                if other is not None:
                    remaining = bridge.get(other["id"])
                    self.assertEqual(remaining["wake"]["state"], "queued")
                    self.assertIsNone(remaining["read_at"])
                recheck = bridge.db.execute("SELECT checked_at FROM wake_queue_checks WHERE wake_id=?",
                                            (wake["id"],)).fetchone()[0]
                if mail == "unrelated" or gate == "postclaim":
                    self.assertEqual(recheck, checked_at)
                retry = self.fixture_send(root, message_id, C, gates="real-queue")
                self.assertTrue(retry["reused_id"])
                self.assertEqual(retry["wake"], wake)

    @unittest.skipUnless(sys.platform == "darwin", "uses macOS process inspection")
    def test_launcher_refresh_rechecks_a_new_terminal_owner(self):
        alternate = "codex:" + uuid.UUID(IDENT).hex.upper()
        for owner_exits in (False, True):
            with self.subTest(owner_exits=owner_exits), tempfile.TemporaryDirectory() as directory, \
                 patch.dict(os.environ, {"AGENTPEERS_HOME": directory}), Bridge() as bridge, \
                 ThreadPoolExecutor(max_workers=1) as worker:
                root = Path(directory)
                older_id, newer_id = str(uuid.uuid4()), str(uuid.uuid4())
                release = root / f"{older_id}.release-prelaunch"
                self.create_fixture_rollout(root)
                codex_wake.turn_on(bridge.db, C)
                older = worker.submit(self.fixture_send, root, older_id, alternate,
                                      gates="prelaunch,real-queue,scan-host")
                try:
                    self.wait_for_fixture_gate(root, older_id, "prelaunch", older)
                    # The legacy read closes sharing without selecting the alternate spelling.
                    self.assertEqual(self.fixture_mcp(root, C, "inbox", legacy=True, unread=True), [])
                    with subprocess.Popen([sys.executable, "-I", "-B", "-c", "import sys; sys.stdin.read()", IDENT],
                                          stdin=subprocess.PIPE) as owner:
                        newer = self.fixture_send(root, newer_id, C, gates="real-queue,scan-host")["wake"]
                        self.assertNotEqual(newer["id"], bridge.get(older_id)["wake"]["id"])
                        self.assertEqual(newer["state"], "refused_owner", newer)
                        self.assertIn(f"process {owner.pid} ", newer["detail"]["reason"])
                        if owner_exits:
                            owner.stdin.close()
                            owner.wait(timeout=5)
                        release.touch()
                        lead = older.result(timeout=10)["wake"]
                        if not owner_exits:
                            self.assertIsNone(owner.poll())
                            self.assertEqual(lead["state"], "refused_owner", lead)
                            self.assertIn(f"process {owner.pid} ", lead["detail"]["reason"])
                finally:
                    release.touch()

                effects = root / "queue-effects.jsonl"
                if owner_exits:
                    self.assertEqual(lead["state"], "queued", lead)
                    self.assertEqual([json.loads(line) for line in effects.read_text().splitlines()],
                                     [[older_id, "queue"], [older_id, "open"]])
                else:
                    self.assertFalse(lead["detail"]["queue_attempted"])
                    self.assertFalse(lead["detail"]["link_attempted"])
                    self.assertFalse(effects.exists())
                self.assertEqual(self.fixture_mcp(root, OTHER, "inbox", unread=True), [])
                inbox = self.fixture_mcp(root, C, "inbox", unread=True)
                self.assertEqual({row["id"] for row in inbox}, {older_id, newer_id})
                self.assertTrue(all(row["read_at"] is None and row["authority"] == AUTHORITY for row in inbox))

    def test_untracked_legacy_competitor_has_a_short_wait_and_no_replacement(self):
        alternate = "codex:" + uuid.UUID(IDENT).hex.upper()
        cases = (("kill at ownership", "owner1", "queueing"), ("kill after launch", "opening", "queueing"),
                 ("queued", "owner1", "queued"), ("refusal", "owner1", "refused_uncertain"))
        for outcome, gate, legacy_state in cases:
            with self.subTest(outcome=outcome), tempfile.TemporaryDirectory() as directory, \
                 patch.dict(os.environ, {"AGENTPEERS_HOME": directory}), Bridge() as bridge, \
                 ThreadPoolExecutor(max_workers=2) as workers:
                root = Path(directory)
                current_id, legacy_id, later_id = (str(uuid.uuid4()) for _ in range(3))
                release_current = root / f"{current_id}.release1"
                release_legacy = root / f"{legacy_id}.{'release1' if gate == 'owner1' else 'release-opening'}"
                effects = root / "queue-effects.jsonl"
                codex_wake.turn_on(bridge.db, C)
                current = workers.submit(self.fixture_send, root, current_id, alternate,
                                         gates="1,waiting,real-queue")
                try:
                    self.wait_for_fixture_owner(root, current_id, 1, current)
                    self.assertEqual(self.fixture_mcp(root, C, "inbox", legacy=True, unread=True), [])
                    legacy = workers.submit(self.fixture_send, root, legacy_id, C, legacy=True,
                                            outcome=outcome, gates="real-queue," + ("1" if gate == "owner1" else gate))
                    self.wait_for_fixture_gate(root, legacy_id, gate, legacy)
                    legacy_wake = bridge.get(legacy_id)["wake"]
                    self.assertEqual(legacy_wake["state"], "queueing")
                    self.assertNotEqual(legacy_wake["id"], bridge.get(current_id)["wake"]["id"])
                    if outcome.startswith("kill "):
                        release_legacy.touch()
                        with self.assertRaises(subprocess.CalledProcessError) as exited:
                            legacy.result(timeout=5)
                        self.assertEqual(exited.exception.returncode, -signal.SIGKILL)

                    release_current.touch()
                    self.wait_for_fixture_gate(root, current_id, "waiting", current)
                    saved = current.result(timeout=5)
                    self.assertEqual(saved["wake"]["state"], "initial_skipped")
                    self.assertIs(saved["wake"]["detail"]["queue_attempted"], False)
                    self.assertIs(saved["wake"]["detail"]["link_attempted"], False)
                    self.assertEqual(saved["receipt"], "saved unread; no separate wake queued because "
                                     "another wake without launch tracking may already have queued a signal")
                    self.assertEqual(bridge.get(legacy_id)["wake"], legacy_wake)
                    expected = [[legacy_id, "queue"]] if gate == "opening" else []
                    self.assertEqual([json.loads(line) for line in effects.read_text().splitlines()]
                                     if effects.exists() else [], expected)
                finally:
                    release_current.touch()
                    release_legacy.touch()

                if not outcome.startswith("kill "):
                    self.assertEqual(legacy.result(timeout=5)["wake"]["state"], legacy_state)
                if outcome == "queued":
                    expected = [[legacy_id, "queue"], [legacy_id, "open"]]
                retry = self.fixture_send(root, current_id, alternate, gates="real-queue")
                self.assertTrue(retry["reused_id"])
                self.assertEqual(retry["wake"], saved["wake"])
                later = self.fixture_send(root, later_id, C, gates="real-queue")
                if outcome == "refusal":
                    self.assertEqual(later["wake"]["state"], "queued")
                    self.assertFalse(later["wake"]["coalesced"])
                    expected = [[later_id, "queue"], [later_id, "open"]]
                else:
                    self.assertTrue(later["wake"]["coalesced"])
                    self.assertEqual((later["wake"]["id"], later["wake"]["state"]), (legacy_wake["id"], legacy_state))
                self.assertEqual([json.loads(line) for line in effects.read_text().splitlines()]
                                 if effects.exists() else [], expected)
                inbox = self.fixture_mcp(root, C, "inbox", unread=True)
                self.assertEqual({row["id"] for row in inbox if row["read_at"] is None},
                                 {current_id, legacy_id, later_id})

    def test_later_send_recovers_a_dead_sender_only_with_prelaunch_evidence(self):
        alternate = "codex:" + uuid.UUID(IDENT).hex.upper()
        cases = (("kill at ownership", "owner1", False, True),
                 ("kill before launch", "prelaunch", False, True),
                 ("kill after launch", "opening", False, False),
                 ("kill at ownership", "owner1", True, False))
        for outcome, gate, legacy, recover in cases:
            with self.subTest(outcome=outcome, legacy=legacy), tempfile.TemporaryDirectory() as directory, \
                 patch.dict(os.environ, {"AGENTPEERS_HOME": directory}), Bridge() as bridge, \
                 ThreadPoolExecutor(max_workers=1) as worker:
                root = Path(directory)
                older_id, newer_id = str(uuid.uuid4()), str(uuid.uuid4())
                address = C if legacy else alternate
                codex_wake.turn_on(bridge.db, C)
                ownership = gate == "owner1"
                older = worker.submit(self.fixture_send, root, older_id, address, legacy=legacy,
                                      outcome=outcome, gates="real-queue," + ("1" if ownership else gate))
                release = "release1" if ownership else f"release-{gate}"
                try:
                    self.wait_for_fixture_gate(root, older_id, gate, older)
                    reserved = bridge.get(older_id)["wake"]
                    self.assertEqual(reserved["state"], "queueing")
                    if ownership and not legacy:
                        # A reservation alone does not authorize the launcher to run the CLI.
                        premature = run_process(
                            [sys.executable, "-I", "-B", str(ROOT / "agentpeers" / "_wake_queue.py"),
                             str(root / "messages.sqlite3"), reserved["id"]],
                            input=json.dumps([str(root / f"{older_id}.codex"), "queue"]),
                            text=True, capture_output=True, timeout=5)
                        self.assertEqual(premature.returncode, 1, premature.stderr)
                finally:
                    (root / f"{older_id}.{release}").touch()
                with self.assertRaises(subprocess.CalledProcessError) as exited:
                    older.result(timeout=10)
                self.assertEqual(exited.exception.returncode, -signal.SIGKILL)

                newer = self.fixture_send(root, newer_id, address, gates="real-queue")
                earlier = bridge.get(older_id)
                old_wake, new_wake = earlier["wake"], newer["wake"]
                self.assertEqual(old_wake["id"], reserved["id"])
                if recover:
                    self.assertEqual(old_wake["state"], "failed")
                    self.assertIs(old_wake["detail"]["queue_attempted"], False)
                    self.assertIs(old_wake["detail"]["link_attempted"], False)
                    self.assertEqual(new_wake["state"], "queued")
                    self.assertNotEqual(new_wake["id"], old_wake["id"])
                    self.assertFalse(new_wake["coalesced"])
                    expected = [[newer_id, "queue"], [newer_id, "open"]]
                else:
                    self.assertEqual(old_wake["state"], "queueing")
                    self.assertEqual((new_wake["id"], new_wake["state"], new_wake["coalesced"]),
                                     (old_wake["id"], "queueing", True))
                    expected = [] if legacy else [[older_id, "queue"]]
                path = root / "queue-effects.jsonl"
                effects = [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
                self.assertEqual(effects, expected)
                for sent in (earlier, newer):
                    retry = self.fixture_send(root, sent["id"], address)
                    self.assertTrue(retry["reused_id"])
                    self.assertEqual(retry["wake"], sent["wake"])
                inbox = self.fixture_mcp(root, C, "inbox", unread=True)
                self.assertEqual({row["id"] for row in inbox if row["read_at"] is None}, {older_id, newer_id})

    def test_overlapping_current_wakes_wait_for_the_launch_outcome(self):
        alternate = "codex:" + uuid.UUID(IDENT).hex.upper()
        cases = (("missing binary", True, "failed"), ("missing binary", False, "failed"),
                 ("queue rejection", True, "failed"), ("queue killed", True, "uncertain"),
                 ("queue error with confirmation", True, "uncertain"),
                 ("kill before launch", True, "failed"), ("unconfirmed queue", True, "uncertain"),
                 ("kill after launch", True, "queueing"))
        for outcome, overlap, older_state in cases:
            with self.subTest(outcome=outcome, overlap=overlap), tempfile.TemporaryDirectory() as directory, \
                 patch.dict(os.environ, {"AGENTPEERS_HOME": directory}), Bridge() as bridge, \
                 patch.object(self, "bridge", bridge), ThreadPoolExecutor(max_workers=2) as workers:
                root = Path(directory)
                older_id, newer_id = str(uuid.uuid4()), str(uuid.uuid4())
                first, terminal = ("opening", "opening") if outcome == "kill after launch" else ("prelaunch", "prelaunch")
                if outcome == "unconfirmed queue":
                    terminal = "finalizing1"
                codex_wake.turn_on(bridge.db, C)
                older = workers.submit(self.fixture_send, root, older_id, alternate, outcome=outcome,
                                       gates=f"1,real-queue,{first},{terminal}")
                effects_path = root / "queue-effects.jsonl"
                try:
                    self.wait_for_fixture_owner(root, older_id, 1, older)
                    self.assertEqual(self.legacy_mcp(C, "inbox", unread=True), [])
                    newer = workers.submit(self.fixture_send, root, newer_id, NAME, named=NAME,
                                           gates="1,waiting,real-queue")
                    self.wait_for_fixture_owner(root, newer_id, 1, newer)
                    old_wake, new_wake = (bridge.get(ident)["wake"] for ident in (older_id, newer_id))
                    self.assertNotEqual(old_wake["id"], new_wake["id"])
                    (root / f"{older_id}.release1").touch()
                    self.wait_for_fixture_gate(root, older_id, first, older)
                    (checked_at, started), = bridge.db.execute(
                        "SELECT checked_at,started FROM wake_queue_checks JOIN wake_queue_launches USING(wake_id) "
                        "WHERE wake_id=?", (old_wake["id"],))
                    self.assertGreaterEqual(checked_at, new_wake["queued_at"])
                    self.assertEqual(started, outcome == "kill after launch")
                    if terminal != first:
                        (root / f"{older_id}.release-{first}").touch()
                        self.wait_for_fixture_gate(root, older_id, terminal, older)

                    if overlap:
                        (root / f"{newer_id}.release1").touch()
                        self.wait_for_fixture_gate(root, newer_id, "waiting", newer)
                        self.assertEqual(bridge.get(newer_id)["wake"]["state"], "queueing")
                        self.assertFalse(newer.done())
                    (root / f"{older_id}.release-{terminal}").touch()
                    if outcome.startswith("kill "):
                        with self.assertRaises(subprocess.CalledProcessError) as exited:
                            older.result(timeout=10)
                        self.assertEqual(exited.exception.returncode, -signal.SIGKILL)
                    else:
                        self.assertEqual(older.result(timeout=10)["wake"]["state"], older_state)
                    (root / f"{newer_id}.release1").touch()
                    newer_receipt = newer.result(timeout=10)
                finally:
                    for ident, release in ((older_id, "release1"), (newer_id, "release1"),
                                           (older_id, f"release-{first}"), (older_id, f"release-{terminal}")):
                        (root / f"{ident}.{release}").touch()

                old_receipt = bridge.get(older_id)
                self.assertEqual(old_receipt["wake"]["state"], older_state)
                if older_state == "failed":
                    self.assertIs(old_receipt["wake"]["detail"]["queue_attempted"], outcome == "queue rejection")
                    self.assertEqual(newer_receipt["wake"]["state"], "queued")
                    expected = [[newer_id, "queue"], [newer_id, "open"]]
                    if outcome == "queue rejection":
                        expected.insert(0, [older_id, "queue"])
                    if outcome == "kill before launch":
                        # A launcher starting late from the cancelled decision cannot exec the CLI.
                        command = [str(root / f"{older_id}.codex"), "queue"]
                        late = run_process([sys.executable, "-I", "-B", str(ROOT / "agentpeers" / "_wake_queue.py"),
                                            str(root / "messages.sqlite3"), old_wake["id"]],
                                           input=json.dumps(command), text=True, capture_output=True, timeout=5)
                        self.assertNotEqual(late.returncode, 0)
                else:
                    self.assertEqual(newer_receipt["wake"]["state"], "initial_skipped")
                    reason = codex_wake.QUEUE_UNRESOLVED if older_state == "queueing" else codex_wake.EARLIER_CHECKED
                    self.assertEqual(newer_receipt["wake"]["detail"]["reason"], reason)
                    expected = [[older_id, "queue"]]
                for ident, address, receipt in ((older_id, alternate, old_receipt), (newer_id, NAME, newer_receipt)):
                    retry = self.fixture_send(root, ident, address, named=NAME)
                    self.assertTrue(retry["reused_id"])
                    self.assertEqual(retry["wake"], receipt["wake"])
                inbox = self.fixture_mcp(root, C, "inbox", unread=True)
                self.assertEqual({row["id"] for row in inbox if row["read_at"] is None}, {older_id, newer_id})
                self.assertEqual([json.loads(line) for line in effects_path.read_text().splitlines()], expected)

    def test_ownership_scan_rechecks_after_an_overlapping_queue_process(self):
        alternate = "codex:" + uuid.UUID(IDENT).hex.upper()
        cases = ((False, "queue rejection", False, False, "queued"),
                 (False, "queued", False, False, "initial_skipped"),
                 (False, "queue rejection", True, False, "queued"),
                 (False, "queue rejection", False, True, "refused_owner"),
                 (True, "queue rejection", False, False, "queued"),
                 (True, "queue rejection", True, False, "queued"),
                 (True, "queue rejection", False, True, "refused_owner"),
                 (True, "queued", False, False, "initial_skipped"),
                 (True, "queue killed", False, False, "initial_skipped"),
                 (True, "queue error with confirmation", False, False, "initial_skipped"),
                 (True, "queue error with truncated confirmation", False, False, "initial_skipped"))
        for legacy, outcome, settles_during_scan, terminal_owner, expected in cases:
            with self.subTest(legacy=legacy, outcome=outcome, settles_during_scan=settles_during_scan,
                              terminal_owner=terminal_owner), \
                 tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"AGENTPEERS_HOME": directory}), \
                 Bridge() as bridge, patch.object(self, "bridge", bridge), ThreadPoolExecutor(max_workers=2) as workers:
                root = Path(directory)
                older_id, newer_id = str(uuid.uuid4()), str(uuid.uuid4())
                self.create_fixture_rollout(root)
                codex_wake.turn_on(bridge.db, C)
                older = workers.submit(self.fixture_send, root, older_id, C if legacy else alternate,
                                       legacy=legacy, outcome=outcome,
                                       gates="1,real-queue,queue-child")
                new_gates = "1,waiting,real-queue,scan-queue"
                if settles_during_scan:
                    new_gates += ",owner-snapshot"
                if terminal_owner:
                    new_gates += ",terminal-owner"
                release_queue = root / f"{older_id}.release-queue-child"
                release_snapshot = root / f"{newer_id}.release-owner-snapshot"
                try:
                    self.wait_for_fixture_owner(root, older_id, 1, older)
                    inbox = self.fixture_mcp(root, C, "inbox", legacy=True, unread=True)
                    self.assertEqual([row["id"] for row in inbox], [older_id] if legacy else [])
                    newer = workers.submit(self.fixture_send, root, newer_id, NAME, named=NAME, gates=new_gates)
                    self.wait_for_fixture_owner(root, newer_id, 1, newer)
                    old_wake, new_wake = (bridge.get(ident)["wake"] for ident in (older_id, newer_id))
                    self.assertNotEqual(old_wake["id"], new_wake["id"])

                    (root / f"{older_id}.release1").touch()
                    self.wait_for_fixture_gate(root, older_id, "queue-child", older)
                    (root / f"{newer_id}.release1").touch()
                    if settles_during_scan:
                        self.wait_for_fixture_gate(root, newer_id, "owner-snapshot", newer)
                    else:
                        self.wait_for_fixture_gate(root, newer_id, "waiting", newer)
                        self.assertEqual(bridge.get(newer_id)["wake"]["state"], "queueing")
                    release_queue.touch()
                    first = older.result(timeout=10)["wake"]
                    release_snapshot.touch()
                    second = newer.result(timeout=10)["wake"]
                finally:
                    for release in (release_queue, release_snapshot, root / f"{older_id}.release1",
                                    root / f"{newer_id}.release1"):
                        release.touch()

                self.assertEqual(first["state"], "queued" if outcome == "queued" else "failed", first)
                self.assertEqual(second["state"], expected, second)
                if terminal_owner:
                    self.assertIn("process 900000", second["detail"]["reason"])
                elif expected == "initial_skipped":
                    self.assertEqual(second["detail"]["reason"], codex_wake.EARLIER_CHECKED)
                effects = [[older_id, "queue"]]
                if outcome == "queued":
                    effects.append([older_id, "open"])
                if expected == "queued":
                    effects.extend([[newer_id, "queue"], [newer_id, "open"]])
                self.assertEqual([json.loads(line) for line in (root / "queue-effects.jsonl").read_text().splitlines()],
                                 effects)
                inbox = self.fixture_mcp(root, C, "inbox", unread=True)
                self.assertEqual({row["id"] for row in inbox if row["read_at"] is None}, {older_id, newer_id})

    def test_legacy_queue_overlap_preserves_exact_followup_after_name_retires(self):
        for outcome in ("queued", "queue rejection"):
            with self.subTest(outcome=outcome), tempfile.TemporaryDirectory() as directory, \
                 patch.dict(os.environ, {"AGENTPEERS_HOME": directory}), Bridge() as bridge, \
                 patch.object(self, "bridge", bridge), ThreadPoolExecutor(max_workers=2) as workers:
                root = Path(directory)
                legacy_id, named_id, exact_id = (str(uuid.uuid4()) for _ in range(3))
                self.create_fixture_rollout(root)
                codex_wake.turn_on(bridge.db, C)
                legacy = workers.submit(self.fixture_send, root, legacy_id, C, legacy=True, outcome=outcome,
                                        gates="real-queue,queue-child")
                release_legacy = root / f"{legacy_id}.release-queue-child"
                release_named = root / f"{named_id}.release1"
                try:
                    self.wait_for_fixture_gate(root, legacy_id, "queue-child", legacy)
                    inbox = self.fixture_mcp(root, C, "inbox", legacy=True, unread=True)
                    self.assertEqual([row["id"] for row in inbox], [legacy_id])
                    named = workers.submit(self.fixture_send, root, named_id, NAME, named=NAME,
                                           gates="1,real-queue,scan-queue,waiting")
                    self.wait_for_fixture_owner(root, named_id, 1, named)
                    exact = self.fixture_send(root, exact_id, C)["wake"]
                    self.assertTrue(exact["coalesced"])
                    self.assertEqual(exact["id"], bridge.get(named_id)["wake"]["id"])
                    release_named.touch()
                    self.wait_for_fixture_gate(root, named_id, "waiting", named)
                    self.set_retirement_registry([{"retired": NAME, "replacement": None}])
                    release_legacy.touch()
                    self.assertEqual(legacy.result(timeout=5)["wake"]["state"],
                                     "queued" if outcome == "queued" else "failed")
                    named_wake = named.result(timeout=5)["wake"]
                finally:
                    release_legacy.touch()
                    release_named.touch()

                self.assertEqual(named_wake["state"], "refused_retired")
                self.assertFalse(named_wake["detail"]["queue_attempted"])
                followup = bridge.get(exact_id)["wake"]
                self.assertNotEqual(followup["id"], named_wake["id"])
                effects = [[legacy_id, "queue"]]
                if outcome == "queued":
                    self.assertEqual(followup["state"], "skipped")
                    self.assertEqual(followup["detail"]["reason"], codex_wake.EARLIER_CHECKED)
                    effects.append([legacy_id, "open"])
                else:
                    self.assertEqual(followup["state"], "queued")
                    effects.extend([[named_id, "queue"], [named_id, "open"]])
                self.assertEqual([json.loads(line) for line in (root / "queue-effects.jsonl").read_text().splitlines()],
                                 effects)
                self.assertIsNone(bridge.get(exact_id)["read_at"])

    def test_legacy_queue_overlap_respects_short_wait_before_receipt_is_recorded(self):
        for process_exits in (False, True):
            with self.subTest(process_exits=process_exits), tempfile.TemporaryDirectory() as directory, \
                 patch.dict(os.environ, {"AGENTPEERS_HOME": directory}), Bridge() as bridge, \
                 ThreadPoolExecutor(max_workers=2) as workers:
                root = Path(directory)
                legacy_id, newer_id = (str(uuid.uuid4()) for _ in range(2))
                self.create_fixture_rollout(root)
                codex_wake.turn_on(bridge.db, C)
                legacy = workers.submit(self.fixture_send, root, legacy_id, C, legacy=True, outcome="queue rejection",
                                        gates="real-queue,queue-child,finalizing1")
                release_queue = root / f"{legacy_id}.release-queue-child"
                release_receipt = root / f"{legacy_id}.release-finalizing1"
                try:
                    self.wait_for_fixture_gate(root, legacy_id, "queue-child", legacy)
                    inbox = self.fixture_mcp(root, C, "inbox", legacy=True, unread=True)
                    self.assertEqual([row["id"] for row in inbox], [legacy_id])
                    newer = workers.submit(self.fixture_send, root, newer_id, C, gates="real-queue,scan-queue,waiting")
                    self.wait_for_fixture_gate(root, newer_id, "waiting", newer)
                    if process_exits:
                        release_queue.touch()
                        self.wait_for_fixture_gate(root, legacy_id, "finalizing1", legacy)
                    saved = newer.result(timeout=5)
                    self.assertEqual(bridge.get(legacy_id)["wake"]["state"], "queueing")
                    self.assertFalse(saved["wake"]["detail"]["queue_attempted"])
                    if process_exits:
                        self.assertEqual(saved["wake"]["state"], "initial_skipped")
                        self.assertEqual(saved["wake"]["detail"]["reason"], codex_wake.UNTRACKED_QUEUE_UNRESOLVED)
                    else:
                        self.assertEqual(saved["wake"]["state"], "refused_owner")
                        pid = (root / f"{legacy_id}.queue-child").read_text().split()[0]
                        self.assertIn(f"process {pid} ", saved["wake"]["detail"]["reason"])
                finally:
                    release_queue.touch()
                    release_receipt.touch()

                self.assertEqual(legacy.result(timeout=5)["wake"]["state"], "failed")
                self.assertEqual([json.loads(line) for line in (root / "queue-effects.jsonl").read_text().splitlines()],
                                 [[legacy_id, "queue"]])
                inbox = self.fixture_mcp(root, C, "inbox", unread=True)
                self.assertEqual({row["id"] for row in inbox if row["read_at"] is None}, {legacy_id, newer_id})

    def test_legacy_follower_cannot_recheck_ownership_after_current_queue_rejects(self):
        alternate = "codex:" + uuid.UUID(IDENT).hex.upper()
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"AGENTPEERS_HOME": directory}), \
             Bridge() as bridge, ThreadPoolExecutor(max_workers=1) as worker:
            root = Path(directory)
            older_id, newer_id = str(uuid.uuid4()), str(uuid.uuid4())
            self.create_fixture_rollout(root)
            codex_wake.turn_on(bridge.db, C)
            older = worker.submit(self.fixture_send, root, older_id, alternate, outcome="queue rejection",
                                  gates="1,real-queue,queue-child")
            release_owner = root / f"{older_id}.release1"
            release_queue = root / f"{older_id}.release-queue-child"
            try:
                self.wait_for_fixture_owner(root, older_id, 1, older)
                self.assertEqual(self.fixture_mcp(root, C, "inbox", legacy=True, unread=True), [])
                release_owner.touch()
                self.wait_for_fixture_gate(root, older_id, "queue-child", older)
                pid = (root / f"{older_id}.queue-child").read_text().split()[0]
                second = self.fixture_send(root, newer_id, C, legacy=True, gates="real-queue,scan-queue")["wake"]
                self.assertEqual(second["state"], "refused_owner")
                self.assertIn(f"process {pid} ", second["detail"]["reason"])
                self.assertFalse(second["detail"]["queue_attempted"])
                self.assertEqual(bridge.get(older_id)["wake"]["state"], "queueing")
            finally:
                release_owner.touch()
                release_queue.touch()
            first = older.result(timeout=10)["wake"]
            self.assertEqual(first["state"], "failed")
            self.assertTrue(first["detail"]["queue_rejected"])
            self.assertNotEqual(first["id"], second["id"])
            stored = bridge.get(newer_id)["wake"]
            for field in ("id", "state", "detail"):
                self.assertEqual(stored[field], second[field])
            self.assertEqual([json.loads(line) for line in (root / "queue-effects.jsonl").read_text().splitlines()],
                             [[older_id, "queue"]])
            inbox = self.fixture_mcp(root, C, "inbox", unread=True)
            self.assertEqual({row["id"] for row in inbox if row["read_at"] is None}, {older_id, newer_id})

    def test_legacy_exact_sender_on_either_side_of_named_wake_skip(self):
        replacement = [{"id": OTHER, "runtime": "codex", "name_address": NAME, "surface": "shared-server"}]
        for late in (False, True):
            with self.subTest(after_skip_decision=late), tempfile.TemporaryDirectory() as directory, \
                 patch.dict(os.environ, {"AGENTPEERS_HOME": directory}), Bridge() as bridge, \
                 patch.object(self, "bridge", bridge), ThreadPoolExecutor(max_workers=1) as worker:
                root = Path(directory)
                lead_id, exact_id, shared_id = (str(uuid.uuid4()) for _ in range(3))
                release_owner = root / f"{lead_id}.release1"
                release_finalizing = root / f"{lead_id}.release-finalizing1"
                codex_wake.turn_on(bridge.db, C)
                lead = worker.submit(self.fixture_send, root, lead_id, NAME, named=NAME, gates="1,finalizing1")
                try:
                    self.wait_for_fixture_owner(root, lead_id, 1, lead)
                    original_wake = bridge.get(lead_id)["wake"]["id"]
                    with patch.object(native, "codex_sessions", return_value=replacement):
                        self.assertEqual([row["id"] for row in bridge.inbox(OTHER, unread=True)], [lead_id])
                    if late:
                        release_owner.touch()
                        self.wait_for_fixture_gate(root, lead_id, "finalizing1", lead)
                    exact = self.fixture_send(root, exact_id, C, legacy=True)
                    shared = self.fixture_send(root, shared_id, C, legacy=True)
                finally:
                    release_owner.touch()
                    release_finalizing.touch()

                sent = lead.result(timeout=10)
                expected_state = "initial_skipped" if late else "queued"
                self.assertEqual((sent["wake"]["id"], sent["wake"]["state"]), (original_wake, expected_state))
                self.assertIn(INBOX_SELECTION, sent["delivery_note"])
                self.assertIsNone(sent["read_at"])
                saved = bridge.get(exact_id)
                self.assertEqual(saved["wake"]["state"], "queued")
                self.assertEqual(saved["wake"]["id"] != original_wake, late)
                self.assertEqual(exact["wake"]["state"], "queued" if late else "queueing")
                self.assertEqual(exact["wake"]["coalesced"], not late)
                self.assertEqual((shared["wake"]["id"], shared["wake"]["coalesced"]), (saved["wake"]["id"], True))
                self.assertEqual(bridge.get(shared_id)["wake"]["state"], "queued")
                self.assertIsNone(saved["read_at"])
                for legacy in (False, True):
                    retry = self.fixture_send(root, exact_id, C, legacy=legacy)
                    self.assertTrue(retry["reused_id"])
                    self.assertFalse(retry["submission_attempted"])
                    for field in ("id", "state", "coalesced", "detail"):
                        self.assertEqual(retry["wake"][field], saved["wake"][field])
                with patch.object(native, "codex_sessions", return_value=replacement):
                    self.assertEqual([row["id"] for row in bridge.inbox(OTHER, unread=True)], [lead_id])
                    with self.assertRaisesRegex(ValueError, "only the addressed session"):
                        bridge.ack(exact_id, OTHER)
                self.assertEqual({row["id"] for row in self.legacy_mcp(C, "inbox", unread=True)},
                                 {lead_id, exact_id, shared_id})
                effects = [json.loads(line) for line in (root / "queue-effects.jsonl").read_text().splitlines()]
                queued_by = exact_id if late else lead_id
                self.assertEqual(effects, [[queued_by, "queue"], [queued_by, "open"]])

    def test_locked_legacy_inbox_preserves_pending_wakes_and_retirement_receipts(self):
        cases = (("before reservation", NAME, "delivery"), ("initial wake", C, "1"),
                 ("name retirement", NAME, "1"), ("exact follow-up", NAME, "1,2"))
        for phase, to, gates in cases:
            with self.subTest(phase=phase), tempfile.TemporaryDirectory() as directory, \
                 patch.dict(os.environ, {"AGENTPEERS_HOME": directory}), Bridge() as bridge, \
                 patch.object(self, "bridge", bridge), ThreadPoolExecutor(max_workers=2) as workers:
                root = Path(directory)
                lead_id = str(uuid.uuid4())
                retire = phase in ("name retirement", "exact follow-up")
                name = NAME if to == NAME else ""
                render = root / f"{lead_id}.render"
                release_render = render.with_suffix(".release_render")
                codex_wake.turn_on(bridge.db, C)
                lead = workers.submit(self.fixture_send, root, lead_id, to, named=name, gates=gates)
                fake = Fake()
                try:
                    if phase == "before reservation":
                        self.wait_for_fixture_gate(root, lead_id, "delivery", lead)
                        self.assertIsNone(bridge.get(lead_id)["wake"])
                    else:
                        self.wait_for_fixture_owner(root, lead_id, 1, lead)
                        self.assertEqual(bridge.get(lead_id)["wake"]["state"], "queueing")
                    if retire:
                        exact = self.send(fake, "exact follower")
                        self.assertTrue(exact["wake"]["coalesced"])
                        self.assertEqual(exact["wake"]["id"], bridge.get(lead_id)["wake"]["id"])
                    if phase == "exact follow-up":
                        self.set_retirement_registry([{"retired": NAME, "replacement": None}])
                        (root / f"{lead_id}.release1").touch()
                        self.wait_for_fixture_owner(root, lead_id, 2, lead)
                        self.assertEqual(bridge.get(exact["id"])["wake"]["state"], "queueing")

                    reader = workers.submit(self.legacy_mcp, C, "inbox", unread=True, render_gate=render)
                    self.wait_for_fixture_gate(root, lead_id, "render", reader)
                    self.assertEqual([row[0] for row in bridge.db.execute("SELECT chat FROM inbox_reads")], [C])
                    self.assertIsNone(bridge.db.execute("SELECT 1 FROM inbox_collections").fetchone())
                    with closing(sqlite3.connect(root / "messages.sqlite3", isolation_level=None)) as lock:
                        lock.execute("BEGIN EXCLUSIVE")
                        release_render.touch()
                        result = reader.result(timeout=5)
                    self.assertEqual(result, {"isError": True, "content": [{"type": "text", "text": "database is locked"}]})
                    if phase == "name retirement":
                        self.set_retirement_registry([{"retired": NAME, "replacement": None}])
                finally:
                    release_render.touch()
                    for gate in gates.split(","):
                        (root / f"{lead_id}.release{gate}").touch()

                sent = lead.result(timeout=10)
                retry = self.fixture_send(root, lead_id, to, named=name)
                self.assertTrue(retry["reused_id"])
                self.assertIsNotNone(sent["wake"], sent["receipt"])
                for receipt in (sent, bridge.get(lead_id), retry):
                    self.assertEqual(receipt["wake"], sent["wake"])
                    self.assertEqual(receipt["wake"]["state"], "refused_retired" if retire else "queued")
                    self.assertIsNone(receipt["read_at"])
                    for field in ("delivery_note", "destination_note"):
                        self.assertNotIn(INBOX_SELECTION, receipt[field])
                if retire:
                    self.assertFalse(sent["wake"]["detail"]["queue_attempted"])
                    self.assertFalse(sent["wake"]["detail"]["link_attempted"])
                    follower = bridge.get(exact["id"])
                    self.assertNotEqual(follower["wake"]["id"], sent["wake"]["id"])
                    self.assertEqual(follower["wake"]["state"], "queued")
                    self.assertIsNone(follower["read_at"])
                    for field in ("delivery_note", "destination_note"):
                        self.assertNotIn(INBOX_SELECTION, follower[field])
                effects = (root / "queue-effects.jsonl").read_text().splitlines()
                self.assertEqual([json.loads(line) for line in effects], [[lead_id, "queue"], [lead_id, "open"]])
                self.assertEqual(fake.calls, [])
                ids = {row["id"] for row in self.legacy_mcp(C, "inbox", unread=True)}
                self.assertEqual(ids, {lead_id, exact["id"]} if retire else {lead_id})


    def test_newer_legacy_reservation_only_supersedes_if_it_could_queue(self):
        alternate = "codex:" + uuid.UUID(IDENT).hex.upper()
        cases = (("refusal", "refused_uncertain", []), ("pending refusal", "refused_uncertain", []),
                 ("pending", "queued", ["queue", "open"]),
                 ("queued", "queued", ["queue", "open"]), ("queue timeout", "uncertain", ["queue"]),
                 ("link timeout", "link_failed", ["queue", "open"]),
                 ("link failure", "link_failed", ["queue", "open"]),
                 ("queued then read", "queued", ["queue", "open"]),
                 ("named queued", "queued", ["queue", "open"]),
                 ("queued then refusal", "queued", ["queue", "open"]))
        for phase in ("initial", "before follow-up reservation", "follow-up"):
            for outcome, newer_state, operations in cases:
                with self.subTest(phase=phase, outcome=outcome), tempfile.TemporaryDirectory() as directory, \
                     patch.dict(os.environ, {"AGENTPEERS_HOME": directory}), Bridge() as bridge, \
                     patch.object(self, "bridge", bridge), ThreadPoolExecutor(max_workers=2) as workers:
                    root = Path(directory)
                    codex_wake.turn_on(bridge.db, C)
                    lead_id, newer_id = str(uuid.uuid4()), str(uuid.uuid4())
                    named = phase != "initial"
                    legacy_pending = outcome in ("pending", "pending refusal")
                    lead = workers.submit(self.fixture_send, root, lead_id, NAME if named else C,
                                          named=NAME if named else "", gates="1,2,waiting")
                    release_lead = root / f"{lead_id}.release1"
                    release_followup = root / f"{lead_id}.release2"
                    release_newer = root / f"{newer_id}.release1"
                    try:
                        self.wait_for_fixture_owner(root, lead_id, 1, lead)
                        canonical = self.send(Fake())["id"] if named else lead_id
                        missed = self.send(Fake(), to=alternate)
                        self.assertTrue(missed["wake"]["coalesced"])
                        if named:
                            self.set_retirement_registry([{"retired": NAME, "replacement": None}])
                        if phase == "follow-up":
                            release_lead.touch()
                            self.wait_for_fixture_owner(root, lead_id, 2, lead)
                        older = bridge.get(missed["id"])["wake"]
                        self.assertEqual(older["state"], "queueing")
                        self.assertEqual(older["id"], bridge.get(canonical)["wake"]["id"])
                        collected = {row["id"] for row in self.legacy_mcp(C, "inbox", unread=True)}
                        self.assertIn(canonical, collected)
                        self.assertNotIn(missed["id"], collected)
                        if phase == "before follow-up reservation":
                            self.assertEqual(self.legacy_mcp(C, "acknowledge", id=canonical)["receipt"], "read")

                        if legacy_pending:
                            pending = workers.submit(self.fixture_send, root, newer_id, C, legacy=True, gates="1",
                                                     outcome="refusal" if outcome == "pending refusal" else "queued")
                            self.wait_for_fixture_owner(root, newer_id, 1, pending)
                            newer = bridge.get(newer_id)
                            self.assertEqual(newer["wake"]["state"], "queueing")
                        else:
                            newer_name = "other-fixture-name" if outcome == "named queued" else ""
                            newer = self.fixture_send(root, newer_id, newer_name or C, legacy=True, named=newer_name,
                                                      outcome="queued" if newer_state == "queued" else outcome)
                            self.assertEqual(newer["wake"]["state"], newer_state)
                        self.assertNotEqual(newer["wake"]["id"], older["id"])
                        if outcome == "queued then read":
                            read = self.legacy_mcp(C, "inbox", unread=True)
                            self.assertIn(newer_id, {row["id"] for row in read})
                            self.assertNotIn(missed["id"], {row["id"] for row in read})
                        if outcome in ("refusal", "queued then refusal"):
                            refused = newer
                            if outcome == "queued then refusal":
                                self.legacy_mcp(C, "inbox", unread=True)
                                refused = self.fixture_send(root, str(uuid.uuid4()), C, legacy=True, outcome="refusal")
                                self.assertEqual(refused["wake"]["state"], "refused_uncertain")
                                self.assertNotEqual(refused["wake"]["id"], newer["wake"]["id"])
                            self.assertIs(refused["wake"]["detail"]["queue_attempted"], False)

                        release_followup.touch()
                        release_lead.touch()
                        if legacy_pending:
                            self.wait_for_fixture_gate(root, lead_id, "waiting", lead)
                            self.assertEqual(bridge.get(missed["id"])["wake"]["state"], "queueing")
                            self.assertFalse((root / "queue-effects.jsonl").exists())
                            release_newer.touch()
                            newer = pending.result(timeout=10)
                            self.assertEqual(newer["wake"]["state"], newer_state)
                        lead_receipt = lead.result(timeout=10)
                        if named:
                            self.assertEqual(lead_receipt["wake"]["state"], "refused_retired")
                    finally:
                        for release in (release_lead, release_followup, release_newer):
                            release.touch()

                    receipt = bridge.get(missed["id"])
                    self.assertEqual((receipt["recipient"], receipt["requested_to"], receipt["recipient_name"]),
                                     (alternate, alternate, None))
                    self.assertIsNone(receipt["read_at"])
                    if outcome in ("refusal", "pending refusal"):
                        self.assertEqual(receipt["wake"]["state"], "queued")
                        if named:
                            self.assertNotEqual(receipt["wake"]["id"], lead_receipt["wake"]["id"])
                        expected = [[lead_id, "queue"], [lead_id, "open"]]
                    else:
                        if phase == "before follow-up reservation" and outcome in ("pending", "queued", "queue timeout",
                                                                                 "link timeout"):
                            wake = receipt["wake"]
                            updated = bridge.get(newer_id)["wake"]
                            self.assertEqual((wake["id"], wake["chat"], wake["state"], wake["detail"]),
                                             (newer["wake"]["id"], C, updated["state"], newer["wake"]["detail"]))
                            self.assertTrue(wake["coalesced"])
                            self.assertEqual(wake["state"], "link_uncertain" if outcome == "link timeout" else newer_state)
                            self.assertEqual(receipt["receipt"], updated["receipt"])
                            self.assertIn("shared wake", wake["note"])
                        else:
                            self.assertEqual(receipt["wake"]["state"], "initial_skipped" if not named else "skipped")
                            self.assertEqual(receipt["wake"]["detail"]["reason"],
                                             "a newer wake reservation superseded it")
                            self.assertIs(receipt["wake"]["detail"]["queue_attempted"], False)
                            if phase == "before follow-up reservation":
                                self.assertEqual(receipt["receipt"],
                                                 "saved unread; not woken: a newer wake reservation superseded it")
                        expected = [[newer_id, operation] for operation in operations]
                    if phase == "before follow-up reservation":
                        self.assertNotEqual(receipt["wake"]["id"], lead_receipt["wake"]["id"])
                        self.assertNotIn("retired", receipt["receipt"])
                        self.assertNotIn("retired_name_only", receipt["wake"]["detail"])
                        self.assertEqual(bridge.get(lead_id)["wake"], lead_receipt["wake"])
                        legacy = self.legacy_mcp(alternate, "message_status", id=missed["id"])
                        self.assertEqual(legacy["wake"]["id"], receipt["wake"]["id"])
                        legacy_states = {"skipped": "failed", "link_uncertain": "uncertain"}
                        self.assertEqual(legacy["wake"]["state"], legacy_states.get(receipt["wake"]["state"],
                                                                                   receipt["wake"]["state"]))
                        self.assertIsNone(legacy["read_at"])
                        fake = Fake()
                        reused = self.send(fake, to=alternate, ident=missed["id"])
                        self.assertTrue(reused["reused_id"])
                        self.assertEqual(reused["wake"], receipt["wake"])
                        if outcome in ("pending", "queued", "queue timeout", "link timeout", "named queued"):
                            # A skipped wake for the acknowledged follower must not eclipse the live wake.
                            self.assertEqual(bridge.get(canonical)["wake"]["state"], "skipped")
                            follower = self.send(fake, "new current send after the name refusal")
                            legacy_follower = self.fixture_send(root, str(uuid.uuid4()), C, legacy=True)
                            for shared in (follower, legacy_follower):
                                self.assertEqual(shared["wake"]["id"], newer["wake"]["id"])
                                self.assertTrue(shared["wake"]["coalesced"])
                        self.assertEqual(fake.calls, [])
                        ack = self.legacy_mcp(alternate, "acknowledge", id=missed["id"])
                        acknowledged = bridge.get(missed["id"])
                        self.assertEqual(acknowledged["receipt"], "read")
                        self.assertEqual((acknowledged["read_at"], acknowledged["read_by"]), (ack["read_at"], alternate))
                        self.assertEqual(acknowledged["wake"]["id"], receipt["wake"]["id"])
                    effects = [json.loads(line) for line in (root / "queue-effects.jsonl").read_text().splitlines()]
                    self.assertEqual(effects, expected)

    def test_inbox_scope_at_queue_eligibility_checks(self):
        alternate = "codex:" + uuid.UUID(IDENT).hex.upper()
        for phase in ("initial", "before follow-up reservation", "follow-up"):
            for scope in ("legacy canonical", "legacy alternate", "current"):
                with self.subTest(phase=phase, scope=scope), tempfile.TemporaryDirectory() as root, \
                     patch.dict(os.environ, {"AGENTPEERS_HOME": root}), Bridge() as bridge, \
                     patch.object(self, "bridge", bridge):
                    codex_wake.turn_on(bridge.db, C)
                    fake, messages = Fake(), {}

                    def collect():
                        current = scope == "current"
                        actor = C if scope == "legacy canonical" else alternate
                        with Bridge() as reader:
                            rows = (reader.inbox(actor, unread=True) if current else
                                    self.legacy_mcp(actor, "inbox", unread=True))
                            self.assertEqual([row["id"] for row in rows if row["id"] in messages.values()],
                                             [messages[alternate], messages[C]] if current else [messages[actor]])
                            for ident in messages.values():
                                self.assertIsNone(reader.get(ident)["read_at"])
                        self.assertEqual(fake.calls, [])

                    def join_wake():
                        follower = self.send(fake, "alternate address", to=alternate)
                        self.assertTrue(follower["wake"]["coalesced"])
                        self.assertEqual(follower["wake"]["id"], bridge.get(messages[C])["wake"]["id"])
                        messages[alternate] = follower["id"]

                    def initial(ident):
                        messages[C] = ident
                        join_wake()
                        collect()

                    def named():
                        messages[C] = self.send(fake, "canonical address")["id"]
                        join_wake()
                        self.set_retirement_registry([{"retired": NAME, "replacement": None}])
                        if phase == "before follow-up reservation":
                            collect()

                    if phase == "initial":
                        sent = self.send_with_pending_initial_wake(fake, initial)
                    else:
                        sent = self.send_with_pending_named_wake(
                            fake, named, during_followup=collect if phase == "follow-up" else None)
                        self.assertEqual(sent["wake"]["state"], "refused_retired")

                    if scope == "current":
                        self.assertEqual(fake.calls, [])
                        if phase != "initial":
                            exact = bridge.get(messages[C])["wake"]
                            self.assertEqual(exact["state"], "skipped", exact["detail"])
                            self.assertNotEqual(exact["id"], sent["wake"]["id"])
                    else:
                        self.assertEqual(fake.calls, [self.queue_argv(), self.open_argv()])
                        canonical, alternate_mail = (bridge.get(messages[address]) for address in (C, alternate))
                        self.assertEqual(canonical["wake"]["id"], alternate_mail["wake"]["id"])
                        for receipt in (canonical, alternate_mail):
                            self.assertEqual(receipt["wake"]["state"], "queued", receipt["wake"]["detail"])
                            self.assertIsNone(receipt["read_at"])
                            for field in ("delivery_note", "destination_note"):
                                self.assertNotIn(INBOX_SELECTION, receipt[field])
                        if phase != "initial":
                            self.assertNotEqual(canonical["wake"]["id"], sent["wake"]["id"])

    def test_newer_refusal_before_queue_preserves_pending_uncollected_work(self):
        alternate = "codex:" + uuid.UUID(IDENT).hex.upper()
        for phase in ("initial", "before follow-up reservation", "follow-up"):
            with self.subTest(phase=phase), tempfile.TemporaryDirectory() as root, \
                 patch.dict(os.environ, {"AGENTPEERS_HOME": root}), Bridge() as bridge, \
                 patch.object(self, "bridge", bridge):
                codex_wake.turn_on(bridge.db, C)
                fake, pending = Fake(), []

                def refuse_newer():
                    inbox = self.legacy_mcp(C, "inbox", unread=True)
                    self.assertNotIn(pending[0], {row["id"] for row in inbox})
                    refusal = codex_wake.NotWoken("refused_uncertain", "fixture ownership refusal")
                    with Bridge() as other, patch.object(codex_wake, "ownership", side_effect=refusal):
                        newer = other.send(A, C, "newer reservation", "test only", expects="ack")
                        self.assertNotEqual(newer["wake"]["id"], other.get(pending[0])["wake"]["id"])
                    self.assertEqual(newer["wake"]["state"], "refused_uncertain")
                    self.assertFalse(newer["wake"]["detail"]["queue_attempted"])
                    self.assertEqual(fake.calls, [])

                def initial(ident):
                    pending.append(self.send(fake, "alternate address", to=alternate)["id"])
                    self.assertEqual(bridge.get(pending[0])["wake"]["id"], bridge.get(ident)["wake"]["id"])
                    refuse_newer()

                def named():
                    pending.append(self.send(fake, "alternate exact address", to=alternate)["id"])
                    self.set_retirement_registry([{"retired": NAME, "replacement": None}])
                    if phase == "before follow-up reservation":
                        refuse_newer()

                if phase == "initial":
                    self.send_with_pending_initial_wake(fake, initial)
                else:
                    sent = self.send_with_pending_named_wake(
                        fake, named, during_followup=refuse_newer if phase == "follow-up" else None)
                    self.assertEqual(sent["wake"]["state"], "refused_retired")
                    self.assertNotEqual(bridge.get(pending[0])["wake"]["id"], sent["wake"]["id"])
                self.assertEqual(bridge.get(pending[0])["wake"]["state"], "queued")
                self.assertEqual(fake.calls, [self.queue_argv(), self.open_argv()])

    def test_legacy_read_before_assignment_closes_an_uncertain_wake_to_later_mail(self):
        codex_wake.turn_on(self.bridge.db, C)
        fake = Fake(queue_error=subprocess.TimeoutExpired(self.queue_argv(), 20))
        first = self.send(fake, "first")
        alternate = "codex:" + uuid.UUID(IDENT).hex.upper()
        ident = str(uuid.uuid4())
        entered, resume = threading.Event(), threading.Event()

        def receive_route(_sender):
            entered.set()
            resume.wait(10)
            return {"session_id": A, "status": "available"}

        def send_follower():
            with Bridge() as bridge:
                return bridge.send(A, alternate, "follower", "test only", expects="ack", ident=ident)

        with patch.object(native, "receive_route", side_effect=receive_route), \
             patch.object(codex_wake.subprocess, "run", side_effect=fake), \
             ThreadPoolExecutor(max_workers=1) as worker:
            pending = worker.submit(send_follower)
            try:
                self.assertTrue(entered.wait(5))
                self.assertIsNone(self.bridge.get(ident)["recipient"])
                self.assertEqual(self.legacy_mcp(alternate, "inbox", unread=True), [])
            finally:
                resume.set()
            follower = pending.result(timeout=10)
        self.assertNotEqual(follower["wake"]["id"], first["wake"]["id"])
        self.assertFalse(follower["wake"]["coalesced"])

        later = self.send(fake, "also shares the uncertain wake", to=alternate)
        self.assertEqual((later["wake"]["id"], later["wake"]["state"]), (follower["wake"]["id"], "uncertain"))
        self.assertEqual(fake.calls, [self.queue_argv()] * 2)
        self.assertEqual([row["id"] for row in self.legacy_mcp(alternate, "inbox", unread=True)],
                         [later["id"], follower["id"]])
        self.assertIsNone(codex_wake.outstanding(self.bridge.db, C, time.time()))

    def test_partial_legacy_read_closes_completed_wake_to_later_mail(self):
        alternate = "codex:" + uuid.UUID(IDENT).hex.upper()
        for outcome in ("queued", "uncertain", "link_uncertain"):
            with self.subTest(outcome=outcome), tempfile.TemporaryDirectory() as root, \
                 patch.dict(os.environ, {"AGENTPEERS_HOME": root}), Bridge() as bridge, \
                 patch.object(self, "bridge", bridge):
                codex_wake.turn_on(bridge.db, C)
                fake = Fake(queue_error=subprocess.TimeoutExpired(self.queue_argv(), 20) if outcome == "uncertain" else None,
                            open_error=subprocess.TimeoutExpired(self.open_argv(), 10) if outcome == "link_uncertain" else None)
                first = self.send(fake, "literal address")
                missed = self.send(fake, "alternate address", to=alternate)
                self.assertEqual(missed["wake"]["id"], first["wake"]["id"])
                self.assertEqual(first["wake"]["state"], outcome)
                self.assertEqual([row["id"] for row in self.legacy_mcp(C, "inbox", unread=True)], [first["id"]])
                self.assertIsNone(bridge.get(missed["id"])["read_at"])

                fresh = Fake()
                later = self.send(fresh, "after partial read")
                self.assertNotEqual(later["wake"]["id"], first["wake"]["id"])
                self.assertFalse(later["wake"]["coalesced"])
                self.assertEqual(fresh.calls, [self.queue_argv(), self.open_argv()])

    def test_read_between_assignment_and_reservation_explains_skipped_wake(self):
        alternate = "codex:" + uuid.UUID(IDENT).hex.upper()
        inventory = [{"id": C, "runtime": "codex", "name_address": NAME, "surface": "shared-server"}]
        cases = [(to, reader) for to in (alternate, NAME)
                 for reader in ("current", "legacy literal", "legacy equivalent")]
        for to, reader in cases:
            recipient = C if to == NAME else alternate
            actor = alternate if recipient == C else C
            if reader == "legacy literal":
                actor = recipient
            visible = reader != "legacy equivalent"
            with self.subTest(to=to, reader=reader), tempfile.TemporaryDirectory() as root, \
                 patch.dict(os.environ, {"AGENTPEERS_HOME": root}), Bridge() as bridge, \
                 patch.object(self, "bridge", bridge), patch.object(native, "codex_sessions", return_value=inventory):
                codex_wake.turn_on(bridge.db, C)
                fake = Fake()

                def collect(_target, envelope, **kwargs):
                    ident = envelope["id"]
                    self.assertEqual(bridge.get(ident)["recipient"], recipient)
                    if reader == "current":
                        with Bridge() as inbox_bridge:
                            rows = inbox_bridge.inbox(actor, unread=True)
                    else:
                        rows = self.legacy_mcp(actor, "inbox", unread=True)
                    self.assertEqual([row["id"] for row in rows], [ident] if visible else [])
                    self.assertEqual(bridge.db.execute("SELECT count(*) FROM wake_signals").fetchone()[0], 0)
                    raise no_route()

                with patch.object(native, "send_codex", side_effect=collect):
                    sent = self.send(fake, to=to)
                self.assertIsNone(sent["read_at"])
                if reader != "current":
                    self.assertEqual(sent["wake"]["state"], "queued")
                    self.assertNotIn("wake_skip_reason", sent["detail"])
                    for field in ("delivery_note", "destination_note"):
                        self.assertNotIn(INBOX_SELECTION, sent[field])
                    self.assertEqual(fake.calls, [self.queue_argv(), self.open_argv()])
                    continue

                ident = sent["id"]
                self.assertIsNone(sent["wake"])
                self.assertIsNone(sent["read_by"])
                self.assertEqual(sent["delivery"], "unavailable")
                self.assertTrue(sent["mailbox_available"])
                self.assertEqual(sent["detail"]["route_failure"]["code"], "desktop_ipc_unsupported")
                self.assertEqual(sent["detail"]["wake_skip_reason"], "inbox_collected_before_reservation")
                self.assertEqual(sent["receipt"], "no wake queued because an inbox check selected the message")
                for field in ("delivery_note", "destination_note"):
                    self.assertIn(INBOX_SELECTION, sent[field])
                    self.assertIn("Client receipt is unconfirmed.", sent[field])
                    self.assertIn("AgentPeers skipped queueing a wake signal.", sent[field])
                    self.assertIn("Acknowledgment is still pending.", sent[field])
                    self.assertIn("Task completion requires separate evidence.", sent[field])
                    self.assertNotIn("can collect", sent[field])
                    self.assertNotIn("to collect", sent[field])
                    self.assertEqual(bridge.get(ident)[field], sent[field])

                old_status = self.legacy_mcp(recipient, "message_status", id=ident)
                self.assertIsNone(old_status["wake"])
                self.assertIsNone(old_status["read_at"])
                self.assertEqual(old_status["detail"]["wake_skip_reason"], sent["detail"]["wake_skip_reason"])
                acknowledgment = bridge.ack(ident, actor)
                self.assertEqual(acknowledgment["delivery"], "read")
                acked = self.send(fake, to=to, ident=ident)
                self.assertTrue(acked["reused_id"])
                self.assertIsNone(acked["wake"])
                self.assertEqual(acked["transport_status"], "unavailable")
                self.assertEqual(acked["read_at"], acknowledgment["read_at"])
                self.assertEqual(acked["delivery"], "read")
                self.assertEqual(acked["receipt"], "read")
                self.assertIn("The recipient has acknowledged it.", acked["delivery_note"])
                self.assertEqual(bridge.db.execute("SELECT count(*) FROM wake_signals").fetchone()[0], 0)
                self.assertEqual(fake.calls, [])
                self.assertEqual(self.send(fake, "later", to=to)["wake"]["state"], "queued")
                self.assertEqual(fake.calls, [self.queue_argv(), self.open_argv()])

    def test_acknowledgment_without_inbox_collection_does_not_claim_collection(self):
        codex_wake.turn_on(self.bridge.db, C)
        fake = Fake()

        def acknowledge(_target, envelope, **kwargs):
            self.bridge.ack(envelope["id"], C)
            raise no_route()

        with patch.object(native, "send_codex", side_effect=acknowledge):
            sent = self.send(fake)
        self.assertEqual(sent["delivery"], "read")
        self.assertIsNone(sent["wake"])
        self.assertNotIn("wake_skip_reason", sent["detail"])
        self.assertNotIn(INBOX_SELECTION, sent["delivery_note"])
        self.assertEqual(fake.calls, [])

    def test_handoff_collection_before_reservation_requires_exact_evidence(self):
        from agentpeers.mcp import dispatch

        former = {"id": C, "runtime": "codex", "name_address": NAME, "surface": "shared-server"}
        replacement = {**former, "id": OTHER}
        for reader in ("current", "0.11.4"):
            for unique in (True, False):
                roster = [former]
                with self.subTest(reader=reader, unique=unique), tempfile.TemporaryDirectory() as root, \
                     patch.dict(os.environ, {"AGENTPEERS_HOME": root}), self.legacy.Bridge() as old, \
                     Bridge() as bridge, patch.object(self, "bridge", bridge), \
                     patch.object(native, "codex_sessions", return_value=roster), \
                     patch.object(self.legacy.native, "codex_sessions", return_value=roster), \
                     patch.object(self.legacy.native, "claude_sessions", return_value=[]):
                    codex_wake.turn_on(bridge.db, C)
                    fake = Fake()
                    proved = reader == "current" and unique

                    def collect(_target, envelope, **kwargs):
                        ident = envelope["id"]
                        self.assertEqual(bridge.get(ident)["recipient"], C)
                        roster[:] = [replacement] if unique else [former, replacement]
                        rows = (dispatch("inbox", {"unread": True}, OTHER) if reader == "current" else
                                old.inbox(OTHER, unread=True))
                        self.assertEqual([row["id"] for row in rows], [ident] if unique else [])
                        # The already-open 0.11.4 reader writes the same kind of
                        # watermark after either lookup. Its roster is transient.
                        self.assertEqual([row[0] for row in bridge.db.execute("SELECT chat FROM inbox_reads")],
                                         [OTHER])
                        self.assertEqual(bridge.db.execute("SELECT count(*) FROM wake_signals").fetchone()[0], 0)
                        raise no_route()

                    with patch.object(native, "send_codex", side_effect=collect):
                        sent = self.send(fake, to=NAME)
                    self.assertEqual(sent["recipient"], C)
                    self.assertIsNone(sent["read_at"])
                    self.assertIsNone(sent["read_by"])
                    if proved:
                        self.assertIsNone(sent["wake"])
                        self.assertEqual(sent["detail"]["wake_skip_reason"],
                                         codex_wake.INBOX_COLLECTED_BEFORE_RESERVATION)
                        self.assertEqual(bridge.db.execute("SELECT count(*) FROM wake_signals").fetchone()[0], 0)
                        self.assertEqual(fake.calls, [])
                    else:
                        self.assertNotIn("wake_skip_reason", sent["detail"])
                        self.assertEqual(sent["wake"]["state"], "queued")
                        self.assertEqual(fake.calls, [self.queue_argv(), self.open_argv()])
                    selected = bridge.db.execute("SELECT message_id FROM inbox_collections")
                    self.assertEqual([row[0] for row in selected], [sent["id"]] if proved else [])

    def test_shared_wake_in_both_directions_with_queue_and_link_timeouts(self):
        old_native, old_wake = self.legacy.native, self.legacy.codex_wake
        unavailable = old_native.Unavailable("Desktop IPC connection failed", code="desktop_ipc_unsupported",
                                             live_delivery_attempted=False)
        outcomes = (
            ("queued", Fake, "wake queued"),
            ("uncertain", lambda: Fake(queue_error=subprocess.TimeoutExpired(self.queue_argv(), 20)),
             "wake uncertain, not retried"),
            ("link_uncertain", lambda: Fake(open_error=subprocess.TimeoutExpired(self.open_argv(), 10)),
             "wake queued, app link outcome uncertain after timeout, not retried"),
        )
        with patch.object(old_native, "send_codex", side_effect=unavailable), \
             patch.object(old_native, "codex_sessions", return_value=[]), \
             patch.object(old_native, "receive_route", return_value={"session_id": A, "status": "available"}), \
             patch.object(old_wake, "queue_binary", return_value="/fixture/codex"), \
             patch.object(old_wake, "ownership", return_value={"app": APP}):
            for old_first in (False, True):
                for state, fake_for_outcome, receipt in outcomes:
                    with self.subTest(old_first=old_first, outcome=state), tempfile.TemporaryDirectory() as root, \
                         patch.dict(os.environ, {"AGENTPEERS_HOME": root}), Bridge() as current, self.legacy.Bridge() as old:
                        self.assertEqual(old.root, current.root)
                        codex_wake.turn_on(current.db, C)
                        self.assert_shared_wake(current, old, old_first, state, fake_for_outcome(), receipt)

    def test_legacy_exact_send_follows_the_replacement_wake_for_a_retired_name(self):
        fake, before, during = Fake(), [], []
        old_native, old_wake = self.legacy.native, self.legacy.codex_wake
        unavailable = old_native.Unavailable("no fixture route", live_delivery_attempted=False)
        codex_wake.turn_on(self.bridge.db, C)

        def legacy_send(label):
            with self.legacy.Bridge() as old:
                return old.send(A, C, label, "test only", expects="ack")

        def during_ownership():
            self.set_retirement_registry([{"retired": NAME, "replacement": OTHER}])
            before.append(legacy_send("queued behind the name"))

        def during_followup():
            during.append(legacy_send("queued behind the exact ID"))

        with patch.object(old_native, "send_codex", side_effect=unavailable), \
             patch.object(old_native, "codex_sessions", return_value=[]), \
             patch.object(old_native, "claude_sessions", return_value=[]), \
             patch.object(old_native, "receive_route", return_value={"session_id": A, "status": "available"}), \
             patch.object(old_wake, "ownership", side_effect=AssertionError("legacy send must coalesce")):
            named = self.send_with_pending_named_wake(fake, during_ownership, during_followup=during_followup)
        self.assertEqual(named["wake"]["state"], "refused_retired")
        self.assertEqual(before[0]["wake"]["id"], named["wake"]["id"])
        self.assertEqual(during[0]["wake"]["state"], "queueing")
        exact_id = during[0]["wake"]["id"]
        self.assertNotEqual(exact_id, named["wake"]["id"])
        self.assertEqual(fake.calls, [self.queue_argv(), self.open_argv()])
        with self.legacy.Bridge() as old:
            for message, coalesced in ((before[0], False), (during[0], True)):
                wake = old.get(message["id"])["wake"]
                self.assertEqual((wake["id"], wake["state"], wake["coalesced"]),
                                 (exact_id, "queued", coalesced))
                old.ack(message["id"], C)
                self.assertEqual(self.bridge.get(message["id"])["receipt"], "read")

    def test_collection_receipt_survives_ownership_retries_and_acknowledgment(self):
        alternate = "codex:" + uuid.UUID(IDENT).hex.upper()
        reason = codex_wake.COLLECTED
        for phase in ("initial", "before follow-up reservation", "follow-up"):
            for legacy in (False, True):
                with self.subTest(phase=phase, legacy_reader=legacy), tempfile.TemporaryDirectory() as root, \
                     patch.dict(os.environ, {"AGENTPEERS_HOME": root}), Bridge() as bridge, \
                     patch.object(self, "bridge", bridge):
                    codex_wake.turn_on(bridge.db, C)
                    fake, pending = Fake(), []
                    to = C if phase == "initial" else alternate
                    actor = to if legacy else alternate
                    body = "first exact send" if phase == "initial" else "mail for the reader"

                    def collect():
                        with Bridge() as reader:
                            rows = (self.legacy_mcp(actor, "inbox", unread=True) if legacy else
                                    reader.inbox(actor, unread=True))
                            returned = {row["id"]: row for row in rows}
                            self.assertIn(pending[0], returned)
                            self.assertIsNone(returned[pending[0]]["read_at"])
                            self.assertNotIn(pending[1], returned)
                        self.assertEqual(fake.calls, [])

                    def join_and_acknowledge():
                        follower = self.send(fake, "acknowledged without inbox collection", to=to)
                        self.assertTrue(follower["wake"]["coalesced"])
                        bridge.ack(follower["id"], actor)
                        pending.append(follower["id"])

                    def initial(ident):
                        pending.append(ident)
                        join_and_acknowledge()
                        collect()

                    def named():
                        pending.append(self.send(fake, body, to=to)["id"])
                        join_and_acknowledge()
                        self.set_retirement_registry([{"retired": NAME, "replacement": None}])
                        if phase == "before follow-up reservation":
                            collect()

                    if phase == "initial":
                        current = self.send_with_pending_initial_wake(fake, initial)
                    else:
                        self.send_with_pending_named_wake(fake, named, during_followup=collect if phase == "follow-up" else None)
                        current = bridge.get(pending[0])

                    ident = pending[0]
                    wake = current["wake"]
                    if legacy:
                        self.assertEqual(wake["state"], "queued")
                        self.assertEqual(current["receipt"], "saved unread; wake queued")
                    else:
                        self.assertEqual(wake["state"], "initial_skipped" if phase == "initial" else "skipped")
                        self.assertEqual(wake["detail"]["reason"], reason)
                        self.assertEqual(current["receipt"], "saved unread; not woken: " + reason)
                    self.assertIs(wake["detail"]["queue_attempted"], legacy)
                    self.assertIs(wake["detail"]["link_attempted"], legacy)
                    self.assertEqual(current["delivery"], "unavailable")
                    self.assertIsNone(current["read_at"])
                    self.assertIsNone(current["read_by"])
                    ack_only = bridge.get(pending[1])
                    self.assertEqual(ack_only["delivery"], "read")
                    for field in ("delivery_note", "destination_note"):
                        self.assertNotIn(INBOX_SELECTION, ack_only[field])
                        if legacy:
                            self.assertNotIn(INBOX_SELECTION, current[field])
                        else:
                            self.assertIn(INBOX_SELECTION, current[field])
                            self.assertIn("AgentPeers skipped queueing a wake signal.", current[field])
                            self.assertIn("Acknowledgment is still pending.", current[field])
                            self.assertIn("Task completion requires separate evidence.", current[field])
                            self.assertNotIn("to collect", current[field])
                            self.assertNotIn("can collect", current[field])

                    old = self.legacy_mcp(to, "message_status", id=ident)
                    self.assertEqual(old["wake"]["state"], "queued" if legacy else "failed")
                    self.assertEqual(old["wake"]["detail"], wake["detail"])
                    self.assertIsNone(old["read_at"])
                    wake_count = bridge.db.execute("SELECT count(*) FROM wake_signals").fetchone()[0]
                    again = self.send(fake, body, to=to, ident=ident)
                    self.assertTrue(again["reused_id"])
                    for field in ("wake", "delivery_note", "destination_note"):
                        self.assertEqual(again[field], current[field])

                    ack = (self.legacy_mcp(actor, "acknowledge", id=ident) if legacy else bridge.ack(ident, actor))
                    again = self.send(fake, body, to=to, ident=ident)
                    self.assertTrue(again["reused_id"])
                    self.assertEqual((again["receipt"], again["delivery"]), ("read", "read"))
                    self.assertEqual((again["read_at"], again["read_by"]), (ack["read_at"], actor))
                    self.assertEqual(again["wake"]["id"], wake["id"])
                    for field in ("delivery_note", "destination_note"):
                        self.assertNotIn("Client receipt is unconfirmed.", again[field])
                        self.assertNotIn("still pending", again[field])
                        if legacy:
                            self.assertNotIn(INBOX_SELECTION, again[field])
                        else:
                            self.assertIn(INBOX_SELECTION, again[field])
                            self.assertIn("The recipient has acknowledged it.", again[field])
                            self.assertIn("Task completion requires separate evidence.", again[field])
                    self.assertEqual(bridge.db.execute("SELECT count(*) FROM wake_signals").fetchone()[0], wake_count)
                    self.assertEqual(fake.calls, [self.queue_argv(), self.open_argv()] if legacy else [])

    def test_reserved_exact_followup_checks_the_requested_routes_of_legacy_followers(self):
        follower_name = "other-fixture-name"
        alternate = "codex:" + uuid.UUID(IDENT).hex.upper()
        cases = (
            ("retired name only", "skipped", []),
            ("exact ID after skip decision", "skipped", []),
            ("active name only", "queued", ["queue", "open"]),
            ("retired name and active exact ID", "queued", ["queue", "open"]),
            ("unverified registry", "refused_retirement_unverified", []),
            ("queue timeout", "uncertain", ["queue"]),
        )
        for case, state, operations in cases:
            with self.subTest(case=case), tempfile.TemporaryDirectory() as directory, \
                 patch.dict(os.environ, {"AGENTPEERS_HOME": directory}), Bridge() as bridge, \
                 patch.object(self, "bridge", bridge), ThreadPoolExecutor(max_workers=1) as worker:
                root = Path(directory)
                lead_id, follower_id = str(uuid.uuid4()), str(uuid.uuid4())
                late_id = str(uuid.uuid4()) if case == "exact ID after skip decision" else None
                release_lead = root / f"{lead_id}.release1"
                release_followup = root / f"{lead_id}.release2"
                release_finalizing = root / f"{lead_id}.release-finalizing2"
                retired = [{"retired": NAME, "replacement": None}]
                fake = Fake()
                codex_wake.turn_on(bridge.db, C)
                lead = worker.submit(self.fixture_send, root, lead_id, NAME, named=NAME,
                                     gates="1,2,finalizing2" if late_id else "1,2",
                                     outcome="queue timeout" if state == "uncertain" else "queued")
                try:
                    self.wait_for_fixture_owner(root, lead_id, 1, lead)
                    exact = self.send(fake)
                    self.set_retirement_registry(retired)
                    release_lead.touch()
                    self.wait_for_fixture_owner(root, lead_id, 2, lead)
                    followup = bridge.get(exact["id"])["wake"]
                    self.assertEqual(followup["state"], "queueing")
                    self.assertNotEqual(followup["id"], exact["wake"]["id"])

                    follower = self.fixture_send(root, follower_id, follower_name, legacy=True, named=follower_name)
                    self.assertEqual(follower["requested_to"], follower_name)
                    self.assertEqual((follower["wake"]["id"], follower["wake"]["state"], follower["wake"]["coalesced"]),
                                     (followup["id"], "queueing", True))
                    if case in ("retired name and active exact ID", "unverified registry", "queue timeout"):
                        active = self.send(fake, "joined by an equivalent exact address", to=alternate)
                        self.assertEqual(active["wake"]["id"], followup["id"])
                        self.assertTrue(active["wake"]["coalesced"])
                    self.assertEqual(self.legacy_mcp(C, "acknowledge", id=exact["id"])["receipt"], "read")
                    if case != "active name only":
                        retired.append({"retired": follower_name, "replacement": None})
                    self.set_retirement_registry({} if case == "unverified registry" else retired)
                    self.assertFalse((root / "queue-effects.jsonl").exists())
                    release_followup.touch()
                    if late_id:
                        self.wait_for_fixture_gate(root, lead_id, "finalizing2", lead)
                        late = self.fixture_send(root, late_id, C, legacy=True)
                finally:
                    release_lead.touch()
                    release_followup.touch()
                    release_finalizing.touch()

                self.assertEqual(lead.result(timeout=10)["wake"]["state"], "refused_retired")
                stored = bridge.get(follower_id)
                self.assertEqual((stored["requested_to"], stored["recipient"], stored["read_at"]), (follower_name, C, None))
                self.assertEqual((stored["wake"]["id"], stored["wake"]["state"]), (followup["id"], state))
                self.assertIs(stored["wake"]["detail"]["queue_attempted"], "queue" in operations)
                self.assertIs(stored["wake"]["detail"]["link_attempted"], "open" in operations)
                legacy = self.legacy_mcp(C, "message_status", id=follower_id)
                self.assertEqual(legacy["wake"]["state"], "failed" if state == "skipped" else state)
                if state == "uncertain":
                    retry = self.fixture_send(root, follower_id, follower_name, legacy=True, named=follower_name)
                    self.assertTrue(retry["reused_id"])
                    self.assertEqual(retry["wake"]["state"], "uncertain")
                    later = self.fixture_send(root, str(uuid.uuid4()), C, legacy=True)
                    self.assertEqual((later["wake"]["id"], later["wake"]["state"]), (followup["id"], "uncertain"))
                self.assertIn(follower_id, {row["id"] for row in self.legacy_mcp(C, "inbox", unread=True)})
                self.assertEqual(bridge.ack(follower_id, C)["receipt"], "read")
                self.assertEqual(fake.calls, [])
                effects = root / "queue-effects.jsonl"
                if late_id:
                    self.assertEqual(late["wake"]["state"], "queued")
                    self.assertNotEqual(late["wake"]["id"], followup["id"])
                    self.assertEqual(bridge.get(late_id)["wake"]["id"], late["wake"]["id"])
                    self.assertEqual([json.loads(line) for line in effects.read_text().splitlines()],
                                     [[late_id, "queue"], [late_id, "open"]])
                elif operations:
                    self.assertEqual([json.loads(line) for line in effects.read_text().splitlines()],
                                     [[lead_id, operation] for operation in operations])
                else:
                    self.assertFalse(effects.exists())

    def test_legacy_client_can_collect_and_acknowledge_a_skipped_initial_wake(self):
        fake = Fake()
        codex_wake.turn_on(self.bridge.db, C)
        with self.legacy.Bridge() as old, patch.object(self.legacy.native, "codex_sessions", return_value=[]):
            def collect(_, *, sender):
                self.assertEqual(len(self.bridge.inbox(C, unread=True)), 1)
                return {"app": APP}

            with patch.object(codex_wake, "ownership", side_effect=collect):
                message = self.send(fake)
            self.assertEqual(message["receipt"],
                             "saved unread; not woken: " + codex_wake.COLLECTED)
            receipt = old.get(message["id"])
            self.assertEqual(receipt["wake"]["state"], "failed")
            self.assertEqual(receipt["receipt"], "saved unread; wake failed, not retried")
            self.assertIsNone(receipt["read_at"])
            self.assertEqual([row["id"] for row in old.inbox(C, unread=True)], [message["id"]])
            self.assertEqual(old.ack(message["id"], C)["receipt"], "read")
        self.assertEqual(fake.calls, [])

    def assert_shared_wake(self, current, old, old_first, state, fake, receipt):
        writer, follower = (old, current) if old_first else (current, old)
        queue = self.queue_argv()
        if old_first:
            queue[-1] = codex_wake.LEGACY_WAKE_TEXT
        calls = [queue]
        if state != "uncertain":
            calls.append(self.open_argv())
        with patch.object(codex_wake.subprocess, "run", side_effect=fake):
            first = writer.send(A, C, "first", "test only", expects="ack")
            wake_id = first["wake"]["id"]
            second = follower.send(A, C, "second", "test only", expects="ack")
            # An old sender can also join after the new sender sees a legacy timeout.
            third = old.send(A, C, "third", "test only", expects="ack")
            reused = writer.send(A, C, "first", "test only", expects="ack", ident=first["id"])
        self.assertEqual(fake.calls, calls)
        self.assertTrue(reused["reused_id"])
        self.assertEqual(reused["wake"]["id"], wake_id)
        messages = (first, second, third)
        for index, message in enumerate(messages):
            shown = current.get(message["id"])
            wake = shown["wake"]
            self.assertEqual((wake["id"], wake["state"], wake["coalesced"]), (wake_id, state, index != 0))
            self.assertEqual(shown["receipt"], "saved unread; " + receipt)
            self.assertIsNone(shown["read_at"])
            if state == "link_uncertain":
                self.assertEqual(wake["detail"]["queued_message"], QUEUE_ID)
                self.assertTrue(wake["detail"]["link_attempted"])
                self.assertEqual(old.get(message["id"])["receipt"], "saved unread; wake uncertain, not retried")
        self.assertEqual({msg["id"] for msg in old.inbox(C, unread=True)}, {msg["id"] for msg in messages})
        for message in messages:
            old.ack(message["id"], C)
            self.assertEqual(current.get(message["id"])["receipt"], "read")


@unittest.skipUnless(sys.platform == "darwin", "uses macOS ps and lsof")
class MacOSClaudeOwnership(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        build = tempfile.TemporaryDirectory(prefix="ap-owner-build-")
        cls.addClassCleanup(build.cleanup)
        cls.launcher = Path(build.name) / "launcher"
        source = Path(__file__).with_name("codex_wake_owner_launcher.c")
        subprocess.run(["/usr/bin/cc", "-Wall", "-Wextra", "-Werror", str(source), "-o", str(cls.launcher)],
                       check=True, timeout=30)

    def run_launcher(self, mode, *, outer_alias="claude", inner_alias="claude",
                     executable=".claude-wrapped", opaque_inner=False, shell="/bin/bash"):
        with tempfile.TemporaryDirectory(prefix="ap-owner-", dir="/private/tmp") as folder:
            root = Path(folder)
            claude_home = root / "claude"
            (claude_home / "sessions").mkdir(parents=True)
            codex_home = root / "codex"
            ident = str(uuid.uuid4())
            rollout = codex_home / "sessions" / "2026" / "11" / "29" / f"rollout-test-{ident}.jsonl"
            rollout.parent.mkdir(parents=True)
            rollout.write_text("{}\n")
            outer, inner = str(uuid.uuid4()), str(uuid.uuid4())
            # Execute a disposable Mach-O under a separate name from its argv[0].
            # The probe itself uses the original interpreter.
            claude = root / "bin" / executable
            claude.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(self.launcher, claude)
            env = {"PATH": os.defpath, "HOME": folder, "CLAUDE_CONFIG_DIR": str(claude_home),
                   "CODEX_HOME": str(codex_home), "LC_ALL": "C", "TZ": "UTC", "PYTHONDONTWRITEBYTECODE": "1",
                   "FIXTURE_TARGET": ident}
            inner_executable = claude
            if opaque_inner:
                inner_executable = root / "Cellar/bash/5.3.9/bin/bash"
                inner_executable.parent.mkdir(parents=True)
                shutil.copy(self.launcher, inner_executable)
            if mode == "unrelated":
                env["FIXTURE_DISCOVERY"] = "1"
            result = run_ownership_fixture(mode, launcher=self.launcher, claude=claude,
                                           inner_executable=inner_executable, outer_alias=outer_alias,
                                           inner_alias=inner_alias, shell=shell, outer=outer, inner=inner,
                                           ident=ident, rollout=rollout, env=env)
            return result, "claude:" + outer, "claude:" + inner

    def assert_refused_process(self, result, pid, name=None):
        self.assertEqual(result["state"], "refused_owner", result)
        self.assertIn(f"process {pid} (", result["reason"])
        if name:
            self.assertIn(name + ")", result["reason"])

    def test_identified_claude_bash_sender_may_name_target(self):
        result, outer, _ = self.run_launcher("current")
        self.assertEqual(result["actor"], outer, result)
        self.assertEqual(result["state"], "allowed", result)

    def test_identified_claude_sender_behind_homebrew_bash(self):
        for prefix in (Path("/opt/homebrew"), Path("/usr/local")):
            shell = prefix / "opt/bash/bin/bash"
            if shell.is_file() and shell.resolve().is_relative_to(prefix / "Cellar/bash"):
                break
        else:
            self.skipTest("Homebrew Bash is not installed at a standard prefix")
        result, outer, _ = self.run_launcher("current", outer_alias="fixture-session", shell=str(shell))
        self.assertEqual((result["actor"], result["state"]), (outer, "allowed"), result)

    def test_different_registered_outer_claude_still_blocks(self):
        result, _, inner = self.run_launcher("nested")
        outer_pid, _ = result["claude_pids"]
        self.assertEqual(result["actor"], inner, result)
        self.assert_refused_process(result, outer_pid)

    def test_unverified_inner_claude_cannot_exempt_outer_even_if_only_outer_names_target(self):
        for inner_alias in ("claude", "claude-code", "fixture-session", "/bin/bash"):
            for mode in ("nested-stale", "nested-absent", "nested-missing_start"):
                with self.subTest(mode=mode, inner_alias=inner_alias):
                    result, _, _ = self.run_launcher(mode, inner_alias=inner_alias)
                    outer_pid, _ = result["claude_pids"]
                    self.assertEqual(Path(result["claude_commands"][1]).name, Path(inner_alias).name)
                    self.assertIsNone(result["actor"], result)
                    self.assert_refused_process(result, outer_pid, "/.claude-wrapped")

    def test_verified_claude_sender_may_use_an_alternate_launcher(self):
        for executable in ("claude", ".claude-wrapped", "share/claude/versions/2.1.292"):
            with self.subTest(executable=executable):
                result, outer, _ = self.run_launcher("current", outer_alias="fixture-session", executable=executable)
                self.assertEqual(result["claude_commands"], ["/fixture/fixture-session"])
                self.assertEqual(result["actor"], outer, result)
                self.assertEqual(result["state"], "allowed", result)

    def test_unknown_inner_executable_cannot_exempt_outer(self):
        alias = "/opt/homebrew/Cellar/bash/5.3.9/bin/bash"
        result, _, _ = self.run_launcher("nested-absent", inner_alias=alias, opaque_inner=True)
        self.assertEqual(result["claude_commands"][1], alias)
        self.assertIsNone(result["actor"], result)
        self.assert_refused_process(result, result["claude_pids"][0], "/.claude-wrapped")

    def test_unregistered_claude_cannot_get_the_shell_exemption(self):
        result, _, _ = self.run_launcher("absent", outer_alias="/bin/bash")
        self.assertEqual(result["claude_commands"], ["/bin/bash"])
        self.assertIsNone(result["actor"], result)
        self.assert_refused_process(result, result["claude_pids"][0], "/.claude-wrapped")

    def test_missing_absent_or_stale_registration_cannot_prove_sender(self):
        for mode in ("missing_start", "absent", "stale"):
            with self.subTest(mode=mode):
                result, _, _ = self.run_launcher(mode)
                self.assertIsNone(result["actor"], result)
                self.assert_refused_process(result, result["claude_pids"][0])

    def test_unrelated_legacy_registration_preserves_discovery_and_healthy_sender(self):
        result, sender, legacy = self.run_launcher("unrelated")
        self.assertEqual(result["actor"], sender, result)
        self.assertEqual(result["state"], "allowed", result)
        names = result["names"]
        self.assertEqual(names["fixture-sender"], sender)
        self.assertEqual(names["fixture-legacy"], legacy)
        self.assertTrue(names["fixture-codex"].startswith("codex:"), names)
        self.assertEqual(result["cli"]["errors"], [])
        self.assertEqual({row["id"] for row in result["cli"]["sessions"]}, {sender, legacy})
        listed = result["mcp"]
        self.assertEqual(listed["errors"], [])
        self.assertEqual(listed["discovery_status"], "complete")
        self.assertEqual({row["id"] for row in listed["sessions"]}, set(names.values()))

    def test_identified_claude_holding_rollout_still_blocks(self):
        result, outer, _ = self.run_launcher("holder")
        self.assertEqual(result["actor"], outer, result)
        self.assert_refused_process(result, result["claude_pids"][0])

    def test_competing_process_naming_target_still_blocks(self):
        result, outer, _ = self.run_launcher("competitor")
        self.assertEqual(result["actor"], outer, result)
        self.assert_refused_process(result, result["competitor"])


class Ownership(Base):
    """Only the desktop app (or nothing) may hold the chat; anything else or any doubt refuses."""

    def setUp(self):
        super().setUp()
        self.patches[-1].stop()
        self.patches.pop()
        self.codex = tempfile.TemporaryDirectory()
        self.rollout = Path(self.codex.name, "sessions", "2026", "11", "20", "rollout-2026-11-20T00-00-00-" + IDENT + ".jsonl")
        self.rollout.parent.mkdir(parents=True)
        self.rollout.write_text("{}\n")
        self.more = [patch.dict(os.environ, {"CODEX_HOME": self.codex.name}),
                     patch.object(native, "codex_desktop_app", return_value={"path": APP, "version": "26.1117.31558"}),
                     patch.object(codex_wake.os, "getpid", return_value=100)]
        for item in self.more:
            item.start()
        # pid -> (parent, executable). 300-302 is the app's own chain, as observed on a test machine.
        self.table = {300: (301, APP + "/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"),
                      301: (302, APP + "/Contents/Frameworks/Codex Framework.framework/Helpers/Codex (Aperitif).app/Contents/MacOS/Codex (Aperitif)"),
                      302: (1, APP + "/Contents/MacOS/ChatGPT"),
                      400: (401, "/opt/homebrew/bin/codex"), 401: (402, "/bin/zsh"), 402: (1, "/Applications/Ghostty.app/Contents/MacOS/ghostty"),
                      500: (401, APP + "/Contents/Resources/codex-cli/bin/codex")}
        lookup = patch.object(native, "process", side_effect=self.table.get)
        lookup.start()
        self.more.append(lookup)
        self.holders, self.lsof, self.listing = ["300"], None, ["1 0 /sbin/launchd"]

    def tearDown(self):
        for item in self.more:
            item.stop()
        self.codex.cleanup()
        super().tearDown()

    def run_fake(self, argv, **kwargs):
        if argv[0] == "/usr/sbin/lsof":
            self.assertEqual(argv, ["/usr/sbin/lsof", "-t", "--", str(self.rollout)])
            if isinstance(self.lsof, Exception):
                raise self.lsof
            code, out, err = self.lsof or ((0, "\n".join(self.holders) + "\n", "") if self.holders else (1, "", ""))
            return subprocess.CompletedProcess(argv, code, out, err)
        if argv == ["/bin/ps", "-axww", "-o", "pid=,ppid=,command="]:
            return subprocess.CompletedProcess(argv, 0, "\n".join(self.listing) + "\n", "")
        raise AssertionError("unexpected command " + repr(argv))

    def check(self, sender=A):
        with patch.object(codex_wake.subprocess, "run", side_effect=self.run_fake):
            return codex_wake.ownership(IDENT, sender=sender)

    def refused(self, state, text, *, sender=A):
        with self.assertRaises(codex_wake.NotWoken) as caught:
            self.check(sender)
        self.assertEqual(caught.exception.state, state)
        self.assertIn(text, str(caught.exception))

    def test_the_apps_own_server_or_no_holder_is_allowed(self):
        self.assertEqual(self.check()["rollout_held_by_app"], [300])
        self.holders = []
        self.assertEqual(self.check()["rollout_held_by_app"], [])

    def test_a_terminal_or_embedded_server_is_refused(self):
        self.holders = ["300", "400"]
        self.refused("refused_owner", "/opt/homebrew/bin/codex")
        self.holders = ["500"]  # The app's bundled CLI, started from a terminal.
        self.refused("refused_owner", "outside the desktop app")
        self.holders = []
        self.listing.append("400 401 codex resume " + IDENT)  # Named but not yet holding the file.
        self.refused("refused_owner", "process 400")

    def sender_shell(self, parent=101, recipient=C):
        command = "agentpeers send --to " + recipient + " --scope fixture --message fixture"
        self.listing.extend([f"100 {parent} " + command, "101 1 /bin/zsh -c " + command])
        self.table[101] = (1, "/bin/zsh")
        # The listing sees the parent link, but a separate lookup of PID 100 fails.
        self.holders = []
        return command

    def sender_with_forked_shell(self, recipient=C):
        self.sender_shell(recipient=recipient)
        wrapper = self.listing[-1].split(None, 2)[2]
        self.listing[-1] = "101 90 " + wrapper
        self.listing.extend(["90 1 /fixture/claude", "102 101 " + wrapper])
        self.table.update({101: (90, "/bin/zsh"), 102: (101, "/bin/zsh")})
        return wrapper

    def send_with_process_checks(self, recipient=C):
        codex_wake.turn_on(self.bridge.db, C, None)
        fake = Fake()

        def run(argv, **kwargs):
            if argv[0] in ("/usr/sbin/lsof", "/bin/ps"):
                return self.run_fake(argv, **kwargs)
            return fake(argv, **kwargs)

        return self.send(run, to=recipient), fake.calls

    def test_sender_shell_from_the_same_listing_can_queue_a_wake(self):
        self.sender_shell()
        message, calls = self.send_with_process_checks()
        self.assertEqual(message["wake"]["state"], "queued", message["wake"])
        self.assertEqual(calls, [self.queue_argv(), self.open_argv()])

    def claude_sender(self):
        self.sender_with_forked_shell()
        self.listing[-2] = "90 1 /fixture/claude --name wake-probe-" + IDENT
        self.table[90] = (1, "/fixture/claude")
        native.claude_sessions.return_value = [{"pid": 90, "id": A}]

    def test_identified_claude_sender_naming_the_chat_can_queue_a_wake(self):
        self.claude_sender()
        self.holders = ["300"]
        message, calls = self.send_with_process_checks()
        self.assertEqual(message["wake"]["state"], "queued", message["wake"])
        self.assertEqual(message["wake"]["detail"]["owner"]["rollout_held_by_app"], [300])
        self.assertEqual(calls, [self.queue_argv(), self.open_argv()])

    def test_identified_claude_sender_that_holds_the_rollout_stops_the_wake(self):
        self.claude_sender()
        self.holders = ["90"]
        message, calls = self.send_with_process_checks()
        self.assertEqual(message["wake"]["state"], "refused_owner", message["wake"])
        self.assertIn("process 90 (/fixture/claude)", message["wake"]["detail"]["reason"])
        self.assertEqual(calls, [])

    def test_naming_claude_ancestor_requires_registration_and_matching_parent(self):
        self.claude_sender()
        with patch.object(native, "claude_sessions", return_value=[]):
            self.refused("refused_owner", "process 90 (/fixture/claude)")
        with patch.object(native, "claude_sessions", side_effect=native.Unavailable("registry unreadable")):
            self.refused("refused_owner", "process 90 (/fixture/claude)")
        with patch.dict(self.table, {90: (2, "/fixture/claude")}):
            self.refused("refused_owner", "process 90 (/fixture/claude)")
        with patch.dict(self.table, {90: (1, "/fixture/codex")}):
            self.refused("refused_owner", "process 90 (/fixture/codex)")

    def test_another_registered_claude_naming_the_chat_is_refused(self):
        self.claude_sender()
        self.listing.append("91 1 /fixture/claude --name wake-probe-" + IDENT)
        self.table[91] = (1, "/fixture/claude")
        native.claude_sessions.return_value.append({"pid": 91, "id": "claude:" + str(uuid.uuid4())})
        self.refused("refused_owner", "process 91 (/fixture/claude)")

    def test_claude_ancestor_must_match_the_wake_sender(self):
        self.claude_sender()
        for sender in ("claude:" + str(uuid.uuid4()), OTHER):
            with self.subTest(sender=sender):
                self.refused("refused_owner", "process 90 (/fixture/claude)", sender=sender)

    def test_outer_claude_matching_sender_cannot_override_nearer_registration(self):
        self.claude_sender()
        self.listing[-2] = "90 91 /fixture/claude --name wake-probe-" + IDENT
        self.listing.append("91 1 /fixture/claude --name wake-probe-" + IDENT)
        self.table[90] = (91, "/fixture/claude")
        self.table[91] = (1, "/fixture/claude")
        native.claude_sessions.return_value.append({"pid": 91, "id": "claude:" + str(uuid.uuid4())})
        self.refused("refused_owner", "process 91 (/fixture/claude)")
        self.refused("refused_owner", "process 90 (/fixture/claude)",
                     sender=native.claude_sessions.return_value[-1]["id"])

    def test_unreadable_intermediate_process_cannot_exempt_outer_claude(self):
        self.claude_sender()
        self.listing[2] = self.listing[2].replace("101 90 ", "101 89 ", 1)
        self.listing.append("89 90 /fixture/launcher")
        self.table[101] = (89, "/bin/zsh")
        self.refused("refused_owner", "process 90 (/fixture/claude)")

    def test_registration_conflicting_with_shell_identity_cannot_exempt_outer_claude(self):
        self.claude_sender()
        native.claude_sessions.return_value.append({"pid": 101, "id": "claude:" + str(uuid.uuid4())})
        self.refused("refused_owner", "process 90 (/fixture/claude)")

    def test_forked_sender_shell_with_inherited_command_can_queue_a_wake(self):
        self.sender_with_forked_shell()
        self.holders = ["300"]
        message, calls = self.send_with_process_checks()
        self.assertEqual(message["wake"]["state"], "queued", message["wake"])
        self.assertEqual(message["wake"]["detail"]["owner"]["rollout_held_by_app"], [300])
        self.assertEqual(calls, [self.queue_argv(), self.open_argv()])

    def test_forked_homebrew_bash_requires_matching_parent_and_executable(self):
        self.sender_with_forked_shell()
        bash = "/usr/local/Cellar/bash/5.3.9_1/bin/bash"
        self.table.update({101: (90, bash), 102: (101, bash)})
        self.assertEqual(self.check()["app_processes"], [])
        with patch.dict(self.table, {102: (101, "/usr/local/Cellar/bash/5.3.9/bin/bash")}):
            self.refused("refused_owner", "process 102")
        with patch.dict(self.table, {102: (90, bash)}):
            self.refused("refused_owner", "process 102")

    def test_forked_sender_shell_with_alternate_spelling_can_queue_a_wake(self):
        recipient = "codex:urn:uuid:" + IDENT.upper()
        wrapper = self.sender_with_forked_shell(recipient=recipient)
        message, calls = self.send_with_process_checks(recipient=recipient)
        self.assertEqual(message["wake"]["state"], "queued", message["wake"])
        self.assertEqual(calls, [self.queue_argv(), self.open_argv()])
        self.listing[-1] = "102 101 " + wrapper.replace(recipient, C)
        self.refused("refused_owner", "process 102 (/bin/zsh)")

    def test_forked_sender_shell_that_holds_the_rollout_is_refused(self):
        self.sender_with_forked_shell()
        self.holders = ["102"]
        self.refused("refused_owner", "process 102 (/bin/zsh)")

    def test_another_shell_under_the_wrapper_with_a_different_command_is_refused(self):
        self.sender_with_forked_shell()
        self.listing[-1] = "102 101 /bin/zsh -c codex resume " + IDENT
        self.refused("refused_owner", "process 102 (/bin/zsh)")

    def test_identical_shell_command_in_another_claude_branch_is_refused(self):
        wrapper = self.sender_with_forked_shell()
        self.listing[-1] = "102 90 " + wrapper
        self.table[102] = (90, "/bin/zsh")
        self.refused("refused_owner", "process 102 (/bin/zsh)")

    def test_competing_codex_process_under_sender_wrapper_is_refused(self):
        self.sender_with_forked_shell()
        self.listing[-1] = "102 101 /opt/homebrew/bin/codex resume " + uuid.UUID(IDENT).hex.upper()
        self.table[102] = (101, "/opt/homebrew/bin/codex")
        self.refused("refused_owner", "process 102 (/opt/homebrew/bin/codex)")

    def test_competing_codex_uuid_spellings_are_refused_before_queue(self):
        self.sender_with_forked_shell()
        ident = uuid.UUID(IDENT)
        self.listing.append("")
        for argument in (IDENT, IDENT.upper(), ident.hex, ident.hex.upper(), ident.urn,
                         '"urn:uuid:' + IDENT.upper() + '"', "URN:UUID:" + IDENT.upper(),
                         "urn:uuid:" + ident.hex):
            with self.subTest(argument=argument):
                self.listing[-1] = "400 401 /opt/homebrew/bin/codex resume " + argument
                message, calls = self.send_with_process_checks()
                self.bridge.inbox(C, unread=True)
                self.assertEqual(message["wake"]["state"], "refused_owner", message["wake"])
                self.assertIn("process 400", message["wake"]["detail"]["reason"])
                self.assertEqual(calls, [])

    def test_unrelated_uuid_and_embedded_partial_matches_are_ignored(self):
        self.sender_with_forked_shell()
        ident = uuid.UUID(IDENT)
        other = uuid.UUID(int=ident.int ^ 1)
        self.listing.extend([
            "400 401 /opt/homebrew/bin/codex resume " + other.urn.upper(),
            "401 402 /bin/zsh prefix" + IDENT + "suffix 0" + ident.hex + " " + ident.hex + "0",
        ])
        message, calls = self.send_with_process_checks()
        self.assertEqual(message["wake"]["state"], "queued", message["wake"])
        self.assertEqual(calls, [self.queue_argv(), self.open_argv()])
        self.holders = ["400"]
        self.refused("refused_owner", "process 400")

    def test_forked_shell_requires_verified_executable_and_parent_links(self):
        self.sender_with_forked_shell()
        for pid, info in (
            (102, (90, "/bin/zsh")),
            (102, (101, "/opt/homebrew/bin/codex")),
            (101, (1, "/bin/zsh")),
        ):
            with self.subTest(pid=pid, info=info), patch.dict(self.table, {pid: info}):
                self.refused("refused_owner", f"process {pid}")

    def test_forked_shell_that_cannot_be_verified_is_uncertain(self):
        self.sender_with_forked_shell()
        del self.table[102]
        self.refused("refused_uncertain", "could not trace process 102")

    def test_sender_shell_that_holds_the_rollout_is_refused(self):
        self.sender_shell()
        self.holders = ["101"]
        self.refused("refused_owner", "process 101 (/bin/zsh)")

    def test_codex_ancestor_naming_the_chat_without_a_handle_is_refused(self):
        self.sender_shell()
        self.listing[-1] = "101 1 /opt/homebrew/bin/codex resume " + IDENT
        self.table[101] = (1, "/opt/homebrew/bin/codex")
        self.refused("refused_owner", "process 101 (/opt/homebrew/bin/codex)")

    def test_sender_shell_with_changed_parent_is_refused(self):
        self.sender_shell()
        self.table[101] = (401, "/bin/zsh")
        self.refused("refused_owner", "process 101 (/bin/zsh)")

    def test_unrelated_shell_with_identical_send_command_is_refused(self):
        command = self.sender_shell()
        self.listing.append("401 402 /bin/zsh -c " + command)
        self.refused("refused_owner", "process 401 (/bin/zsh)")

    def test_shell_with_missing_ancestry_link_is_refused(self):
        self.sender_shell(parent=102)
        self.refused("refused_owner", "process 101 (/bin/zsh)")

    def test_untraceable_process_naming_the_chat_is_uncertain(self):
        self.sender_shell()
        self.listing.append("999 1 codex resume " + uuid.UUID(IDENT).hex)
        self.refused("refused_uncertain", "could not trace process 999")

    def test_ambiguous_process_list_refuses(self):
        self.sender_shell()
        for row, reason in (("100 ? python3", "unreadable row"),
                            ("100 102 python3", "repeated process id")):
            with self.subTest(row=row):
                self.listing.append(row)
                self.refused("refused_uncertain", reason)
                self.listing.pop()

    def test_cyclic_sender_ancestry_is_uncertain(self):
        self.sender_shell(parent=100)
        self.refused("refused_uncertain", "process ancestry contains a cycle")

    def test_doubt_refuses(self):
        self.holders = ["999"]  # Cannot be traced.
        self.refused("refused_uncertain", "could not trace")
        self.holders, self.lsof = ["300"], (1, "", "lsof: WARNING: can't stat()")
        self.refused("refused_uncertain", "no clear answer")
        self.lsof = subprocess.TimeoutExpired("lsof", 15)
        self.refused("refused_uncertain", "could not list")
        self.lsof = None
        self.table[302] = (77, APP + "/Contents/MacOS/ChatGPT")  # App main not started by launchd.
        self.refused("refused_owner", "outside the desktop app")

    def test_missing_duplicate_or_archived_chat_refuses(self):
        self.rollout.unlink()
        self.refused("refused_uncertain", "found 0 rollout files")
        self.rollout.write_text("{}\n")
        twin = self.rollout.parent / ("rollout-2026-11-20T00-00-01-" + IDENT + ".jsonl")
        twin.write_text("{}\n")
        self.refused("refused_uncertain", "found 2 rollout files")
        twin.unlink()
        archived = Path(self.codex.name, "archived_sessions", "rollout-x-" + IDENT + ".jsonl")
        archived.parent.mkdir()
        archived.write_text("{}\n")
        self.refused("refused_uncertain", "archived")

    def test_every_refusal_comes_before_the_queue(self):
        codex_wake.turn_on(self.bridge.db, C, None)
        for state, receipt in (("refused_owner", "not woken: a separate process owns this chat"),
                               ("refused_uncertain", "not woken: who owns this chat could not be verified")):
            fake = Fake()
            with patch.object(codex_wake, "ownership", side_effect=codex_wake.NotWoken(state, "fixture")):
                message = self.send(fake)
            self.assertEqual(fake.calls, [])  # Nothing queued, no link.
            self.assertEqual(message["receipt"], "saved unread; " + receipt)
            self.assertFalse(message["wake"]["detail"]["queue_attempted"])
            self.assertNotIn("wake queued", message["delivery_note"])

    def test_no_check_after_the_queue_can_claim_to_protect_the_chat(self):
        """The queued signal may run at once (the app consumes it before any link), so ownership is checked
        exactly once, before the queue, and nothing sits between the queue and the link."""
        codex_wake.turn_on(self.bridge.db, C, None)
        events, fake = [], Fake()

        def owner(ident, *, sender):
            events.append("ownership")
            if len(events) > 1:  # A separate owner appears once the signal is queued.
                raise codex_wake.NotWoken("refused_owner", "late terminal")
            return {"app": APP}

        def run(argv, **kwargs):
            events.append(argv[1] if argv[0] == "/fixture/codex" else argv[0])
            return fake(argv, **kwargs)

        with patch.object(codex_wake, "ownership", side_effect=owner), \
             patch.object(codex_wake.subprocess, "run", side_effect=run):
            message = self.bridge.send(A, C, "fixture body", "test only", expects="ack")
        self.assertEqual(events, ["ownership", "queue", "/usr/bin/open"])
        self.assertEqual(fake.calls, [self.queue_argv(), self.open_argv()])
        self.assertEqual(message["wake"]["state"], "queued")
        detail = message["wake"]["detail"]
        self.assertLessEqual(detail["owner_checked_at"], detail["queue_returned_at"])
        self.assertNotIn("owner_before_link", detail)
        self.assertNotIn("blocked_after_queue", codex_wake.RECEIPTS)
        source = Path(codex_wake.__file__).read_text()
        body = source[source.index("def run_wake"):source.index("def after_unavailable")]
        self.assertEqual(body.count("ownership("), 1)
        self.assertLess(body.index("ownership("), body.index('"queue", "--thread"'))


class Concurrency(Base):
    def setUp(self):
        super().setUp()
        codex_wake.turn_on(self.bridge.db, C, None)

    def send_with_pending_initial_wake(self, fake, during_ownership):
        entered, resume = threading.Event(), threading.Event()
        message_id = str(uuid.uuid4())

        def owner(ident, *, sender):
            if not entered.is_set():
                entered.set()
                if not resume.wait(10):
                    raise AssertionError("pending initial wake fixture did not resume")
            return {"app": APP}

        def send():
            with Bridge() as bridge:
                return bridge.send(A, C, "first exact send", "test only", expects="ack", ident=message_id)

        with patch.object(codex_wake, "ownership", side_effect=owner), \
             patch.object(codex_wake.subprocess, "run", side_effect=fake), \
             ThreadPoolExecutor(max_workers=1) as worker:
            pending = worker.submit(send)
            try:
                self.assertTrue(entered.wait(5))
                self.assertEqual(self.bridge.get(message_id)["wake"]["state"], "queueing")
                self.assertEqual(fake.calls, [])
                during_ownership(message_id)
            finally:
                resume.set()
            return pending.result(timeout=10)

    def assert_initial_wake_receipt(self, message, reason, *, acknowledged=False, collected=False):
        wake = message["wake"]
        self.assertEqual(wake["state"], "initial_skipped")
        self.assertEqual(wake["detail"]["reason"], reason)
        self.assertFalse(wake["detail"]["queue_attempted"])
        self.assertFalse(wake["detail"]["link_attempted"])
        stored = self.bridge.db.execute("SELECT state FROM wake_signals WHERE id=?", (wake["id"],)).fetchone()
        self.assertEqual(stored["state"], "failed")
        self.assertEqual(message["read_at"] is not None, acknowledged)
        self.assertTrue(message["mailbox_available"])
        if acknowledged:
            self.assertEqual(message["receipt"], "read")
            self.assertEqual(message["delivery"], "read")
        else:
            expected = "saved unread; not woken: " + reason
            self.assertEqual(wake["receipt"], expected)
            self.assertEqual(message["receipt"], expected)
            self.assertEqual(message["delivery"], "unavailable")
            if collected:
                self.assertIn(INBOX_SELECTION, message["delivery_note"])
            else:
                self.assertTrue(message["delivery_note"].startswith(
                    "Saved unread; not woken: " + reason + ". Not delivered."))
            self.assertIn("Do not resend", message["delivery_note"])

    def assert_initial_wake_stops(self, change, reason, *, acknowledged=False, collected=False):
        fake = Fake()
        message = self.send_with_pending_initial_wake(fake, change)
        self.assertEqual(fake.calls, [])
        self.assert_initial_wake_receipt(message, reason, acknowledged=acknowledged, collected=collected)

        codex_wake.turn_on(self.bridge.db, C)
        reused = self.send(fake, "first exact send", ident=message["id"])
        self.assertTrue(reused["reused_id"])
        self.assertEqual(reused["wake"], message["wake"])
        self.assertEqual(fake.calls, [])
        return message

    def test_initial_wake_stops_after_inbox_collection(self):
        def collect(message_id):
            self.assertIn(message_id, {row["id"] for row in self.bridge.inbox(C, unread=True)})

        message = self.assert_initial_wake_stops(collect, codex_wake.COLLECTED, collected=True)
        wake = message["wake"]
        old_detail = {**wake["detail"], "reason": "the recipient collected its inbox before queueing"}
        self.bridge.db.execute("UPDATE wake_signals SET detail=? WHERE id=?", (json.dumps(old_detail), wake["id"]))
        self.assertEqual(self.bridge.get(message["id"])["wake"], wake)

    def test_handoff_collection_during_reservation_preserves_uncollected_exact_work(self):
        foreign = "claude:" + OTHER.split(":", 1)[1]
        replacement = {"id": OTHER, "runtime": "codex", "name_address": NAME, "surface": "shared-server"}
        for exact_follower in (False, True):
            with self.subTest(exact_follower=exact_follower), tempfile.TemporaryDirectory() as root, \
                 patch.dict(os.environ, {"AGENTPEERS_HOME": root}), Bridge() as bridge, \
                 patch.object(self, "bridge", bridge):
                codex_wake.turn_on(bridge.db, C)
                fake = Fake()
                own = self.send(fake, "replacement's exact message", to=OTHER)
                followers = []

                def collect():
                    named = bridge.db.execute("SELECT message_id,wake_id FROM message_wakes").fetchone()
                    if exact_follower:
                        pinned = self.send(fake, "former holder's exact message")
                        self.assertTrue(pinned["wake"]["coalesced"])
                        self.assertEqual(pinned["wake"]["id"], named["wake_id"])
                        followers.append(pinned["id"])
                    with patch.object(native, "codex_sessions", return_value=[replacement]), Bridge() as reader:
                        self.assertEqual(reader.inbox(foreign, unread=True), [])
                        self.assertEqual({row["id"] for row in reader.inbox(OTHER, unread=True)},
                                         {named["message_id"], own["id"]})
                        if exact_follower:
                            with self.assertRaisesRegex(ValueError, "only the addressed session"):
                                reader.ack(followers[0], OTHER)
                    self.assertEqual(fake.calls, [])

                sent = self.send_with_pending_named_wake(fake, collect)
                if exact_follower:
                    self.assertEqual(sent["wake"]["state"], "queued")
                    follower = bridge.get(followers[0])
                    self.assertEqual(follower["wake"]["id"], sent["wake"]["id"])
                    self.assertIsNone(follower["read_at"])
                    self.assertEqual(fake.calls, [self.queue_argv(), self.open_argv()])
                else:
                    self.assert_initial_wake_receipt(sent, codex_wake.COLLECTED, collected=True)
                    self.assertEqual(fake.calls, [])
                selected = bridge.db.execute("SELECT message_id FROM inbox_collections")
                self.assertEqual({row[0] for row in selected}, {sent["id"], own["id"]})

    def test_retirement_preserves_handoff_collection_in_sender_notes(self):
        replacement = {"id": OTHER, "runtime": "codex", "name_address": NAME, "surface": "shared-server"}
        cases = (
            ("name only", [{"retired": NAME, "replacement": None}], True, False, "refused_retired"),
            ("name with exact work", [{"retired": NAME, "replacement": None}], True, True, "refused_retired"),
            ("chat", [{"retired": C, "replacement": None}], True, False, "refused_retired"),
            ("unverified roster", {}, True, False, "refused_retirement_unverified"),
            ("no collection", [{"retired": NAME, "replacement": None}], False, False, "refused_retired"),
        )
        for case, roster, collect, exact_follower, state in cases:
            with self.subTest(case=case), tempfile.TemporaryDirectory() as root, \
                 patch.dict(os.environ, {"AGENTPEERS_HOME": root}), Bridge() as bridge, \
                 patch.object(self, "bridge", bridge):
                codex_wake.turn_on(bridge.db, C)
                fake, followers = Fake(), []

                def collect_and_retire():
                    named = bridge.db.execute("SELECT message_id,wake_id FROM message_wakes").fetchone()
                    if exact_follower:
                        follower = self.send(fake, "exact work for the former holder")
                        self.assertTrue(follower["wake"]["coalesced"])
                        self.assertEqual(follower["wake"]["id"], named["wake_id"])
                        followers.append(follower["id"])
                    if collect:
                        with patch.object(native, "codex_sessions", return_value=[replacement]), Bridge() as reader:
                            self.assertEqual([row["id"] for row in reader.inbox(OTHER, unread=True)],
                                             [named["message_id"]])
                    self.set_retirement_registry(roster)

                sent = self.send_with_pending_named_wake(fake, collect_and_retire)
                self.assertEqual(sent["wake"]["state"], state)
                self.assertFalse(sent["wake"]["detail"]["queue_attempted"])
                self.assertFalse(sent["wake"]["detail"]["link_attempted"])
                self.assertIsNone(sent["read_at"])
                retry = self.send(fake, "first named send", to=NAME, ident=sent["id"])
                self.assertTrue(retry["reused_id"])
                for receipt in (sent, bridge.get(sent["id"]), retry):
                    self.assertEqual(receipt["wake"], sent["wake"])
                    for field in ("delivery_note", "destination_note"):
                        if collect:
                            self.assertIn("inbox check selected this message for its response", receipt[field])
                            self.assertIn("Client receipt is unconfirmed", receipt[field])
                            self.assertIn("Acknowledgment is still pending.", receipt[field])
                            self.assertNotIn("to collect", receipt[field])
                            self.assertNotIn("can collect", receipt[field])
                        else:
                            self.assertNotIn("collected the message", receipt[field])
                if exact_follower:
                    follower = bridge.get(followers[0])
                    self.assertNotEqual(follower["wake"]["id"], sent["wake"]["id"])
                    self.assertEqual(follower["wake"]["state"], "queued")
                    self.assertNotIn("collected the message", follower["delivery_note"])
                self.assertEqual(fake.calls, [self.queue_argv(), self.open_argv()] if exact_follower else [])

    def test_initial_wake_stops_after_acknowledgment(self):
        def acknowledge(message_id):
            self.assertIsNotNone(self.bridge.ack(message_id, C)["read_at"])

        self.assert_initial_wake_stops(acknowledge, "no unread messages remained for this wake", acknowledged=True)

    def test_initial_wake_stops_after_chat_opt_out(self):
        fake, followers = Fake(), []

        def opt_out(_):
            followers.append(self.send(fake, "shares the initial wake"))
            codex_wake.turn_off(self.bridge.db, C, C)

        reason = "wake was turned off before queueing"
        first = self.assert_initial_wake_stops(opt_out, reason)
        follower = self.bridge.get(followers[0]["id"])
        self.assertEqual(follower["wake"]["id"], first["wake"]["id"])
        self.assertTrue(follower["wake"]["coalesced"])
        self.assert_initial_wake_receipt(follower, reason)
        self.assertIn("The shared wake was skipped because " + reason, follower["wake"]["note"])
        self.assertEqual(fake.calls, [])

    def test_initial_wake_stops_after_global_opt_out(self):
        self.assert_initial_wake_stops(lambda _: codex_wake.turn_off(self.bridge.db, everything=True),
                                       "wake was turned off before queueing")

    def test_earlier_initial_skip_receipt_uses_its_recorded_reason(self):
        cases = (("Wake was turned off before queueing.", "wake was turned off before queueing"),
                 ("The reserved wake is no longer eligible.", "the reserved wake was no longer eligible"))
        for stored, expected in cases:
            with self.subTest(reason=stored):
                detail = {"reason": stored, "queue_attempted": False, "link_attempted": False, "owner": {"app": APP}}
                with patch.object(codex_wake, "run_wake", return_value=("failed", detail)):
                    message = self.send(Fake())
                self.assertEqual(message["wake"]["state"], "initial_skipped")
                self.assertEqual(message["receipt"], "saved unread; not woken: " + expected)
                self.assertIn("not woken: " + expected, message["delivery_note"])

    def test_new_wake_supersedes_initial_wake_during_ownership(self):
        fake, newer = Fake(), []

        def collect_and_send(message_id):
            self.assertIn(message_id, {row["id"] for row in self.bridge.inbox(C, unread=True)})
            newer.append(self.send(fake, "new wake after collection"))
            self.assertEqual(newer[0]["wake"]["state"], "queued")

        older = self.send_with_pending_initial_wake(fake, collect_and_send)
        self.assertNotEqual(older["wake"]["id"], newer[0]["wake"]["id"])
        reason = "a newer wake reservation superseded it"
        self.assert_initial_wake_receipt(older, reason, collected=True)
        reused = self.send(fake, "first exact send", ident=older["id"])
        self.assertTrue(reused["reused_id"])
        self.assert_initial_wake_receipt(reused, reason, collected=True)
        self.assertEqual(self.bridge.get(newer[0]["id"])["wake"], newer[0]["wake"])
        self.assertEqual(fake.calls, [self.queue_argv(), self.open_argv()])

    def test_initial_wake_remains_eligible_with_an_unread_coalesced_message(self):
        fake, coalesced = Fake(), []

        def send_and_acknowledge(message_id):
            coalesced.append(self.send(fake, "shares the first wake"))
            self.assertTrue(coalesced[0]["wake"]["coalesced"])
            self.assertEqual(coalesced[0]["wake"]["state"], "queueing")
            self.bridge.ack(message_id, C)

        initial = self.send_with_pending_initial_wake(fake, send_and_acknowledge)
        remaining = self.bridge.get(coalesced[0]["id"])
        self.assertEqual(fake.calls, [self.queue_argv(), self.open_argv()])
        self.assertEqual(initial["wake"]["state"], "queued")
        self.assertEqual(initial["wake"]["id"], remaining["wake"]["id"])
        self.assertEqual(remaining["wake"]["state"], "queued")
        self.assertIsNone(remaining["read_at"])

    def test_exact_sends_share_pending_name_wake_unless_only_the_name_retires(self):
        cases = (
            ("active", Fake(), "queued", "queued", 2),
            ("name retires", Fake(), "refused_retired", "queued", 2),
            ("chat retires", Fake(), "refused_retired", "refused_retired", 0),
            ("registry unverified", Fake(), "refused_retirement_unverified", "refused_retirement_unverified", 0),
            ("queue timeout", Fake(queue_error=subprocess.TimeoutExpired(self.queue_argv(), 20)),
             "uncertain", "uncertain", 1),
            ("link timeout", Fake(open_error=subprocess.TimeoutExpired(self.open_argv(), 10)),
             "link_uncertain", "link_uncertain", 2),
            ("link failure", Fake(opened=1), "link_failed", "link_failed", 2),
        )
        alternate = "codex:" + IDENT.replace("-", "").upper()
        for case, fake, named_state, exact_state, commands in cases:
            with self.subTest(case=case):
                self.set_retirement_registry([])
                self.bridge.inbox(C, unread=True)
                followers = []

                def during_ownership():
                    followers.append(self.send(fake, "second named send", to=NAME))
                    if case == "name retires":
                        self.set_retirement_registry([{"retired": NAME, "replacement": OTHER}])
                    followers.extend(self.send(fake, "exact send", to=address) for address in (C, alternate))
                    self.assertEqual(fake.calls, [])
                    self.assertTrue(all(row["wake"]["state"] == "queueing" and row["wake"]["coalesced"]
                                        for row in followers))
                    if case == "chat retires":
                        self.set_retirement_registry([{"retired": C, "replacement": OTHER}])
                    elif case == "registry unverified":
                        self.set_retirement_registry({})

                named = self.send_with_pending_named_wake(fake, during_ownership)["wake"]
                self.assertEqual(named["state"], named_state)
                self.assertEqual(named["detail"]["queue_attempted"], commands > 0 and case != "name retires")
                self.assertTrue(all(row["wake"]["id"] == named["id"] for row in followers))
                named_follower, first, second = [self.bridge.get(row["id"])["wake"] for row in followers]
                self.assertEqual((named_follower["id"], named_follower["state"]), (named["id"], named_state))
                self.assertEqual(first["id"], second["id"])
                self.assertEqual((first["state"], second["state"]), (exact_state, exact_state))
                self.assertTrue(second["coalesced"])
                if case == "name retires":
                    self.assertNotEqual(first["id"], named["id"])
                    self.assertFalse(first["coalesced"])
                    with self.assertRaisesRegex(ValueError, "is retired"):
                        self.send(fake, "new named send", to=NAME)
                else:
                    self.assertEqual(first["id"], named["id"])
                    self.assertTrue(first["coalesced"])
                self.assertEqual(fake.calls, [self.queue_argv(), self.open_argv()][:commands])

    def test_inbox_read_or_opt_out_supersedes_followup_after_name_retirement(self):
        for action, supersede in (("inbox read", lambda: self.bridge.inbox(C, unread=True)),
                                  ("opt out", lambda: codex_wake.turn_off(self.bridge.db, C))):
            with self.subTest(action=action):
                self.set_retirement_registry([])
                codex_wake.turn_on(self.bridge.db, C)
                fake, pending = Fake(), []

                def during_ownership():
                    pending.append(self.send(fake))
                    self.set_retirement_registry([{"retired": NAME, "replacement": None}])
                    supersede()

                named = self.send_with_pending_named_wake(fake, during_ownership)["wake"]
                exact = self.bridge.get(pending[0]["id"])["wake"]
                self.assertEqual(named["state"], "refused_retired")
                self.assertNotEqual(exact["id"], named["id"])
                self.assertEqual(exact["state"], "skipped")
                self.assertEqual(exact["detail"]["reason"], codex_wake.COLLECTED
                                 if action == "inbox read" else "wake was turned off before queueing")
                self.assertEqual(fake.calls, [])

    def test_exact_receipt_for_a_stored_name_only_refusal(self):
        fake, pending = Fake(), []

        def during_ownership():
            pending.append(self.send(fake))
            self.set_retirement_registry([{"retired": NAME, "replacement": None}])
            codex_wake.turn_off(self.bridge.db, C)

        named = self.send_with_pending_named_wake(fake, during_ownership)
        # Re-create the association saved by earlier builds when the follow-up was skipped.
        with self.bridge.db:
            self.bridge.db.execute("UPDATE message_wakes SET wake_id=?,coalesced=1 WHERE message_id=?",
                                   (named["wake"]["id"], pending[0]["id"]))
        exact = self.bridge.get(pending[0]["id"])
        self.assertEqual(exact["wake"]["state"], "skipped")
        self.assertIn("no exact-ID wake was associated", exact["receipt"])
        self.assertIsNone(exact["read_at"])
        self.assertEqual(self.bridge.get(named["id"])["wake"], named["wake"])
        self.assertEqual(fake.calls, [])

    def test_reserved_exact_followup_checks_retirement_again(self):
        fake, pending = Fake(), []

        def during_ownership():
            pending.append(self.send(fake))
            self.set_retirement_registry([{"retired": NAME, "replacement": None}])

        def during_followup():
            self.set_retirement_registry([{"retired": C, "replacement": None},
                                          {"retired": NAME, "replacement": None}])

        named = self.send_with_pending_named_wake(fake, during_ownership, during_followup=during_followup)["wake"]
        exact = self.bridge.get(pending[0]["id"])["wake"]
        self.assertNotEqual(exact["id"], named["id"])
        self.assertEqual(exact["state"], "refused_retired")
        self.assertFalse(exact["detail"]["queue_attempted"])
        self.assertFalse(exact["detail"]["link_attempted"])
        self.assertEqual(fake.calls, [])

    def recover_pending_exact_send(self, fake, during_followup):
        pending = []

        def during_ownership():
            pending.append(self.send(fake, "exact send during named ownership"))
            self.set_retirement_registry([{"retired": NAME, "replacement": None}])

        def during_exact_ownership():
            with Bridge() as other:
                reserved = other.get(pending[0]["id"])["wake"]
                self.assertEqual(reserved["state"], "queueing")
                self.assertNotEqual(reserved["id"], pending[0]["wake"]["id"])
                during_followup(other, pending[0]["id"])

        named = self.send_with_pending_named_wake(fake, during_ownership, during_followup=during_exact_ownership)
        self.assertEqual(named["wake"]["state"], "refused_retired")
        self.assertEqual(pending[0]["wake"]["id"], named["wake"]["id"])
        return self.bridge.get(pending[0]["id"])

    def test_reserved_exact_followup_stops_after_opt_out_ack_or_inbox_read(self):
        def read_inbox(other, ident):
            self.assertIn(ident, {msg["id"] for msg in other.inbox(C, unread=True)})

        cases = (("opt out", lambda other, _: codex_wake.turn_off(other.db, C)),
                 ("acknowledge", lambda other, ident: other.ack(ident, C)),
                 ("read inbox", read_inbox))
        for action, supersede in cases:
            with self.subTest(action=action):
                self.set_retirement_registry([])
                self.bridge.inbox(C, unread=True)
                codex_wake.turn_on(self.bridge.db, C)
                fake = Fake()
                exact = self.recover_pending_exact_send(fake, supersede)
                self.assertEqual(fake.calls, [])
                self.assertEqual(exact["wake"]["state"], "skipped")
                self.assertFalse(exact["wake"]["detail"]["queue_attempted"])
                self.assertFalse(exact["wake"]["detail"]["link_attempted"])
                if action == "acknowledge":
                    self.assertEqual(exact["receipt"], "read")
                else:
                    self.assertIsNone(exact["read_at"])
                    self.assertIn("not woken", exact["receipt"])

    def test_reserved_exact_followup_does_not_queue_after_a_newer_wake(self):
        for state in ("queued", "uncertain"):
            with self.subTest(newer_state=state):
                self.set_retirement_registry([])
                self.bridge.inbox(C, unread=True)
                fake, newer = Fake(), []

                def during_followup(other, ident):
                    self.assertIn(ident, {msg["id"] for msg in other.inbox(C, unread=True)})
                    if state == "uncertain":
                        fake.queue_error = subprocess.TimeoutExpired(self.queue_argv(), 20)
                    try:
                        with patch.object(codex_wake, "ownership", return_value={"app": APP}):
                            newer.append(other.send(A, C, "after the inbox read", "test only", expects="ack"))
                    finally:
                        fake.queue_error = None

                exact = self.recover_pending_exact_send(fake, during_followup)
                calls = [self.queue_argv()]
                if state == "queued":
                    calls.append(self.open_argv())
                self.assertEqual(fake.calls, calls)
                self.assertEqual(newer[0]["wake"]["state"], state)
                self.assertNotEqual(newer[0]["wake"]["id"], exact["wake"]["id"])
                self.assertEqual(exact["wake"]["state"], "skipped")
                self.assertFalse(exact["wake"]["detail"]["queue_attempted"])
                follower = self.send(fake, "share the newer wake")["wake"]
                self.assertTrue(follower["coalesced"])
                self.assertEqual((follower["id"], follower["state"]), (newer[0]["wake"]["id"], state))
                self.assertEqual(fake.calls, calls)

    def test_reserved_exact_followup_queues_if_a_coalesced_message_remains_unread(self):
        commands, joined = Fake(), []

        def fake(argv, **kwargs):
            if argv == self.queue_argv():
                with Bridge() as other:
                    other.db.execute("PRAGMA busy_timeout=0")
                    # An inbox read can commit after the last check, while the queue call runs.
                    other.inbox(C, unread=True)
            return commands(argv, **kwargs)

        def during_followup(other, ident):
            follower = other.send(A, C, "joined the exact follow-up", "test only", expects="ack")
            joined.append(follower)
            self.assertEqual(follower["wake"]["state"], "queueing")
            self.assertTrue(follower["wake"]["coalesced"])
            self.assertEqual(other.ack(ident, C)["receipt"], "read")
            self.assertEqual(commands.calls, [])

        exact = self.recover_pending_exact_send(fake, during_followup)
        self.assertEqual(exact["receipt"], "read")
        self.assertEqual(exact["wake"]["state"], "queued")
        follower = self.bridge.get(joined[0]["id"])["wake"]
        self.assertEqual((follower["id"], follower["state"]), (exact["wake"]["id"], "queued"))
        self.assertEqual(commands.calls, [self.queue_argv(), self.open_argv()])

    def test_initial_exact_wake_skips_when_only_a_retired_name_remains_unread(self):
        fake, joined = Fake(), []
        inventory = [{"id": C, "runtime": "codex", "name_address": NAME, "surface": "shared-server"}]

        def retire_during_ownership(ident):
            joined.append(self.send(fake, "joined the initial exact wake", to=NAME))
            self.assertTrue(joined[0]["wake"]["coalesced"])
            self.assertEqual(joined[0]["wake"]["state"], "queueing")
            self.assertEqual(self.bridge.ack(ident, C)["receipt"], "read")
            self.set_retirement_registry([{"retired": NAME, "replacement": None}])

        with patch.object(native, "codex_sessions", return_value=inventory):
            exact = self.send_with_pending_initial_wake(fake, retire_during_ownership)
        self.assertEqual(fake.calls, [])
        self.assertEqual(exact["wake"]["state"], "initial_skipped")
        follower = self.bridge.get(joined[0]["id"])
        self.assertEqual(follower["wake"]["id"], exact["wake"]["id"])
        self.assertIn("retired routes", follower["receipt"])
        self.assertIsNone(follower["read_at"])

    def test_concurrent_sends_queue_one_wake_and_pending_is_not_reported_queued(self):
        release, calls, lock = threading.Event(), [], threading.Lock()
        def slow(argv, **kwargs):
            with lock:
                calls.append(list(argv))
            if argv[1:2] == ["queue"]:
                release.wait(10)
            return Fake()(argv)
        results, errors = {}, []
        def sender(n):
            try:
                with Bridge() as bridge:
                    results[n] = bridge.send(A, C, "concurrent " + str(n), "test only", expects="ack")
            except Exception as exc:
                errors.append(exc)
        with patch.object(codex_wake.subprocess, "run", side_effect=slow):
            first = threading.Thread(target=sender, args=(0,))
            first.start()
            for _ in range(500):
                if calls:
                    break
                time.sleep(.01)
            others = [threading.Thread(target=sender, args=(n,)) for n in range(1, 8)]
            for thread in others:
                thread.start()
            for thread in others:
                thread.join(20)
            try:
                # While the first wake is still being queued, others are not told it is queued.
                for n in range(1, 8):
                    self.assertEqual(results[n]["receipt"], "saved unread; wake not yet confirmed")
                    self.assertNotIn("wake queued", results[n]["delivery_note"])
                    wake = results[n]["wake"]
                    self.assertTrue(wake["coalesced"])
                    self.assertEqual(wake["state"], "queueing")
                    self.assertIn("The shared wake outcome is still pending.", wake["note"])
                    self.assertNotIn("collects every unread message", wake["note"])
                self.assertEqual(calls, [self.queue_argv()])
            finally:
                release.set()
                first.join(20)
        self.assertEqual(errors, [])
        self.assertEqual([c[0] if c[0] == "/usr/bin/open" else c[1] for c in calls], ["queue", "/usr/bin/open"])
        wakes = {results[n]["wake"]["id"] for n in results}
        self.assertEqual(len(wakes), 1)
        for n in range(8):
            updated = self.bridge.get(results[n]["id"])
            self.assertEqual(updated["receipt"], "saved unread; wake queued")
            if n:
                self.assertIn("asks the chat to check its inbox", updated["wake"]["note"])

    def test_no_message_joins_a_wake_whose_chat_already_read_past_it(self):
        reads, errors, stop = [], [], threading.Event()
        def sender(n):
            try:
                with Bridge() as bridge:
                    for i in range(6):
                        bridge.send(A, C, "m%d-%d" % (n, i), "test only", expects="ack")
            except Exception as exc:
                errors.append(exc)
        def reader():
            try:
                with Bridge() as bridge:
                    while not stop.is_set():
                        before = bridge.db.execute("SELECT read_at FROM inbox_reads WHERE chat=?", (C,)).fetchone()
                        ids = {row["id"] for row in bridge.inbox(C)}
                        after = bridge.db.execute("SELECT read_at FROM inbox_reads WHERE chat=?", (C,)).fetchone()
                        if after and after != before:
                            reads.append((after[0], ids))
                        time.sleep(.01)
            except Exception as exc:
                errors.append(exc)
        with patch.object(codex_wake.subprocess, "run", side_effect=Fake()):
            watcher = threading.Thread(target=reader)
            watcher.start()
            senders = [threading.Thread(target=sender, args=(n,)) for n in range(4)]
            for thread in senders:
                thread.start()
            for thread in senders:
                thread.join(60)
            stop.set()
            watcher.join(20)
        self.assertEqual(errors, [])
        self.assertTrue(reads)
        links = self.bridge.db.execute("SELECT w.message_id,w.coalesced,s.created FROM message_wakes w "
                                       "JOIN wake_signals s ON s.id=w.wake_id").fetchall()
        saved_ids = {row[0] for row in self.bridge.db.execute("SELECT id FROM messages")}
        self.assertEqual(len(saved_ids), 24)
        self.assertLessEqual(saved_ids - {row[0] for row in links}, set().union(*(ids for _, ids in reads)))
        self.assertTrue(any(row[1] for row in links) and not all(row[1] for row in links))
        # A message joined an earlier wake only if every inbox read recorded after that wake saw it.
        for message_id, coalesced, created in links:
            if coalesced:
                for read_at, ids in reads:
                    if read_at >= created:
                        self.assertIn(message_id, ids)


class Inbox(Base):
    def assert_inbox_evidence(self, ident, actor, recorded, *, sharing_closed=True):
        with Bridge() as observer:
            for table, value, present in (("inbox_collections", ident, recorded),
                                          ("inbox_reads", actor, sharing_closed),
                                          ("codex_inbox_reads", actor, recorded)):
                self.assertEqual([row[0] for row in observer.db.execute(f"SELECT * FROM {table}")],
                                 [value] if present else [], table)

    def run_with_closed_stdout(self, command, **kwargs):
        reader, writer = os.pipe()
        os.close(reader)
        with os.fdopen(writer, "wb") as stdout:
            return run_process(command, stdout=stdout, stderr=subprocess.PIPE, **kwargs)

    def test_handoff_mcp_output_controls_pending_wake(self):
        child = """
import json
import os
import signal
import sqlite3
import sys

source, actor, name, phase = sys.argv[1:]
sys.path.insert(0, source)
from agentpeers import mcp, native
from agentpeers.core import Bridge

native.claude_sessions = lambda: []
native.codex_sessions = lambda **kwargs: [
    {"id": actor, "runtime": "codex", "name_address": name, "surface": "shared-server"}]
get, dumps, write_line = Bridge.get, json.dumps, mcp.write_stdout_line
read_lock = None

def get_row(self, ident, **kwargs):
    if phase == "row error":
        raise sqlite3.OperationalError("fixture inbox row query failed")
    if phase == "death during render":
        os.kill(os.getpid(), signal.SIGKILL)
    if phase == "commit locked":
        self.db.execute("PRAGMA busy_timeout=0")
    return get(self, ident, **kwargs)

def encode(value, **kwargs):
    if (phase == "encoding error" and isinstance(value, dict) and value.get("id") == 2
            and not value["result"].get("isError")):
        raise TypeError("fixture inbox response encoding failed")
    return dumps(value, **kwargs)

def write(line):
    global read_lock
    if phase == "death before write":
        os.kill(os.getpid(), signal.SIGKILL)
    write_line(line)
    if phase == "commit locked":
        read_lock = sqlite3.connect("messages.sqlite3", timeout=0)
        read_lock.execute("BEGIN")
        read_lock.execute("SELECT id FROM messages").fetchall()
    if phase == "death after flush":
        os.kill(os.getpid(), signal.SIGKILL)

Bridge.get, json.dumps, mcp.write_stdout_line = get_row, encode, write
try:
    mcp.serve(actor=actor)
finally:
    if read_lock is not None:
        read_lock.close()
"""
        requests = [{"jsonrpc": "2.0", "id": 1, "method": "initialize"},
                    {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                     "params": {"name": "inbox", "arguments": {"unread": True}}},
                    {"jsonrpc": "2.0", "id": 3, "method": "ping"}]
        cases = (("row error", "fixture inbox row query failed"),
                 ("encoding error", "fixture inbox response encoding failed"),
                 ("broken pipe", None), ("commit locked", None), ("death during render", None),
                 ("death before write", None), ("death after flush", None), ("success", None))
        for phase, error in cases:
            with self.subTest(phase=phase), tempfile.TemporaryDirectory() as root, \
                 patch.dict(os.environ, {"AGENTPEERS_HOME": root}), Bridge() as bridge, \
                 patch.object(self, "bridge", bridge):
                codex_wake.turn_on(bridge.db, C)
                fake = Fake()
                recorded = phase == "success"

                def check_reader():
                    ident = bridge.db.execute("SELECT message_id FROM message_wakes").fetchone()[0]
                    command = [sys.executable, "-I", "-B", "-c", child, str(ROOT), OTHER, NAME, phase]
                    options = {"env": {"AGENTPEERS_HOME": root}, "cwd": root, "text": True, "timeout": 10}
                    if phase == "broken pipe":
                        proc = self.run_with_closed_stdout(command, input=json.dumps(requests[1]) + "\n", **options)
                        self.assertNotEqual(proc.returncode, 0)
                        self.assertIn("BrokenPipeError", proc.stderr)
                    else:
                        proc = run_process(command, input="".join(json.dumps(request) + "\n" for request in requests),
                                           capture_output=True, **options)
                        replies = [json.loads(line) for line in proc.stdout.splitlines()]
                        died = phase.startswith("death")
                        self.assertEqual(proc.returncode, -signal.SIGKILL if died else 0, proc.stderr)
                        expected_ids = [1]
                        if not died or phase == "death after flush":
                            expected_ids.append(2)
                        if not died:
                            expected_ids.append(3)
                        self.assertEqual([reply["id"] for reply in replies], expected_ids)
                        if 2 in expected_ids:
                            result = replies[1]["result"]
                            if error:
                                self.assertTrue(result.get("isError"), result)
                                self.assertEqual(result["content"][0]["text"], error)
                            else:
                                rows = json.loads(result["content"][0]["text"])
                                self.assertEqual([row["id"] for row in rows], [ident])
                        if phase == "commit locked":
                            self.assertIn("Could not record inbox output for wake: database is locked", proc.stderr)
                    self.assert_inbox_evidence(ident, OTHER, recorded,
                                               sharing_closed=phase not in ("row error", "death during render"))

                sent = self.send_with_pending_named_wake(fake, check_reader)
                self.assertIsNone(sent["read_at"])
                self.assertIsNone(sent["read_by"])
                self.assertEqual(sent["wake"]["state"], "initial_skipped" if recorded else "queued")
                self.assertEqual(fake.calls, [] if recorded else [self.queue_argv(), self.open_argv()])
                self.assertEqual(codex_wake.INBOX_COLLECTED_BEFORE_QUEUE in sent["detail"], recorded)
                for field in ("delivery_note", "destination_note"):
                    if recorded:
                        self.assertIn(INBOX_SELECTION, sent[field])
                        self.assertIn("Client receipt is unconfirmed.", sent[field])
                    else:
                        self.assertNotIn(INBOX_SELECTION, sent[field])

    def test_cli_inbox_serialization_error_leaves_selection_unrecorded(self):
        from agentpeers import cli

        ident = self.send(Fake(), "fixture inbox with Unicode ⛅")["id"]
        encode = json.dumps

        def fail_rows(value, **kwargs):
            if isinstance(value, list):
                raise TypeError("fixture inbox encoding failed")
            return encode(value, **kwargs)

        out, err = io.StringIO(), io.StringIO()
        with patch.object(sys, "argv", ["agentpeers", "inbox", "--unread"]), \
             patch.dict(os.environ, {"AGENTPEERS_SESSION": C}), patch("sys.stdout", out), patch("sys.stderr", err):
            with patch.object(cli.json, "dumps", side_effect=fail_rows), self.assertRaises(SystemExit) as failed:
                cli.main()
            self.assertEqual(failed.exception.code, 1)
            self.assertEqual(out.getvalue(), "")
            self.assertEqual(json.loads(err.getvalue()), {"error": "fixture inbox encoding failed"})
            self.assert_inbox_evidence(ident, C, False)
            cli.main()

        row, = json.loads(out.getvalue())
        self.assertEqual((row["id"], row["body"]), (ident, "fixture inbox with Unicode ⛅"))
        self.assertIsNone(row["read_at"])
        self.assertEqual(self.bridge.db.execute("SELECT message_id FROM inbox_collections").fetchone()[0], ident)

    def test_cli_stdout_controls_pending_wake(self):
        for phase in ("ascii encoding", "broken pipe", "partial unbuffered write", "success"):
            with self.subTest(phase=phase), tempfile.TemporaryDirectory() as root, \
                 patch.dict(os.environ, {"AGENTPEERS_HOME": root}), Bridge() as bridge, \
                 patch.object(self, "bridge", bridge):
                codex_wake.turn_on(bridge.db, C)
                fake = Fake()
                recorded = phase == "success"
                body = "fixture inbox with Unicode ⛅"
                if phase == "partial unbuffered write":
                    body += "\x01" * 20_000  # JSON escaping makes this response larger than a pipe buffer.

                def check_reader(ident):
                    encoding = "ascii" if phase == "ascii encoding" else "utf-8"
                    command = [sys.executable, "-B", "-s", "-m", "agentpeers", "inbox", "--unread"]
                    options = {"env": {"AGENTPEERS_HOME": root, "AGENTPEERS_SESSION": C,
                                       "PYTHONIOENCODING": encoding}, "cwd": ROOT, "encoding": "utf-8", "timeout": 10}
                    if phase == "broken pipe":
                        proc = self.run_with_closed_stdout(command, **options)
                        self.assertNotEqual(proc.returncode, 0)
                        self.assertIn(os.strerror(errno.EPIPE), proc.stderr)
                    elif phase == "partial unbuffered write":
                        reader, writer = os.pipe()
                        with os.fdopen(reader, "rb") as read_pipe, os.fdopen(writer, "wb") as write_pipe:
                            os.set_blocking(writer, False)
                            command.insert(1, "-u")
                            proc = run_process(command, stdout=write_pipe, stderr=subprocess.PIPE, **options)
                            write_pipe.close()
                            partial = read_pipe.read()
                        self.assertTrue(partial.startswith(b"[\n"), proc.stderr)
                        with self.assertRaises(json.JSONDecodeError):
                            json.loads(partial)
                        self.assertEqual(proc.returncode, 1)
                        self.assertIn("inbox stdout would block", proc.stderr)
                    else:
                        proc = run_process(command, capture_output=True, **options)
                        if recorded:
                            self.assertEqual(proc.returncode, 0, proc.stderr)
                            row, = json.loads(proc.stdout)
                            self.assertEqual((row["id"], row["body"], row["read_at"]), (ident, body, None))
                        else:
                            self.assertEqual(proc.returncode, 1, proc.stderr)
                            self.assertEqual(proc.stdout, "")
                            self.assertIn("'ascii' codec can't encode", proc.stderr)
                    self.assert_inbox_evidence(ident, C, recorded)

                sent = self.send_with_pending_initial_wake(fake, check_reader, body=body)
                self.assertIsNone(sent["read_at"])
                self.assertEqual(sent["wake"]["state"], "initial_skipped" if recorded else "queued")
                self.assertEqual(fake.calls, [] if recorded else [self.queue_argv(), self.open_argv()])

    def test_stalled_mcp_stdout_allows_writes_without_covering_late_mail(self):
        codex_wake.turn_on(self.bridge.db, C)
        fake = Fake()
        first = self.send(fake)
        snapshot_ids = {first["id"]}
        for _ in range(10):
            snapshot_ids.add(self.send(fake, "x" * 30_000, expects="none")["id"])
        other = self.send(fake, to=OTHER, expects="none")

        child = """
import sys
sys.path.insert(0, sys.argv[1])
from agentpeers import mcp, native
native.claude_sessions = native.codex_sessions = lambda: []
mcp.serve(actor=sys.argv[2])
"""
        command = [sys.executable, "-I", "-B", "-c", child, str(ROOT), C]
        request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                   "params": {"name": "inbox", "arguments": {"unread": True}}}
        with tempfile.TemporaryFile() as stdin:
            stdin.write((json.dumps(request) + "\n").encode())
            stdin.seek(0)
            with subprocess.Popen(command, stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  env={"AGENTPEERS_HOME": str(self.bridge.root)}, cwd=self.bridge.root) as proc:
                try:
                    self.assertTrue(select.select([proc.stdout], [], [], 5)[0], "inbox never began writing")
                    sent = self.send(fake, to=OTHER, expects="none")
                    acked = self.bridge.ack(other["id"], OTHER)
                    self.assertEqual(self.bridge.get(sent["id"])["recipient"], OTHER)
                    self.assertEqual(acked["delivery"], "read")
                    self.assertIsNotNone(self.bridge.get(other["id"])["read_at"])

                    def drain_inbox(late_id):
                        self.assertIsNone(proc.poll(), "inbox must still be blocked on its full pipe")
                        self.assert_inbox_evidence(first["id"], C, False)
                        pending = self.bridge.get(late_id)
                        self.assertNotEqual(pending["wake"]["id"], first["wake"]["id"])
                        self.assertFalse(pending["wake"]["coalesced"])
                        output, stderr = proc.communicate(timeout=10)
                        self.assertEqual(proc.returncode, 0, stderr)
                        result = json.loads(output)["result"]
                        self.assertFalse(result.get("isError"), result)
                        rows = json.loads(result["content"][0]["text"])
                        self.assertEqual({row["id"] for row in rows}, snapshot_ids)
                        self.assertTrue(all(row["read_at"] is None for row in rows))
                        selected = self.bridge.db.execute("SELECT message_id FROM inbox_collections")
                        self.assertEqual({row[0] for row in selected}, snapshot_ids)

                    late_wake = Fake()
                    late = self.send_with_pending_initial_wake(late_wake, drain_inbox)
                    self.assertEqual(late["wake"]["state"], "queued")
                    self.assertEqual(late_wake.calls, [self.queue_argv(), self.open_argv()])
                    self.assertIsNone(late["read_at"])
                    self.assertNotIn(INBOX_SELECTION, late["delivery_note"])
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.communicate(timeout=5)

    def test_selection_and_watermarks_roll_back_together(self):
        from sqlite3 import IntegrityError

        fake = Fake()
        ids = {self.send(fake, body)["id"] for body in ("one", "two")}
        self.bridge.db.execute("""CREATE TEMP TRIGGER reject_second_collection BEFORE INSERT ON inbox_collections
            WHEN EXISTS (SELECT 1 FROM inbox_collections)
            BEGIN SELECT RAISE(ABORT, 'fixture write refused'); END""")
        with self.assertRaisesRegex(IntegrityError, "fixture write refused"):
            self.bridge.inbox(C, unread=True)
        with Bridge() as observer:
            for table in ("inbox_collections", "inbox_reads", "codex_inbox_reads"):
                self.assertEqual(observer.db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0)
        self.bridge.db.execute("DROP TRIGGER reject_second_collection")
        self.assertEqual({row["id"] for row in self.bridge.inbox(C, unread=True)}, ids)
        with Bridge() as observer:
            selected = observer.db.execute("SELECT message_id FROM inbox_collections")
            self.assertEqual({row[0] for row in selected}, ids)
            for table in ("inbox_reads", "codex_inbox_reads"):
                self.assertEqual([row[0] for row in observer.db.execute(f"SELECT chat FROM {table}")], [C])

    def test_one_read_returns_every_unread_message_with_no_cap(self):
        with patch.object(codex_wake.subprocess, "run", side_effect=Fake()):
            for n in range(130):
                self.bridge.send(A, C, "bulk %d" % n, "test only", expects="none")
        rows = self.bridge.inbox(C)
        self.assertEqual(len(rows), 130)  # Not cut at 100 while any is unread.
        self.assertIsNotNone(self.bridge.db.execute("SELECT 1 FROM inbox_reads WHERE chat=?", (C,)).fetchone())

    def test_more_than_500_unread_drain_in_one_read_without_a_new_message(self):
        codex_wake.turn_on(self.bridge.db, C, None)
        fake = Fake()
        first = self.send(fake, "first")
        with patch.object(codex_wake.subprocess, "run", side_effect=fake):
            for n in range(700):
                self.bridge.send(A, C, "bulk %d" % n, "test only", expects="none")
        self.assertEqual(fake.calls, [self.queue_argv(), self.open_argv()])  # One wake covers all 701.
        rows = self.bridge.inbox(C, unread=True)
        self.assertEqual(len(rows), 701)
        self.assertEqual({row["body"] for row in rows}, {"first"} | {"bulk %d" % n for n in range(700)})
        for row in rows:
            self.bridge.ack(row["id"], C)
        self.assertEqual(self.bridge.inbox(C, unread=True), [])  # Drained; nothing waits for another message.
        self.assertEqual(len(fake.calls), 2)
        self.assertNotEqual(self.send(fake, "next")["wake"]["id"], first["wake"]["id"])  # The read ended the wake.

    def test_unread_filter_and_authority_on_every_row(self):
        fake = Fake()
        first = self.send(fake, "one")
        self.send(fake, "two")
        acked = self.bridge.ack(first["id"], C)
        self.assertEqual(acked["authority"], AUTHORITY)
        everything = self.bridge.inbox(C)
        self.assertEqual([m["body"] for m in everything], ["two", "one"])
        self.assertEqual([m["body"] for m in self.bridge.inbox(C, unread=True)], ["two"])
        for row in everything:
            self.assertEqual(row["authority"], AUTHORITY)
        self.assertIn("not a new human instruction", AUTHORITY)
        with self.assertRaises(ValueError):
            self.bridge.inbox(C, unread="yes")

    def test_mcp_inbox_takes_unread_and_list_sessions_shows_wake(self):
        from agentpeers.mcp import dispatch, TOOLS
        self.send(Fake(), "one")
        self.bridge.ack(self.send(Fake(), "two")["id"], C)
        rows = dispatch("inbox", {"unread": True}, C)
        self.assertEqual([m["body"] for m in rows], ["one"])
        self.assertIn("unread", next(t for t in TOOLS if t[0] == "inbox")[2])
        codex_wake.turn_on(self.bridge.db, C, None)
        sessions = [{"id": C, "runtime": "codex"}, {"id": OTHER, "runtime": "codex"}, {"id": A, "runtime": "claude"}]
        with patch.object(native, "claude_sessions", return_value=[sessions[2]]), \
             patch.object(native, "codex_sessions", return_value=[dict(s) for s in sessions[:2]]):
            listed = {row["id"]: row.get("wake") for row in dispatch("list_sessions", {})["sessions"]}
        self.assertEqual(listed, {C: "on", OTHER: "off", A: None})


class Disclosure(unittest.TestCase):
    def test_docs_skill_and_setup_disclose_wake(self):
        docs = (ROOT / "docs" / "coding-sessions.md").read_text()
        skill = (ROOT / "skills" / "agentpeers" / "SKILL.md").read_text()
        for text in (docs, skill, codex_wake.DISCLOSURE):
            for phrase in ("agentpeers wake on", "agentpeers wake off", "AGENTPEERS_WAKE=off", "user-looking message",
                           "not from you"):
                self.assertTrue(phrase in text, phrase)
        self.assertIn(PINNED, docs)
        self.assertIn("saved unread; wake queued", docs)
        self.assertIn("never a sender", codex_wake.DISCLOSURE)

    def test_setup_reports_wake_without_creating_the_store(self):
        from agentpeers import setup
        with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, {"AGENTPEERS_HOME": home + "/store"}), \
             patch.object(setup, "registrations", return_value={}), \
             patch.object(native, "claude_sessions", return_value=[]), \
             patch.object(native, "shared_threads", side_effect=native.Unavailable("none")), \
             patch.object(native, "Desktop", side_effect=native.Unavailable("none")):
            result = setup.doctor(actor=None)
            self.assertFalse(Path(home, "store").exists())
        check = next(c for c in result["checks"] if c["name"] == "codex_wake")
        self.assertTrue(check["detail"].startswith("Off for every chat."))
        self.assertIn(codex_wake.DISCLOSURE, check["detail"])


class Binary(unittest.TestCase):
    def test_prefers_the_cli_bundled_with_the_desktop_app(self):
        with tempfile.TemporaryDirectory() as root:
            binary = Path(root) / "ChatGPT.app" / "Contents" / "Resources" / "codex-cli" / "bin" / "codex"
            with patch.object(native, "codex_desktop_app", return_value={"path": str(Path(root) / "ChatGPT.app")}), \
                 patch.dict(os.environ, {"AGENTPEERS_CODEX": "/configured/codex"}):
                self.assertEqual(codex_wake.queue_binary(), "/configured/codex")
                binary.parent.mkdir(parents=True)
                binary.write_text("#!/bin/sh\n")
                binary.chmod(0o755)
                self.assertEqual(codex_wake.queue_binary(), str(binary))


if __name__ == "__main__":
    unittest.main()
