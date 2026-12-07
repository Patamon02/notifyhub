import json
import os
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from notifyhub.gateway import DshConnection
from notifyhub import gateway, gateway_install


class GatewayTests(unittest.TestCase):
    def test_instance_lock_rejects_second_gateway_and_releases_on_close(self):
        with tempfile.TemporaryDirectory() as temp:
            settings = {'sessions_path': str(Path(temp) / 'bridge_sessions.json')}
            with gateway._acquire_instance_lock(settings):
                with self.assertRaisesRegex(SystemExit, '已经有一个 bridge'):
                    gateway._acquire_instance_lock(settings)
            with gateway._acquire_instance_lock(settings):
                pass

    def test_windows_gateway_runs_all_selected_engines_with_loopback_dsh(self):
        transport = MagicMock()
        settings = {'enabled': True, 'allow_open_ids': ['owner'], 'antigravity_enabled': True,
                    'dsh_enabled': True, 'codex_enabled': True}
        with tempfile.TemporaryDirectory() as temp, \
                patch.object(gateway, 'WINDOWS', True), \
                patch.object(gateway, 'load_config', return_value={'bridge': settings}), \
                patch.object(gateway, '_acquire_instance_lock'), \
                patch.object(gateway, 'socket_path', return_value=Path(temp) / 'gateway.sock'), \
                patch.object(gateway, 'FeishuQuestions') as questions, \
                patch.object(gateway.threading, 'Thread') as thread, \
                patch.object(gateway.time, 'sleep'), \
                patch('notifyhub.native_transport.NativeTransport', return_value=transport):
            transport.listener._thread.is_alive.return_value = False
            self.assertEqual(gateway.run_gateway('unused'), 1)
            thread.assert_called_once()
            self.assertEqual(thread.call_args.kwargs['args'], (Path(temp) / 'gateway-dsh.json',))
            questions.return_value.open.assert_called_once()
            transport.listener.start.assert_called_once()
            self.assertTrue(settings['codex_enabled'])
            self.assertTrue(settings['dsh_enabled'])
            self.assertTrue(settings['antigravity_enabled'])

    def test_loopback_dsh_connection_authenticates_and_relays_frames(self):
        with tempfile.TemporaryDirectory() as temp:
            endpoint = Path(temp) / 'gateway-dsh.json'
            connection = DshConnection()
            replies = []
            connection.transport = SimpleNamespace(enqueue=replies.append)
            server_thread = threading.Thread(target=connection.serve, args=(endpoint,), daemon=True)
            server_thread.start()
            try:
                deadline = time.monotonic() + 2
                while not endpoint.exists():
                    if time.monotonic() >= deadline:
                        self.fail('gateway endpoint file not created')
                    time.sleep(.01)
                info = json.loads(endpoint.read_text(encoding='utf-8'))
                # Reject an unauthenticated local connection without capturing self.client.
                with socket.create_connection(('127.0.0.1', info['port']), timeout=2) as rogue:
                    rogue.sendall(b'0' * 32 + b' invalid\n')
                    self.assertEqual(rogue.recv(64), b'')
                self.assertIsNone(connection.client)

                # Reject a client holding a mismatched key.
                bad_endpoint = Path(temp) / 'bad-dsh.json'
                bad_endpoint.write_text(json.dumps({'port': info['port'], 'key': 'wrong-key'}), encoding='utf-8')
                with self.assertRaises(ValueError):
                    gateway._connect_dsh_endpoint(bad_endpoint)

                # Valid mutual HMAC handshake relays UTF-8 frames both directions.
                with gateway._connect_dsh_endpoint(endpoint) as client:
                    for _ in range(100):
                        if connection.client is not None:
                            break
                        time.sleep(.01)
                    self.assertIsNotNone(connection.client)
                    frame = {'type': 'message', 'message_id': 'same-request', 'text': '中文续聊'}
                    connection.emit(frame)
                    client.settimeout(2)
                    self.assertEqual(json.loads(client.recv(4096).decode('utf-8')), frame)
                    client.sendall((json.dumps({'type': 'reply', 'message_id': 'same-request', 'text': '收到'}, ensure_ascii=False) + '\n').encode('utf-8'))
                    for _ in range(100):
                        if replies:
                            break
                        time.sleep(.01)
                    self.assertEqual(replies[0]['message_id'], 'same-request')
                    self.assertEqual(replies[0]['text'], '收到')
            finally:
                connection.close()
                server_thread.join(timeout=2)
                self.assertFalse(endpoint.exists())

    @unittest.skipIf(os.name == 'nt', 'Gateway service runs on Unix')
    def test_stale_feishu_connection_exits_for_service_restart(self):
        transport = MagicMock()
        transport.listener.last_frame_at = 0
        with tempfile.TemporaryDirectory() as temp, \
                patch.object(gateway, 'load_config', return_value={'bridge': {'enabled': True, 'allow_open_ids': ['owner']}}), \
                patch.object(gateway, '_acquire_instance_lock') as acquire, \
                patch.object(gateway, 'socket_path', return_value=Path(temp) / 'gateway.sock'), \
                patch.object(gateway.threading, 'Thread'), \
                patch.object(gateway.time, 'sleep'), \
                patch.object(gateway.time, 'monotonic', return_value=301), \
                patch('notifyhub.native_transport.NativeTransport', return_value=transport):
            self.assertEqual(gateway.run_gateway('unused-config'), 1)
            acquire.return_value.close.assert_called_once()
            transport.codex.close.assert_called_once()

    def test_offline_dsh_returns_feedback_without_invoking_an_agent(self):
        replies = []
        connection = DshConnection()
        connection.transport = SimpleNamespace(enqueue=replies.append)
        connection.emit({'type': 'message', 'message_id': 'phone'})
        self.assertEqual(replies[0]['message_id'], 'phone')
        self.assertEqual(replies[0]['type'], 'reply')
        self.assertIsNone(connection.client)

    @unittest.skipIf(os.name == 'nt', 'The local gateway uses Unix domain sockets on macOS/Linux')
    def test_local_dsh_connection_preserves_request_identity_and_replies(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'gateway.sock'
            connection = DshConnection()
            replies = []
            connection.transport = SimpleNamespace(enqueue=replies.append)
            threading.Thread(target=connection.serve, args=(path,), daemon=True).start()
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                # The socket path exists before its permissions are set and listen() starts.
                deadline = time.monotonic() + 2
                while True:
                    try:
                        client.connect(str(path))
                        break
                    except (FileNotFoundError, ConnectionRefusedError):
                        if time.monotonic() >= deadline:
                            raise
                        time.sleep(.01)
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                for _ in range(100):
                    if connection.client is not None:
                        break
                    time.sleep(.01)
                frame = {'type': 'message', 'message_id': 'same-request', 'kind': 'status'}
                connection.emit(frame)
                client.settimeout(2)
                self.assertEqual(json.loads(client.recv(4096)), frame)
                client.sendall(b'{"type":"reply","message_id":"same-request","text":"ok"}\n')
                for _ in range(100):
                    if replies:
                        break
                    time.sleep(.01)
                self.assertEqual(replies[0]['message_id'], 'same-request')

    def test_ensure_gateway_running_spawns_once_when_not_running_on_windows(self):
        with tempfile.TemporaryDirectory() as temp:
            cfg = Path(temp) / 'gateway.json'
            cfg.write_text(json.dumps({
                'channels': {'feishu_app': {'app_id': 'cli_x', 'app_secret': 'sec'}},
                'bridge': {'enabled': True, 'allow_open_ids': ['ou_owner']},
            }), encoding='utf-8')
            with patch.object(gateway_install.os, 'name', 'nt'), \
                    patch.object(gateway_install.importlib.util, 'find_spec', return_value=object()), \
                    patch.object(gateway_install, 'gateway_status', return_value={'loaded': False, 'pid': None}), \
                    patch.object(gateway_install, '_bridge_lock_held', return_value=False), \
                    patch.object(gateway_install, '_spawn_windows_daemon') as spawn:
                self.assertTrue(gateway_install.ensure_gateway_running(cfg))
                spawn.assert_called_once_with(cfg.resolve())

            with patch.object(gateway_install.os, 'name', 'nt'), \
                    patch.object(gateway_install.importlib.util, 'find_spec', return_value=object()), \
                    patch.object(gateway_install, 'gateway_status', return_value={'loaded': True, 'pid': '123'}), \
                    patch.object(gateway_install, '_spawn_windows_daemon') as spawn:
                self.assertFalse(gateway_install.ensure_gateway_running(cfg))
                spawn.assert_not_called()

    def test_windows_background_gateway_daemon_starts_and_stops_cleanly(self):
        if os.name != 'nt':
            self.skipTest('Windows background supervisor test')
        with tempfile.TemporaryDirectory() as temp:
            state_dir = Path(temp) / 'state'
            cfg = Path(temp) / 'gateway.json'
            cfg.write_text(json.dumps({
                'channels': {'feishu_app': {'app_id': 'cli_x', 'app_secret': 'sec'}},
                'bridge': {'enabled': True, 'allow_open_ids': ['ou_owner'],
                           'gateway_socket': str(state_dir / 'gateway.sock')},
            }), encoding='utf-8')
            child = MagicMock()
            child.pid = 424242
            polls = iter([None, None])
            child.poll.side_effect = lambda: next(polls, None)
            stop_path = state_dir / 'gateway-supervisor.stop'

            def trigger_stop(_seconds):
                stop_path.write_text('stop\n', encoding='utf-8')

            with patch.object(gateway_install, '_state_dir', return_value=state_dir), \
                    patch.object(gateway_install.subprocess, 'Popen', return_value=child), \
                    patch.object(gateway_install.time, 'sleep', side_effect=trigger_stop):
                self.assertEqual(gateway_install.run_gateway_daemon(cfg), 0)
            child.terminate.assert_called_once()
            self.assertFalse((state_dir / 'gateway-supervisor.json').exists())
            self.assertFalse(stop_path.exists())
