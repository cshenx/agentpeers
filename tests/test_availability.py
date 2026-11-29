"""Incident regressions: a reachable app is not a receiving chat."""
from contextlib import redirect_stdout
from io import StringIO
import json
import os
import tempfile
import unittest
from unittest.mock import call, patch
import uuid

from agentpeers import codex_wake, native
from agentpeers.cli import main
from agentpeers.core import Bridge
from agentpeers.mcp import dispatch
from agentpeers.setup import doctor

C = 'codex:' + str(uuid.uuid4())
A = 'claude:' + str(uuid.uuid4())


class AvailabilityJourney(unittest.TestCase):
    def missing_owner(self):
        desktop = native.Desktop()
        with patch.object(desktop, 'call', return_value={'resultType': 'error'}):
            with self.assertRaises(native.Unavailable) as failed:
                desktop.owner(C.split(':')[1])
        return failed.exception

    def test_connected_desktop_without_chat_owner_is_not_app_closed(self):
        error = self.missing_owner()
        self.assertEqual(error.diagnostics, {'code': 'desktop_owner_missing',
                         'desktop_connected': True, 'desktop_owner_found': False})
        self.assertIn('every saved chat', str(error))
        with patch.object(native, 'SharedServer') as shared, patch.object(native, 'Desktop') as desktop:
            client = shared.return_value
            client.call.return_value = {'data': []}
            desktop.return_value.__enter__.return_value.send.side_effect = error
            with self.assertRaises(native.Unavailable) as failed:
                native.send_codex({'id': C}, {'body': 'fixture'})
            self.assertIs(failed.exception.diagnostics['shared_target_loaded'], False)
            self.assertTrue(failed.exception.diagnostics['desktop_connected'])
            self.assertEqual([c.args[0] for c in client.call.call_args_list], ['thread/loaded/list'])

    def test_failed_shared_listing_is_unknown_not_not_loaded(self):
        with patch.object(native, 'SharedServer') as shared, \
             patch.object(native, 'Desktop', side_effect=self.missing_owner()):
            shared.return_value.__enter__.side_effect = native.Unavailable('fixture')
            with self.assertRaises(native.Unavailable) as failed:
                native.send_codex({'id': C}, {})
        self.assertIsNone(failed.exception.diagnostics['shared_target_loaded'])

    def test_connection_failure_does_not_claim_app_exited(self):
        old_app = {'path': '/Applications/Codex.app', 'version': '26.1013.40934'}
        with patch.object(native, 'owned_path'), patch.object(native.socket, 'socket') as sock, \
             patch.object(native, 'codex_desktop_app', return_value=old_app):
            sock.return_value.connect.side_effect = ConnectionRefusedError('fixture')
            with self.assertRaises(native.Unavailable) as failed:
                with native.Desktop():
                    self.fail('not connected')
        self.assertEqual(failed.exception.diagnostics['code'], 'desktop_connection_unavailable')
        self.assertFalse(failed.exception.diagnostics['desktop_connected'])
        self.assertIn('does not prove the app is closed', str(failed.exception))
        sock.return_value.close.assert_called_once()

    def test_discovery_timeout_preserves_connected_but_unknown_owner(self):
        desktop = native.Desktop()
        with patch.object(desktop, 'call', side_effect=TimeoutError('fixture')):
            with self.assertRaises(native.Unavailable) as failed:
                desktop.owner(C.split(':')[1])
        self.assertEqual(failed.exception.diagnostics['code'], 'desktop_owner_discovery_failed')
        self.assertTrue(failed.exception.diagnostics['desktop_connected'])
        self.assertIsNone(failed.exception.diagnostics['desktop_owner_found'])

    def test_named_failure_reports_exact_id_without_saving_or_waking(self):
        rows = [{'id': C, 'runtime': 'codex', 'name_address': 'fixture'}]
        error = self.missing_owner()
        args = ['agentpeers', 'send', '--to', 'fixture', '--message', 'hello', '--scope', 'test only']
        output = StringIO()
        with tempfile.TemporaryDirectory() as folder, \
             patch.dict(os.environ, {'AGENTPEERS_HOME': folder, 'AGENTPEERS_SESSION': A, 'AGENTPEERS_WAKE': 'on'}), \
             patch.object(native, 'claude_sessions', return_value=[]), patch.object(native, 'codex_sessions', return_value=rows), \
             patch.object(native, 'Desktop') as desktop, patch.object(native, 'send_codex') as send, \
             patch.object(codex_wake, 'after_unavailable') as wake, patch('sys.argv', args), redirect_stdout(output):
            desktop.return_value.__enter__.return_value.owner.side_effect = error
            with Bridge() as bridge:
                codex_wake.turn_on(bridge.db, C)
                with self.assertRaises(SystemExit) as exited:
                    main()
                self.assertEqual(exited.exception.code, 2)
                failed = json.loads(output.getvalue())
                self.assertFalse(failed['mailbox_available'])
                self.assertFalse(failed['submission_attempted'])
                self.assertFalse(failed['detail']['queued'])
                self.assertIsNone(failed['wake'])
                self.assertEqual(failed['detail']['route_failure']['code'], 'name_unreachable')
                self.assertEqual(failed['detail']['route_failure']['candidates'][0]['code'], 'desktop_owner_missing')
                self.assertIsNone(failed['read_at'])
                self.assertIn('nothing was saved for delivery', failed['destination_note'])
                self.assertIn('No wake was queued', failed['destination_note'])
                self.assertIn('full session ID ' + C, failed['destination_note'])
                self.assertEqual(bridge.get(failed['id'])['destination_note'], failed['destination_note'])
                self.assertEqual(bridge.inbox(C), [])
                send.assert_not_called()
                wake.assert_not_called()

    def test_known_local_chat_has_destination_evidence_and_separate_sender_route(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {'AGENTPEERS_HOME': folder}), \
             patch.object(native, 'receive_route', return_value={'session_id': A, 'status': 'available'}), \
             patch.object(native, 'send_codex', side_effect=self.missing_owner()), \
             patch.object(native, 'codex_sessions', return_value=[{'id': C}]):
            with Bridge() as bridge:
                failed = bridge.send(A, C, 'hello', 'test only')
                self.assertEqual(failed['transport_status'], 'unavailable')
                self.assertTrue(failed['mailbox_available'])
                self.assertTrue(failed['local_recipient_verified'])
                self.assertEqual(failed['return_route']['session_id'], A)
                self.assertIn('sender', failed['return_route_note'])
                self.assertEqual(failed['detail']['route_failure']['code'], 'desktop_owner_missing')
                self.assertIsNone(failed['read_at'])
                self.assertIn('not automatically arrive', failed['destination_note'])
                self.assertLess(list(failed).index('destination_note'), list(failed).index('return_route'))
                saved_id = failed['id']
            with Bridge() as bridge:
                self.assertEqual(bridge.get(saved_id)['detail']['route_failure'], failed['detail']['route_failure'])
                self.assertTrue(bridge.get(saved_id)['local_recipient_verified'])

    def test_shared_handshake_failure_keeps_only_exact_stored_recipient_evidence(self):
        unknown = 'codex:' + str(uuid.uuid4())
        thread = {'id': C.split(':')[1], 'name': 'stored'}
        failure = native.Unavailable('Codex shared server unavailable: invalid WebSocket handshake')
        with tempfile.TemporaryDirectory() as folder, \
             patch.dict(os.environ, {'AGENTPEERS_HOME': folder, 'AGENTPEERS_WAKE': 'off'}), \
             patch.object(native, 'claude_sessions', return_value=[{'id': A}]), \
             patch.object(native, 'AppServer') as stored, patch.object(native, 'SharedServer') as shared, \
             patch.object(native, 'Desktop', side_effect=self.missing_owner()) as desktop, Bridge() as bridge:
            stored.return_value.__enter__.return_value.call.return_value = {'data': [thread]}
            shared.return_value.__enter__.side_effect = failure

            exact = bridge.send(A, C, 'hello', 'test only')
            unmatched = bridge.send(A, unknown, 'hello', 'test only')
            named = bridge.send(A, 'stored', 'hello', 'test only')

            for sent, recipient, verified in ((exact, C, True), (unmatched, unknown, False)):
                with self.subTest(recipient=recipient):
                    receipt = bridge.get(sent['id'])
                    self.assertEqual(receipt['recipient'], recipient)
                    self.assertEqual(receipt['transport_status'], 'unavailable')
                    self.assertIsNone(receipt['detail']['route_failure']['shared_target_loaded'])
                    self.assertTrue(receipt['mailbox_available'])
                    self.assertIsNone(receipt['read_at'])
                    self.assertIs(sent['local_recipient_verified'], verified)
                    self.assertIs(receipt['local_recipient_verified'], verified)
                    self.assertEqual([row['id'] for row in bridge.inbox(recipient)], [sent['id']])

            self.assertEqual(exact['detail']['last_known_name'], 'stored')
            self.assertNotIn('current_name_holder', exact['detail'])
            self.assertIn('No local recipient was verified', unmatched['delivery_note'])
            self.assertFalse(named['mailbox_available'])
            self.assertIsNone(named['recipient'])
            self.assertFalse(named['submission_attempted'])
            self.assertEqual(named['detail']['route_failure']['code'], 'name_discovery_incomplete')
            self.assertNotIn('exact_candidate_id', named['detail']['route_failure'])
            self.assertEqual(desktop.call_count, 2)

    def test_first_stored_page_verifies_exact_receipt_before_later_timeout(self):
        thread = {'id': C.split(':')[1]}
        timeout = native.Unavailable('fixture page timed out', code='codex_discovery_timeout')
        with tempfile.TemporaryDirectory() as folder, \
             patch.dict(os.environ, {'AGENTPEERS_HOME': folder, 'AGENTPEERS_WAKE': 'off'}), \
             patch.object(native, 'receive_route', return_value={'status': 'available'}), \
             patch.object(native, 'send_codex', side_effect=self.missing_owner()), \
             patch.object(native, 'AppServer') as stored, patch.object(native, 'SharedServer') as shared, \
             Bridge() as bridge:
            server = stored.return_value
            rpc = server.__enter__.return_value.call
            page = {'data': [thread], 'nextCursor': 'page2'}
            rpc.side_effect = [page, timeout, page, timeout]

            sent = bridge.send(A, C, 'hello', 'test only')

            self.assertEqual(sent['transport_status'], 'unavailable')
            self.assertTrue(sent['local_recipient_verified'])
            self.assertTrue(bridge.get(sent['id'])['local_recipient_verified'])
            rpc.assert_called_once_with('thread/list', {'limit': 100, 'archived': False})
            stored.assert_called_once()
            server.__exit__.assert_called_once_with(None, None, None)
            shared.assert_not_called()

    def test_partial_loaded_listing_preserves_only_observed_recipient_evidence(self):
        thread_id = C.split(':')[1]
        alternate = 'codex:' + uuid.UUID(thread_id).hex.upper()
        unmatched = 'codex:' + str(uuid.uuid4())
        first_page = call('thread/loaded/list', {'cursor': None, 'limit': 100})
        next_page = call('thread/loaded/list', {'cursor': 'page2', 'limit': 100})

        def shared_rpc(method, params):
            if method == 'thread/read':
                self.assertEqual(params, {'threadId': thread_id, 'includeTurns': False})
                raise native.Unavailable('fixture thread metadata unavailable')
            self.assertEqual(method, 'thread/loaded/list')
            if params['cursor'] is None:
                return {'data': [thread_id], 'nextCursor': 'page2'}
            self.assertEqual(params['cursor'], 'page2')
            raise TimeoutError('fixture later loaded page timed out')

        with tempfile.TemporaryDirectory() as folder, \
             patch.dict(os.environ, {'AGENTPEERS_HOME': folder, 'AGENTPEERS_WAKE': 'off'}), \
             patch.object(native, 'claude_sessions', return_value=[]), \
             patch.object(native, 'stored_codex_sessions', return_value=[]), \
             patch.object(native, 'SharedServer') as shared, \
             patch.object(native, 'Desktop', side_effect=native.Unavailable(
                 'fixture desktop unavailable', code='desktop_connection_unavailable')) as desktop, Bridge() as bridge:
            server = shared.return_value
            server.__enter__.return_value = server
            server.call.side_effect = shared_rpc

            for recipient, observed in ((alternate, True), (unmatched, None)):
                with self.subTest(recipient=recipient):
                    server.call.reset_mock()
                    sent = bridge.send(A, recipient, 'hello', 'test only')
                    for receipt in (sent, bridge.get(sent['id'])):
                        self.assertEqual(receipt['recipient'], recipient)
                        self.assertEqual(receipt['transport_status'], 'unavailable')
                        self.assertEqual(receipt['delivery'], 'unavailable')
                        self.assertTrue(receipt['mailbox_available'])
                        self.assertIs(receipt['local_recipient_verified'], observed is True)
                        self.assertIs(receipt['detail']['route_failure']['shared_target_loaded'], observed)
                        self.assertIsNone(receipt['read_at'])
                        self.assertIsNone(receipt['wake'])
                        self.assertEqual('No local recipient was verified' in receipt['delivery_note'],
                                         observed is None)
                    self.assertEqual([row['id'] for row in bridge.inbox(recipient, unread=True)], [sent['id']])
                    hint_probe = [first_page, call('thread/read', {'threadId': thread_id, 'includeTurns': False})]
                    self.assertEqual(server.call.call_args_list, [first_page, next_page] +
                                     (hint_probe if observed is True else [first_page, next_page]))
            self.assertEqual(desktop.call_count, 2)

    def test_exact_loaded_discovery_keeps_match_without_thread_metadata(self):
        thread_id = C.split(':')[1]
        with patch.object(native, 'stored_codex_sessions', return_value=[]), \
             patch.object(native, 'SharedServer') as shared:
            rpc = shared.return_value.call

            def shared_rpc(method, params):
                if method == 'thread/read':
                    raise native.Unavailable('fixture thread metadata unavailable')
                self.assertEqual(method, 'thread/loaded/list')
                if params['cursor'] is None:
                    return {'data': [], 'nextCursor': 'page2'}
                if params['cursor'] == 'page2':
                    return {'data': [thread_id], 'nextCursor': 'page3'}
                raise TimeoutError('fixture later loaded page timed out')

            rpc.side_effect = shared_rpc

            rows = native.codex_sessions(exact_id=C)

            self.assertEqual([row['id'] for row in rows], [C])
            self.assertIsNone(rows[0]['name_address'])
            self.assertEqual(rpc.call_args_list, [
                call('thread/loaded/list', {'cursor': None, 'limit': 100}),
                call('thread/loaded/list', {'cursor': 'page2', 'limit': 100}),
                call('thread/read', {'threadId': thread_id, 'includeTurns': False}),
            ])

    def test_partial_loaded_listing_refuses_name_even_with_a_known_candidate(self):
        thread_id = C.split(':')[1]
        with tempfile.TemporaryDirectory() as folder, \
             patch.dict(os.environ, {'AGENTPEERS_HOME': folder, 'AGENTPEERS_WAKE': 'off'}), \
             patch.object(native, 'claude_sessions', return_value=[{'id': A, 'runtime': 'claude',
                          'name_address': 'fixture'}]), \
             patch.object(native, 'stored_codex_sessions', return_value=[{'id': thread_id, 'name': 'fixture'}]), \
             patch.object(native, 'SharedServer') as shared, patch.object(native, 'Desktop') as desktop, \
             patch.object(native, 'send_claude') as send_claude, Bridge() as bridge:
            rpc = shared.return_value.call
            rpc.side_effect = [{'data': [thread_id], 'nextCursor': 'page2'}, TimeoutError('fixture')]

            receipt = bridge.send(A, 'fixture', 'hello', 'test only')

            self.assertFalse(receipt['mailbox_available'])
            self.assertFalse(receipt['submission_attempted'])
            self.assertIsNone(receipt['recipient'])
            self.assertIsNone(receipt['wake'])
            self.assertEqual(receipt['detail']['route_failure'],
                             {'code': 'name_discovery_incomplete', 'runtime': 'codex'})
            self.assertEqual(rpc.call_args_list, [
                call('thread/loaded/list', {'cursor': None, 'limit': 100}),
                call('thread/loaded/list', {'cursor': 'page2', 'limit': 100}),
            ])
            desktop.assert_not_called()
            send_claude.assert_not_called()

    def test_exact_id_without_local_evidence_is_saved_without_claiming_recipient(self):
        other_codex = 'codex:' + str(uuid.uuid4())
        cases = ((A, []), (C, [{'id': other_codex}]), (C, native.Unavailable('discovery timed out')))
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {'AGENTPEERS_HOME': folder}), \
             patch.object(native, 'receive_route', return_value={'status': 'available'}), \
             patch.object(native, 'send_codex', side_effect=self.missing_owner()) as codex, \
             patch.object(native, 'send_claude') as claude, Bridge() as bridge:
            for recipient, listing in cases:
                with self.subTest(recipient=recipient, listing=listing):
                    sender = C if recipient == A else A
                    discovery = 'claude_sessions' if recipient == A else 'codex_sessions'
                    result = {'side_effect': listing} if isinstance(listing, Exception) else {'return_value': listing}
                    with patch.object(native, discovery, **result):
                        sent = dispatch('send_message', {'to': recipient, 'message': 'hello', 'scope': 'test only'}, actor=sender)
                    stored = dispatch('message_status', {'id': sent['id']})
                    for receipt in (sent, stored):
                        self.assertEqual(receipt['transport_status'], 'unavailable')
                        self.assertTrue(receipt['mailbox_available'])
                        self.assertFalse(receipt['local_recipient_verified'])
                        self.assertEqual(receipt['recipient'], recipient)
                        self.assertIn('Saved locally under the exact session ID', receipt['delivery_note'])
                        self.assertIn('No local recipient was verified', receipt['delivery_note'])
                        self.assertIn('same machine only', receipt['delivery_note'])
                        self.assertNotIn("recipient's mailbox", receipt['detail']['reason'])
                    self.assertNotIn(sent['id'], {row['id'] for row in bridge.inbox(other_codex)})
                    self.assertIn(sent['id'], {row['id'] for row in bridge.inbox(recipient, unread=True)})
                    with self.assertRaises(ValueError):
                        bridge.ack(sent['id'], other_codex)
                    read = bridge.ack(sent['id'], recipient)
                    self.assertEqual(read['delivery'], 'read')
                    self.assertTrue(read['local_recipient_verified'])
                    self.assertEqual(read['transport_status'], 'unavailable')
            self.assertEqual(codex.call_count, 2)
            claude.assert_not_called()

    def test_alternate_exact_id_spelling_does_not_verify_a_local_recipient(self):
        alternate = 'codex:' + C.split(':')[1].upper()
        with tempfile.TemporaryDirectory() as folder, \
             patch.dict(os.environ, {'AGENTPEERS_HOME': folder, 'AGENTPEERS_WAKE': 'off'}), \
             patch.object(native, 'receive_route', return_value={'status': 'available'}), \
             patch.object(native, 'send_codex', side_effect=self.missing_owner()), \
             patch.object(native, 'codex_sessions', return_value=[]) as discover, Bridge() as bridge:
            sent = bridge.send(A, alternate, 'hello', 'test only')
            self.assertEqual(sent['recipient'], alternate)
            self.assertEqual(sent['requested_to'], alternate)
            self.assertFalse(sent['local_recipient_verified'])
            self.assertIn('No local recipient was verified', sent['delivery_note'])
            discover.assert_called_once_with(exact_id=C)

    def test_loaded_local_codex_remains_verified_when_submission_is_uncertain(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {'AGENTPEERS_HOME': folder}), \
             patch.object(native, 'receive_route', return_value={'status': 'available'}), \
             patch.object(native, 'SharedServer') as shared, patch.object(native, 'Desktop') as desktop, \
             patch.object(native, 'codex_sessions') as discover, Bridge() as bridge:
            shared.return_value.call.side_effect = [{'data': [C.split(':')[1]]}, TimeoutError('fixture')]
            receipt = bridge.send(A, C, 'hello', 'test only')
            self.assertEqual(receipt['transport_status'], 'unconfirmed')
            self.assertTrue(receipt['mailbox_available'])
            self.assertTrue(receipt['local_recipient_verified'])
            self.assertIsNone(receipt['read_at'])
            self.assertEqual([c.args[0] for c in shared.return_value.call.call_args_list],
                             ['thread/loaded/list', 'turn/start'])
            desktop.assert_not_called()
            discover.assert_not_called()

    def test_setup_distinguishes_connected_app_from_missing_owner(self):
        error = self.missing_owner()
        with patch.object(native, 'shared_threads', return_value=set()), patch.object(native, 'Desktop') as desktop, \
             patch.object(native, 'claude_sessions', return_value=[{'id': A}]), \
             patch('agentpeers.setup.registrations', return_value={}):
            desktop.return_value.__enter__.return_value.owner.side_effect = error
            result = doctor(actor=C)
        checks = {c['name']: c for c in result['checks']}
        self.assertEqual(checks['desktop_socket']['status'], 'pass')
        self.assertEqual(checks['desktop_owner']['status'], 'warning')
        self.assertEqual(checks['codex_receive_route']['status'], 'fail')
        self.assertFalse(result['ready_for_test'])


if __name__ == '__main__':
    unittest.main()
