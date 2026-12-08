#!/usr/bin/env python3
"""Lightweight host Unix-socket bridge invoking strata_ondemand_job.py (single-shot or per-message session)."""
import fcntl
from http.server import BaseHTTPRequestHandler
import json
import logging
import os
from pathlib import Path
import signal
import socketserver
import subprocess
import sys

sys.path.insert(0, '/home/now0930')
from strata_ondemand_job import StrataSession

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [strata-bridge] %(levelname)s %(message)s',
)
logger = logging.getLogger('strata_ondemand_bridge')

RUNTIME_DIR = Path(os.getenv('STRATA_ONDEMAND_DIR', '/var/tmp/strata_ondemand'))
SOCKET_PATH = Path(os.getenv('STRATA_BRIDGE_SOCKET', str(RUNTIME_DIR / 'bridge.sock')))
BRIDGE_LOCK_PATH = Path(os.getenv('STRATA_BRIDGE_LOCK', str(RUNTIME_DIR / 'bridge.lock')))
PID_PATH = Path(os.getenv('STRATA_BRIDGE_PID', str(RUNTIME_DIR / 'bridge.pid')))
JOB_SCRIPT = os.getenv('STRATA_JOB_SCRIPT', '/home/now0930/strata_ondemand_job.py')
MODEL_ID = os.getenv('STRATA_MODEL_ID', 'qwen4-35b-a3b-compact')
JOB_TIMEOUT = int(os.getenv('STRATA_JOB_TIMEOUT', '420'))
SESSION_IDLE_TIMEOUT = float(os.getenv('STRATA_SESSION_IDLE_TIMEOUT', '60'))
MAX_BODY_BYTES = 2 * 1024 * 1024

SESSION_MANAGER = StrataSession(idle_timeout=SESSION_IDLE_TIMEOUT)


class ThreadingUnixHTTPServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    allow_reuse_address = True


class OndemandBridgeHandler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, fmt, *args):
        logger.info('%s', fmt % args)

    def _send_json(self, status, payload):
        body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Connection', 'close')
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path in ('/health', '/v1/health'):
            self._send_json(200, {'status': 'ok', 'mode': 'ondemand', 'model': MODEL_ID})
            return
        if self.path in ('/v1/models', '/models'):
            # Do not spin up Strata just for model discovery.
            self._send_json(200, {
                'object': 'list',
                'data': [{
                    'id': MODEL_ID,
                    'object': 'model',
                    'owned_by': 'strata-ondemand',
                }],
            })
            return
        self._send_json(404, {'error': f'not found: {self.path}'})

    def do_POST(self):
        if self.path in ('/v1/session/end', '/session/end'):
            session_id = (self.headers.get('X-Strata-Session') or '').strip() or None
            closed = SESSION_MANAGER.close(session_id)
            self._send_json(200, {'closed': closed, 'session_id': session_id})
            return

        if self.path not in ('/v1/chat/completions', '/chat/completions'):
            self._send_json(404, {'error': f'not found: {self.path}'})
            return
        try:
            length = int(self.headers.get('Content-Length', '0'))
        except ValueError:
            self._send_json(400, {'error': 'invalid Content-Length'})
            return
        if length <= 0 or length > MAX_BODY_BYTES:
            self._send_json(413, {'error': f'invalid body size: {length}'})
            return
        raw_body = self.rfile.read(length)
        try:
            parsed_body = json.loads(raw_body.decode('utf-8'))
        except (UnicodeDecodeError, ValueError) as exc:
            self._send_json(400, {'error': f'invalid JSON: {exc}'})
            return

        session_id = (self.headers.get('X-Strata-Session') or '').strip()
        if session_id:
            logger.info('세션(%s) 추론 요청 수신 (%d bytes)', session_id, length)
            try:
                status, data = SESSION_MANAGER.infer(session_id, parsed_body)
            except Exception as exc:
                logger.exception('세션(%s) 추론 실패', session_id)
                self._send_json(502, {'error': f'session inference failed: {exc}'})
                return
            self._send_json(status, data)
            return

        # Single-shot request without session header: close any leftover session and run standalone job script.
        SESSION_MANAGER.close()
        logger.info('온디맨드 단건 추론 요청 수신 (%d bytes) -> %s 실행', length, JOB_SCRIPT)
        try:
            proc = subprocess.run(
                [sys.executable, JOB_SCRIPT, '--stdin-json'],
                input=raw_body,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=JOB_TIMEOUT,
                check=False,
            )
        except subprocess.TimeoutExpired:
            logger.error('strata_ondemand_job.py 실행 타임아웃 (%ss)', JOB_TIMEOUT)
            self._send_json(504, {'error': f'ondemand job timeout ({JOB_TIMEOUT}s)'})
            return

        if proc.stderr:
            for line in proc.stderr.decode('utf-8', errors='replace').splitlines()[-15:]:
                logger.info('[job] %s', line)

        if proc.returncode != 0:
            err_tail = proc.stderr.decode('utf-8', errors='replace')[-600:]
            logger.error('strata_ondemand_job.py 실패 (exit=%s)', proc.returncode)
            self._send_json(502, {'error': f'ondemand job failed (exit={proc.returncode})', 'detail': err_tail})
            return

        try:
            envelope = json.loads(proc.stdout.decode('utf-8'))
            status = int(envelope.get('status', 200))
            data = envelope.get('data', {})
        except (UnicodeDecodeError, ValueError, TypeError) as exc:
            logger.error('strata_ondemand_job.py 출력 파싱 실패: %s', exc)
            self._send_json(502, {'error': f'invalid job output: {exc}'})
            return

        self._send_json(status, data)


def main():
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(RUNTIME_DIR, 0o755)
    lock_file = BRIDGE_LOCK_PATH.open('a+')
    try:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        logger.info('이미 다른 strata_ondemand_bridge 인스턴스가 실행 중입니다.')
        return

    if SOCKET_PATH.exists():
        SOCKET_PATH.unlink()

    server = ThreadingUnixHTTPServer(str(SOCKET_PATH), OndemandBridgeHandler)
    os.chmod(SOCKET_PATH, 0o660)
    PID_PATH.write_text(f'{os.getpid()}\n', encoding='utf-8')
    logger.info(
        'Strata 온디맨드 브리지 시작: %s (pid=%s, idle_timeout=%ss)',
        SOCKET_PATH, os.getpid(), SESSION_IDLE_TIMEOUT,
    )

    def _shutdown(signum, _frame):
        logger.info('시그널 %s 수신, 브리지 및 활성 세션 종료 중...', signum)
        SESSION_MANAGER.close()
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    try:
        server.serve_forever()
    except SystemExit:
        pass
    finally:
        SESSION_MANAGER.close()
        server.server_close()
        if SOCKET_PATH.exists():
            SOCKET_PATH.unlink()
        if PID_PATH.exists():
            PID_PATH.unlink()
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
        lock_file.close()
        logger.info('Strata 온디맨드 브리지 종료 완료')


if __name__ == '__main__':
    main()
