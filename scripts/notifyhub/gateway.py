"""Independent Feishu gateway and local dsh adapter connection."""
import hmac
import json
import os
from pathlib import Path
import secrets
import socket
import sys
import threading
import time

from .bridge_cli import _acquire_instance_lock
from .config import load_config
from .feishu_questions import FeishuQuestions, question_socket
from .installer import _write
from .log import get_logger

WINDOWS = os.name == 'nt'
HANDSHAKE_TIMEOUT = 5


def socket_path(config):
    return Path(config.get('bridge', {}).get('gateway_socket') or '~/.local/state/notifyhub/gateway.sock').expanduser()


def dsh_endpoint(path):
    path = Path(path)
    if WINDOWS:
        return path.with_name(f'{path.stem}-dsh.json')
    return path


def _use_loopback(path):
    return WINDOWS or Path(path).suffix == '.json'


def _hmac_token(key, prefix, nonce):
    return hmac.digest(key.encode('utf-8'), prefix + nonce.encode('ascii'), 'sha256').hex()


def _readline_unbuffered(sock, limit=128):
    data = bytearray()
    while len(data) < limit:
        chunk = sock.recv(1)
        if not chunk:
            break
        data.extend(chunk)
        if chunk == b'\n':
            break
    return bytes(data)


def _authenticate_server_client(client, key):
    client.settimeout(HANDSHAKE_TIMEOUT)
    try:
        raw = _readline_unbuffered(client, 128)
        if not raw or not raw.endswith(b'\n'):
            return False
        parts = raw.decode('ascii').strip().split(' ')
        if len(parts) != 2:
            return False
        nonce, proof = parts
        if len(nonce) != 32 or not all(c in '0123456789abcdef' for c in nonce):
            return False
        expected = _hmac_token(key, b'dsh-client:', nonce)
        if not hmac.compare_digest(proof, expected):
            return False
        client.sendall((_hmac_token(key, b'dsh-server:', nonce) + '\n').encode('ascii'))
        client.settimeout(None)
        return True
    except (OSError, UnicodeDecodeError, ValueError):
        return False


def _connect_dsh_endpoint(endpoint):
    endpoint = Path(endpoint)
    if not _use_loopback(endpoint):
        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            client.connect(str(endpoint))
            return client
        except BaseException:
            client.close()
            raise
    info = json.loads(endpoint.read_text(encoding='utf-8'))
    if not isinstance(info, dict):
        raise ValueError('Invalid local dsh gateway endpoint')
    port, key = info.get('port'), info.get('key')
    if not isinstance(port, int) or not 0 < port < 65536 or not isinstance(key, str) or not key:
        raise ValueError('Invalid local dsh gateway endpoint')
    client = socket.create_connection(('127.0.0.1', port), timeout=HANDSHAKE_TIMEOUT)
    try:
        nonce = secrets.token_hex(16)
        proof = _hmac_token(key, b'dsh-client:', nonce)
        client.sendall(f'{nonce} {proof}\n'.encode('ascii'))
        reply = _readline_unbuffered(client, 128).decode('ascii').strip()
        expected = _hmac_token(key, b'dsh-server:', nonce)
        if not hmac.compare_digest(reply, expected):
            raise ValueError('Local dsh gateway failed authentication')
        client.settimeout(None)
        return client
    except BaseException:
        client.close()
        raise


class DshConnection:
    def __init__(self):
        self.client = None
        self.lock = threading.Lock()
        self.transport = None
        self.server = None

    def close(self):
        with self.lock:
            server, self.server = self.server, None
            client, self.client = self.client, None
        for sock in (client, server):
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass

    def emit(self, frame):
        with self.lock:
            client = self.client
            if client is not None:
                try:
                    client.sendall((json.dumps(frame, ensure_ascii=False) + '\n').encode('utf-8'))
                    return
                except OSError:
                    self.client = None
        if frame.get('type') == 'message':
            self.transport.enqueue({'type': 'reply', 'message_id': frame['message_id'],
                                    'text': 'dsh 原会话未连接。请打开 dsh 桌面 App。Codex 和 Antigravity 可独立使用。'})

    def serve(self, path):
        path = Path(path)
        use_tcp = _use_loopback(path)
        key = secrets.token_hex(32) if use_tcp else None
        family = socket.AF_INET if use_tcp else socket.AF_UNIX
        with socket.socket(family, socket.SOCK_STREAM) as server:
            self.server = server
            if use_tcp:
                server.bind(('127.0.0.1', 0))
                server.listen(1)
                _write(path, {'port': server.getsockname()[1], 'key': key})
            else:
                path.unlink(missing_ok=True)
                server.bind(str(path))
                path.chmod(0o600)
                server.listen(1)
            try:
                while True:
                    try:
                        client, _ = server.accept()
                    except OSError:
                        break
                    if key is not None and not _authenticate_server_client(client, key):
                        client.close()
                        continue
                    with self.lock:
                        self.client = client
                    try:
                        with client, client.makefile('r', encoding='utf-8') as stream:
                            for line in stream:
                                frame = json.loads(line)
                                if frame.get('type') == 'reply':
                                    self.transport.enqueue(frame)
                    except (OSError, ValueError):
                        pass
                    finally:
                        with self.lock:
                            if self.client is client:
                                self.client = None
            finally:
                with self.lock:
                    if self.server is server:
                        self.server = None
                path.unlink(missing_ok=True)


def run_gateway(config_file):
    from .native_transport import NativeTransport
    config = load_config(str(config_file))
    settings = config.get('bridge', {})
    if not settings.get('enabled') or not settings.get('allow_open_ids'):
        raise SystemExit('网关需要启用 bridge 并设置 open_id 白名单。')
    instance_lock = _acquire_instance_lock(settings)
    connection = DshConnection()
    path = socket_path(config)
    endpoint = dsh_endpoint(path)
    logger = get_logger(config.get('log_path', ''), False)
    questions = None
    question_server = None
    transport = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if settings.get('codex_enabled') or settings.get('antigravity_enabled'):
            questions = FeishuQuestions(question_socket(path), config)
            try:
                question_server = questions.open()
            except OSError as error:
                logger.warning('Feishu text question endpoint unavailable: %s', error)
                questions = None
        transport = NativeTransport(config, logger, connection.emit, questions=questions)
        connection.transport = transport
        threading.Thread(target=connection.serve, args=(endpoint,), daemon=True).start()
        transport.worker.start()
        transport.listener.start()
        print('NotifyHub gateway started', flush=True)
        while True:
            time.sleep(10)
            if not transport.listener._thread.is_alive() or not transport.worker.is_alive():
                transport.logger.error('gateway worker stopped; exiting for service restart')
                return 1
            # The Feishu connection receives periodic heartbeat frames even
            # when no user is chatting. A live process alone is insufficient.
            if time.monotonic() - transport.listener.last_frame_at > 300:
                transport.logger.error('gateway received no Feishu frames for 300 seconds; exiting for service restart')
                return 1
    finally:
        connection.close()
        if transport is not None:
            transport.codex.close()
        if question_server is not None:
            question_server.shutdown()
            question_server.server_close()
            questions.path.unlink(missing_ok=True)
        endpoint.unlink(missing_ok=True)
        instance_lock.close()


def run_dsh_client(config, config_file=None):
    """Adapt the existing dsh controller's stdio to the independent gateway."""
    print('NHBRIDGE:' + json.dumps({'type': 'ready'}), flush=True)
    line = sys.stdin.readline()
    if not line or json.loads(line).get('type') != 'ready':
        return 1
    if WINDOWS and config_file:
        from .gateway_install import ensure_gateway_running
        ensure_gateway_running(config_file)
    connection = DshConnection()

    def forward_host():
        for line in sys.stdin:
            try:
                frame = json.loads(line)
            except ValueError:
                continue
            # Replies are never replayed after an uncertain disconnection.
            with connection.lock:
                client = connection.client
                if client is not None:
                    try:
                        client.sendall((json.dumps(frame, ensure_ascii=False) + '\n').encode('utf-8'))
                    except OSError:
                        connection.client = None
        os._exit(0)

    threading.Thread(target=forward_host, daemon=True).start()
    endpoint = dsh_endpoint(socket_path(config))
    while True:
        try:
            with _connect_dsh_endpoint(endpoint) as client:
                with connection.lock:
                    connection.client = client
                with client.makefile('r', encoding='utf-8') as stream:
                    for line in stream:
                        frame = json.loads(line)
                        print('NHBRIDGE:' + json.dumps(frame, ensure_ascii=False), flush=True)
        except (OSError, ValueError):
            pass
        finally:
            with connection.lock:
                connection.client = None
        time.sleep(2)
