from contextlib import ExitStack
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from agentpeers import native
from agentpeers.core import Bridge
from agentpeers.mcp import dispatch
from agentpeers.native import send_claude, send_codex


SENDER = "claude:00000000-0000-4000-8000-000000000001"
OLD = "codex:00000000-0000-4000-8000-000000000002"
CURRENT = "codex:00000000-0000-4000-8000-000000000003"
CLAUDE = "claude:00000000-0000-4000-8000-000000000004"
SCOPE = "Synthetic local fixture"


class RetirementTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.registry = self.root / "retired-routes.json"
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch("agentpeers.core.state_dir", return_value=self.root))
        self.bridge = stack.enter_context(Bridge())
        self.transport = stack.enter_context(patch.object(native, "send_codex", return_value={"transport": "fixture"}))
        self.claude = stack.enter_context(patch.object(native, "send_claude", return_value={"transport": "fixture"}))
        self.return_route = stack.enter_context(patch.object(native, "receive_route", return_value={"status": "available"}))

    def set_registry(self, settings):
        self.registry.write_text(json.dumps(settings))
        self.registry.chmod(0o600)

    def set_routes(self, *pairs):
        self.set_registry([{"retired": old, "replacement": replacement} for old, replacement in pairs])

    def assert_unassigned(self, receipt, requested_to):
        self.assertEqual(receipt["status"], "unavailable")
        self.assertEqual(receipt["requested_to"], requested_to)
        self.assertIsNone(receipt["recipient"])
        self.assertIsNone(receipt["recipient_name"])
        self.assertFalse(receipt["mailbox_available"])
        self.assertFalse(receipt["detail"]["queued"])
        self.assertNotIn("route_failure", receipt["detail"])
        self.assertIsNone(receipt["wake"])
        self.assertIn(CURRENT, receipt["detail"]["reason"])

    def assert_native_refusal(self, receipt, recipient, *, desktop_wake=False, reason=CURRENT):
        self.assertEqual(receipt["transport_status"], "unavailable")
        self.assertEqual(receipt["recipient"], recipient)
        self.assertTrue(receipt["mailbox_available"])
        self.assertTrue(receipt["detail"]["retirement_refused"])
        self.assertFalse(receipt["detail"]["queued"])
        self.assertEqual(receipt["detail"]["desktop_wake"], desktop_wake)
        self.assertIn(reason, receipt["detail"]["reason"])
        self.assertIsNone(receipt["wake"])

    def test_registered_address_and_name_refuse_without_delivery_or_storage(self):
        self.set_routes((OLD, CURRENT), ("Old reviewer", CURRENT))
        for target in (OLD, OLD.replace("-", ""), "Old reviewer"):
            with self.subTest(target=target), self.assertRaisesRegex(ValueError, CURRENT):
                self.bridge.send(SENDER, target, "fixture", SCOPE)
        self.transport.assert_not_called()
        self.return_route.assert_not_called()
        self.assertEqual(self.bridge.db.execute("SELECT count(*) FROM messages").fetchone()[0], 0)

    def test_resolving_a_different_name_cannot_reach_retired_id(self):
        self.set_routes((OLD, CURRENT))
        rows = [{"id": OLD, "runtime": "codex", "name_address": "An old alias"}]
        with patch("agentpeers.core.inventory", return_value=rows), patch(
            "agentpeers.core.resolve_name"
        ) as resolver:
            receipt = self.bridge.send(SENDER, "An old alias", "fixture", SCOPE)
        resolver.assert_not_called()
        self.transport.assert_not_called()
        self.assert_unassigned(receipt, "An old alias")
        with patch.object(native, "codex_sessions", return_value=[
            {"id": CURRENT, "runtime": "codex", "name_address": "An old alias", "surface": "shared-server"}
        ]):
            self.assertEqual(self.bridge.inbox(CURRENT), [])
            with self.assertRaisesRegex(ValueError, "only the addressed session"):
                self.bridge.ack(receipt["id"], CURRENT)
        self.assertEqual(self.bridge.inbox(OLD), [])

    def test_named_replies_recheck_retirement_before_live_or_fallback_assignment(self):
        alias = "Synthetic builder"
        alternate = OLD.replace("-", "")
        builder = {"id": OLD, "runtime": "codex", "name_address": alias, "surface": "shared-server"}
        reviewer = {"id": SENDER, "runtime": "claude", "name_address": "Synthetic reviewer"}
        with patch.object(native, "codex_sessions", return_value=[builder]), \
             patch.object(native, "claude_sessions", return_value=[reviewer]):
            request = self.bridge.send(alternate, reviewer["name_address"], "request", SCOPE)
            self.assertEqual(request["sender_name"], alias)
            self.return_route.reset_mock()
            builder["surface"] = "desktop-or-stored"
            for outage in (False, True):
                with self.subTest(outage=outage), patch.object(native, "Desktop") as desktop, \
                     patch("agentpeers.core.codex_wake.after_unavailable") as wake:
                    self.set_routes()

                    def connect():
                        self.set_routes((alternate, CURRENT))
                        if outage:
                            raise native.Unavailable("fixture outage", code="desktop_connection_unavailable") \
                                from ConnectionRefusedError("fixture socket")
                        return desktop.return_value

                    desktop.return_value.__enter__.side_effect = connect
                    reply = dispatch("reply", {"id": request["id"], "message": "fixture reply"}, actor=SENDER)
                    desktop.return_value.__enter__.assert_called_once()
                    self.assert_unassigned(reply, alias)
                    self.assertEqual(self.bridge.get(request["id"])["read_by"], SENDER)
                    self.assertEqual(self.bridge.inbox(OLD), [])
                    wake.assert_not_called()
        self.transport.assert_not_called()
        self.return_route.assert_not_called()
        self.claude.assert_called_once()

    def test_active_address_and_existing_receipt_keep_existing_behavior(self):
        old_receipt = self.bridge.send(SENDER, OLD, "fixture", SCOPE)
        self.set_routes((OLD, CURRENT))
        alternate = OLD.replace("-", "")
        reused = self.bridge.send(SENDER, OLD, "fixture", SCOPE, ident=old_receipt["id"])
        current_receipt = self.bridge.send(SENDER, CURRENT, "fixture", SCOPE)
        self.assertTrue(reused["reused_id"])
        self.assertFalse(reused["submission_attempted"])
        self.assertEqual(current_receipt["status"], "submitted")
        self.assertEqual([row["id"] for row in self.bridge.inbox(alternate)], [old_receipt["id"]])
        self.assertEqual([row["id"] for row in self.bridge.inbox(CURRENT)], [current_receipt["id"]])
        self.assertEqual(self.bridge.ack(old_receipt["id"], alternate)["read_by"], alternate)
        self.assertEqual(self.transport.call_count, 2)

    def test_bad_registry_is_refused_without_transport(self):
        self.set_routes((OLD, CURRENT), (CURRENT, OLD))
        with self.assertRaisesRegex(ValueError, "replacement cannot itself be a retired route"):
            self.bridge.send(SENDER, CURRENT, "fixture", SCOPE)
        self.transport.assert_not_called()

    def test_duplicate_keys_in_pointer_or_roster_refuse_new_sends(self):
        roster = self.root / "roster.json"
        roster.write_text("[]")
        self.set_registry({"roster_file": str(roster)})
        duplicate_row = '[{"retired": "' + CURRENT + '", "retired": "' + OLD + '", "replacement": null}]'
        cases = {
            "pointer": ('{"roster_file": null, "roster_file": ' + json.dumps(str(roster)) + '}', "[]"),
            "inline roster": (duplicate_row, "[]"),
            "pointed-to roster": (json.dumps({"roster_file": str(roster)}), duplicate_row),
        }
        for source, (settings, contents) in cases.items():
            with self.subTest(source=source):
                self.registry.write_text(settings)
                roster.write_text(contents)
                with self.assertRaisesRegex(ValueError, "duplicate JSON keys"):
                    self.bridge.send(SENDER, CURRENT, "fixture", SCOPE)
        self.transport.assert_not_called()
        self.return_route.assert_not_called()
        self.assertEqual(self.bridge.db.execute("SELECT count(*) FROM messages").fetchone()[0], 0)

    def test_atomic_roster_refresh_during_return_route_probe_refuses_exact_and_named_sends(self):
        alias = "Synthetic builder"
        rows = [{"id": OLD, "runtime": "codex", "name_address": alias, "surface": "shared-server"}]
        roster = self.root / "roster.json"
        update = self.root / "next.json"
        self.set_registry({"roster_file": str(roster)})
        with patch("agentpeers.core.inventory", return_value=rows), \
             patch("agentpeers.core.codex_wake.after_unavailable") as wake:
            for requested_to, retired in ((OLD, OLD), (alias, OLD), (alias, alias)):
                with self.subTest(requested_to=requested_to, retired=retired):
                    roster.write_text("[]")
                    update.write_text(json.dumps([{"retired": retired, "replacement": CURRENT}]))
                    ident = str(uuid4())
                    during_probe = []

                    def refresh(sender):
                        during_probe.append(self.bridge.inbox(OLD))
                        update.replace(roster)
                        return {"status": "available"}

                    self.return_route.reset_mock()
                    self.return_route.side_effect = refresh
                    receipt = self.bridge.send(SENDER, requested_to, "fixture", SCOPE, ident=ident)
                    self.assertEqual(during_probe, [[]])
                    self.assertEqual(receipt["id"], ident)
                    self.assert_unassigned(receipt, requested_to)
                    self.assertEqual(self.bridge.inbox(OLD), [])
                    reused = self.bridge.send(SENDER, requested_to, "fixture", SCOPE, ident=ident)
                    self.assertTrue(reused["reused_id"])
                    self.assert_unassigned(reused, requested_to)
                    self.return_route.assert_called_once_with(SENDER)
        self.transport.assert_not_called()
        self.claude.assert_not_called()
        wake.assert_not_called()

    def test_retirement_during_claude_discovery_blocks_before_mailbox_assignment(self):
        update = self.root / "next.json"
        for sessions in ([], [{"id": CLAUDE}]):
            with self.subTest(reachable=bool(sessions)):
                self.set_routes()
                update.write_text(json.dumps([{"retired": CLAUDE, "replacement": CURRENT}]))
                update.chmod(0o600)

                def discover():
                    if update.exists():
                        update.replace(self.registry)
                    return sessions

                with patch.object(native, "claude_sessions", side_effect=discover), \
                     patch("agentpeers.core.codex_wake.after_unavailable") as wake:
                    receipt = self.bridge.send(OLD, CLAUDE, "fixture", SCOPE)
                self.assert_unassigned(receipt, CLAUDE)
                self.assertEqual(self.bridge.inbox(CLAUDE), [])
                wake.assert_not_called()
        self.claude.assert_not_called()
        self.transport.assert_not_called()

    def test_retirement_during_failed_owner_probe_withholds_exact_id_suggestion(self):
        alias = "Synthetic builder"
        rows = [{"id": OLD, "runtime": "codex", "name_address": alias}]
        for retired in (OLD, alias):
            with self.subTest(retired=retired), patch("agentpeers.core.inventory", return_value=rows), \
                 patch.object(native, "Desktop") as desktop, \
                 patch.object(native, "desktop_wake_enabled", return_value=False), \
                 patch("agentpeers.core.codex_wake.after_unavailable") as wake:
                self.set_routes()

                def owner(chat_id):
                    self.set_routes((retired, CURRENT))
                    raise native.Unavailable("missing owner", code="desktop_owner_missing")

                desktop.return_value.__enter__.return_value.owner.side_effect = owner
                receipt = self.bridge.send(SENDER, alias, "fixture", SCOPE)
                self.assert_unassigned(receipt, alias)
                self.assertNotIn("full session ID", receipt["destination_note"])
                wake.assert_not_called()
        self.transport.assert_not_called()

    def test_shared_lookup_rechecks_both_addresses_and_preserves_mailbox_ack(self):
        alias = "Synthetic builder"
        thread = OLD.split(":", 1)[1]
        rows = [{"id": OLD, "runtime": "codex", "name_address": alias, "surface": "shared-server"}]
        self.transport.side_effect = send_codex
        with patch("agentpeers.core.inventory", return_value=rows), \
             patch.object(native, "codex_sessions", return_value=rows), \
             patch.object(native, "Desktop") as desktop, \
             patch("agentpeers.core.codex_wake.after_unavailable") as wake:
            for requested_to, retired in ((OLD, OLD), (alias, OLD), (alias, alias)):
                with self.subTest(requested_to=requested_to, retired=retired), \
                     patch.object(native, "SharedServer") as shared:
                    self.set_routes()
                    ident = str(uuid4())

                    def loaded(method, params):
                        self.assertEqual(method, "thread/loaded/list")
                        with Bridge() as receiver:
                            self.assertIn(ident, [row["id"] for row in receiver.inbox(OLD)])
                            if requested_to == OLD:
                                receiver.ack(ident, OLD)
                        self.set_routes((retired, CURRENT))
                        return {"data": [thread]}

                    shared.return_value.call.side_effect = loaded
                    receipt = self.bridge.send(SENDER, requested_to, "fixture", SCOPE, ident=ident)
                    shared.return_value.call.assert_called_once()
                    shared.return_value.__exit__.assert_called_once()
                    self.assert_native_refusal(receipt, OLD)
                    if requested_to == OLD:
                        self.assertEqual(receipt["delivery"], "read")
                        self.assertEqual(receipt["read_by"], OLD)
                    else:
                        self.assertIsNone(receipt["read_at"])
                        self.assertIn("no read has been acknowledged", receipt["delivery_note"])
        desktop.assert_not_called()
        wake.assert_not_called()

    def test_desktop_checks_after_discovery_and_before_each_effect(self):
        thread = OLD.split(":", 1)[1]
        initialize, owner = "initialize", "thread-owner-discovery"
        steer, start = "thread-follower-steer-turn", "thread-follower-start-turn"
        cases = (
            ("active", False, [initialize, owner, steer, start], False),
            (initialize, False, [initialize, owner], False),
            (owner, False, [initialize, owner], False),
            ("thread/read", True, [initialize, owner], False),
            ("after open", True, [initialize, owner, owner], True),
            (steer, False, [initialize, owner, steer], False),
        )
        self.transport.side_effect = send_codex
        for retire_at, allow_wake, expected, opened in cases:
            with self.subTest(retire_at=retire_at), \
                 patch.object(native, "SharedServer") as shared, \
                 patch.object(native, "connection", return_value=SimpleNamespace(codex_home=self.root)), \
                 patch.object(native, "owned_path"), patch.object(native.socket, "socket") as sock, \
                 patch.object(native.Desktop, "call") as rpc, patch.object(native, "AppServer") as app, \
                 patch.object(native.platform, "system", return_value="Darwin"), \
                 patch.object(native, "desktop_wake_enabled", return_value=allow_wake), \
                 patch.object(native.subprocess, "run", return_value=SimpleNamespace(returncode=0)) as run, \
                 patch("agentpeers.core.codex_wake.after_unavailable") as wake:
                self.set_routes()
                shared.return_value.call.return_value = {"data": []}

                def desktop_call(method, params, version, target=None):
                    if method == retire_at or (method == owner and run.called and retire_at == "after open"):
                        self.set_routes((OLD, CURRENT))
                    if method == initialize:
                        return {"result": {"clientId": "fixture"}}
                    if method == owner:
                        if allow_wake and not run.called:
                            return {"resultType": "error"}
                        return {"resultType": "success", "handledByClientId": "owner",
                                "result": {"supportsUntrustedAppInput": True}}
                    if method == steer:
                        return {"resultType": "error", "error": "not currently running"}
                    self.assertEqual(method, start)
                    return {"resultType": "success"}

                def read_thread(method, params):
                    self.assertEqual(method, "thread/read")
                    if method == retire_at:
                        self.set_routes((OLD, CURRENT))
                    return {"thread": {"id": thread}}

                rpc.side_effect = desktop_call
                app.return_value.__enter__.return_value.call.side_effect = read_thread
                receipt = self.bridge.send(SENDER, OLD, "fixture", SCOPE)
                if retire_at == "active":
                    self.assertEqual(receipt["detail"]["transport"], "desktop-start")
                else:
                    self.assert_native_refusal(receipt, OLD, desktop_wake=opened)
                self.assertEqual([entry.args[0] for entry in rpc.call_args_list], expected)
                if opened:
                    run.assert_called_once_with(["/usr/bin/open", "-g", "codex://threads/" + thread],
                                                capture_output=True, timeout=5)
                else:
                    run.assert_not_called()
                sock.return_value.close.assert_called_once()
                wake.assert_not_called()

    def test_claude_connect_rechecks_roster_before_socket_write(self):
        self.claude.side_effect = send_claude
        row = {"id": CLAUDE, "socket": "/fixture/inbox.sock", "pid": 123}
        with patch.object(native, "claude_sessions", return_value=[row]), \
             patch.object(native, "owned_path", return_value=row["socket"]), \
             patch.object(native, "claude_home") as home, patch.object(native.socket, "socket") as sock:
            key = home.return_value.__truediv__.return_value.__truediv__.return_value
            key.stat.return_value = SimpleNamespace(st_mode=0o600, st_size=32)
            key.read_text.return_value = '{"peerToken": "synthetic fixture"}'
            direct = native.send_claude(row, {"id": str(uuid4()), "body": "fixture"})
            self.assertEqual(direct["transport"], "claude-native-inbox")
            sock.return_value.sendall.assert_called_once()
            sock.reset_mock()
            sock.return_value.connect.side_effect = lambda path: self.set_registry({"roster_file": str(self.root / "absent")})
            receipt = self.bridge.send(OLD, CLAUDE, "fixture", SCOPE)
        self.assert_native_refusal(receipt, CLAUDE, reason="configured retired roster is missing")
        sock.return_value.connect.assert_called_once_with(row["socket"])
        sock.return_value.sendall.assert_not_called()
        sock.return_value.close.assert_called_once()

    def test_shared_roster_is_read_again_on_the_next_send(self):
        roster = self.root / "roster.json"
        self.set_registry({"roster_file": str(roster)})
        roster.write_text("[]")
        before = self.bridge.send(SENDER, OLD, "fixture", SCOPE)
        self.assertEqual(before["status"], "submitted")
        update = self.root / "next.json"
        update.write_text(json.dumps([{"retired": OLD, "replacement": CURRENT}]))
        update.replace(roster)
        with self.assertRaisesRegex(ValueError, CURRENT):
            self.bridge.send(SENDER, OLD, "fixture", SCOPE)
        self.assertEqual(self.transport.call_count, 1)

    def test_configured_missing_roster_refuses_sends(self):
        self.set_registry({"roster_file": str(self.root / "missing.json")})
        with self.assertRaisesRegex(ValueError, "configured retired roster is missing"):
            self.bridge.send(SENDER, CURRENT, "fixture", SCOPE)
        self.transport.assert_not_called()

    def test_malformed_configured_roster_refuses_new_sends_but_existing_receipt_can_be_reused(self):
        original = self.bridge.send(SENDER, CURRENT, "fixture", SCOPE)
        roster = self.root / "roster.json"
        self.set_registry({"roster_file": str(roster)})
        roster.write_text("{")
        with self.assertRaisesRegex(ValueError, "Invalid retirement settings"):
            self.bridge.send(SENDER, CURRENT, "new fixture", SCOPE)
        reused = self.bridge.send(SENDER, CURRENT, "fixture", SCOPE, ident=original["id"])
        self.assertTrue(reused["reused_id"])
        with self.assertRaisesRegex(ValueError, "message ID already belongs to different content"):
            self.bridge.send(SENDER, CURRENT, "changed fixture", SCOPE, ident=original["id"])
        self.transport.assert_called_once()
        self.assertEqual(self.bridge.db.execute("SELECT count(*) FROM messages").fetchone()[0], 1)

    def test_sends_recover_when_roster_volume_returns(self):
        mount = self.root / "mounted-roster"
        held = self.root / "unmounted-roster"
        mount.mkdir()
        roster = mount / "retired.json"
        roster.write_text(json.dumps([{"retired": OLD, "replacement": CURRENT}]))
        self.set_registry({"roster_file": str(roster)})

        mount.rename(held)
        with self.assertRaisesRegex(ValueError, "configured retired roster is missing"):
            self.bridge.send(SENDER, CURRENT, "fixture", SCOPE)
        self.transport.assert_not_called()

        held.rename(mount)
        with self.assertRaisesRegex(ValueError, CURRENT):
            self.bridge.send(SENDER, OLD, "fixture", SCOPE)
        self.transport.assert_not_called()
        receipt = self.bridge.send(SENDER, CURRENT, "fixture", SCOPE)
        self.assertEqual(receipt["status"], "submitted")
        self.transport.assert_called_once()

    def test_retired_address_without_a_successor_is_still_refused(self):
        self.set_routes((OLD, None), ("Retired role", None))
        for target in (OLD, "Retired role"):
            with self.subTest(target=target), self.assertRaisesRegex(ValueError, "No replacement is listed"):
                self.bridge.send(SENDER, target, "fixture", SCOPE)
        self.transport.assert_not_called()
        self.assertEqual(self.bridge.db.execute("SELECT count(*) FROM messages").fetchone()[0], 0)
