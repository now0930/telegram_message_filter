#!/usr/bin/env python3
"""On-demand Strata Qwen4-35B-A3B runner with flock serialization, Ollama unload, and guaranteed VRAM cleanup."""
import argparse
import fcntl
import json
import logging
import os
from pathlib import Path
import re
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [strata-ondemand] %(levelname)s %(message)s',
    stream=sys.stderr,
)
logger = logging.getLogger('strata_ondemand_job')

STRATA_BIN = os.getenv('STRATA_BIN', '/home/now0930/.local/bin/strata')
STRATA_PROFILE = os.getenv(
    'STRATA_PROFILE',
    '/home/now0930/.config/strata/profiles/launch-qwen4-3060.json',
)
STRATA_HOST = os.getenv('STRATA_HOST', '127.0.0.1')
STRATA_PORT = int(os.getenv('STRATA_PORT', '18080'))
STRATA_BASE_URL = f'http://{STRATA_HOST}:{STRATA_PORT}'
DEFAULT_MODEL_ID = os.getenv('STRATA_MODEL_ID', 'qwen4-35b-a3b-compact')
OLLAMA_BASE_URL = os.getenv('OLLAMA_BASE_URL', 'http://127.0.0.1:11434').rstrip('/')
OLLAMA_UNLOAD_MODELS = tuple(
    m.strip()
    for m in os.getenv(
        'OLLAMA_UNLOAD_MODELS',
        'hf.co/sky7350/Mica-v0.1-4B:Q5_K_M',
    ).split(',')
    if m.strip()
)
RUNTIME_DIR = Path(os.getenv('STRATA_ONDEMAND_DIR', '/var/tmp/strata_ondemand'))
LOCK_PATH = Path(os.getenv('STRATA_LOCK_FILE', str(RUNTIME_DIR / 'gpu.lock')))
SERVE_LOG_PATH = Path(os.getenv('STRATA_SERVE_LOG', str(RUNTIME_DIR / 'strata_serve.log')))
STARTUP_TIMEOUT = float(os.getenv('STRATA_STARTUP_TIMEOUT', '180'))
INFERENCE_TIMEOUT = float(os.getenv('STRATA_INFERENCE_TIMEOUT', '180'))
SHUTDOWN_WAIT = float(os.getenv('STRATA_SHUTDOWN_WAIT', '10'))

_THINK_BLOCK_RE = re.compile(r'<think>.*?</think>', re.DOTALL | re.IGNORECASE)
_CODE_FENCE_RE = re.compile(r'^```(?:json)?\s*\n?(.*?)\n?```$', re.DOTALL | re.IGNORECASE)


def _http_json(method, url, payload=None, timeout=15.0):
    data = None
    headers = {'Connection': 'close'}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        headers['Content-Type'] = 'application/json'
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode('utf-8', errors='replace')
            return resp.status, json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode('utf-8', errors='replace')
        try:
            parsed = json.loads(raw) if raw.strip() else {}
        except ValueError:
            parsed = {'raw': raw}
        return exc.code, parsed


def _is_port_open(host, port):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.5)
        return sock.connect_ex((host, port)) == 0


def unload_ollama_models():
    """Unload Mica and any currently loaded Ollama models with keep_alive=0 to free RTX 3060 VRAM."""
    models = set(OLLAMA_UNLOAD_MODELS)
    try:
        status, ps_data = _http_json('GET', f'{OLLAMA_BASE_URL}/api/ps', timeout=5.0)
        if status == 200 and isinstance(ps_data, dict):
            for entry in ps_data.get('models') or []:
                if isinstance(entry, dict):
                    name = entry.get('name') or entry.get('model')
                    if isinstance(name, str) and name.strip():
                        models.add(name.strip())
    except Exception as exc:
        logger.warning('Ollama /api/ps 조회 실패 (Ollama 미실행 가능): %s', exc)
        return

    for model_name in sorted(models):
        try:
            status, _ = _http_json(
                'POST',
                f'{OLLAMA_BASE_URL}/api/generate',
                {'model': model_name, 'prompt': '', 'keep_alive': 0, 'stream': False},
                timeout=15.0,
            )
            logger.info('Ollama 모델 언로드 요청: %s (HTTP %s)', model_name, status)
        except Exception as exc:
            logger.warning('Ollama 모델 언로드 요청 실패(%s): %s', model_name, exc)

    # Wait briefly until Ollama confirms no models remain loaded in VRAM.
    deadline = time.monotonic() + 15.0
    while time.monotonic() < deadline:
        try:
            status, ps_data = _http_json('GET', f'{OLLAMA_BASE_URL}/api/ps', timeout=5.0)
            loaded = ps_data.get('models') if (status == 200 and isinstance(ps_data, dict)) else []
            if not loaded:
                logger.info('Ollama VRAM 비움 확인 완료')
                return
        except Exception:
            return
        time.sleep(0.5)
    logger.warning('Ollama /api/ps 언로드 대기 시간 초과; Strata 기동을 계속 진행합니다.')


def _pgid_alive(pgid):
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _terminate_process_group(proc, pgid):
    """Terminate the entire Strata process group (SIGTERM -> SIGKILL) and verify port release."""
    if pgid is not None and _pgid_alive(pgid):
        logger.info('Strata 프로세스 그룹 종료 시작 (pgid=%s, SIGTERM)', pgid)
        try:
            os.killpg(pgid, signal.SIGTERM)
        except ProcessLookupError:
            pass

        deadline = time.monotonic() + SHUTDOWN_WAIT
        while time.monotonic() < deadline:
            if proc.poll() is not None and not _pgid_alive(pgid):
                break
            time.sleep(0.25)

        if _pgid_alive(pgid):
            logger.warning('SIGTERM 후 잔여 프로세스 감지 (pgid=%s), SIGKILL 전송', pgid)
            try:
                os.killpg(pgid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    try:
        proc.wait(timeout=5.0)
    except subprocess.TimeoutExpired:
        logger.warning('Strata 메인 프로세스 wait 타임아웃 (pid=%s)', proc.pid)

    # Wait briefly for TCP port release so subsequent queued jobs do not hit bind conflict.
    port_deadline = time.monotonic() + 5.0
    while time.monotonic() < port_deadline:
        if not _is_port_open(STRATA_HOST, STRATA_PORT):
            break
        time.sleep(0.2)
    logger.info('Strata 종료 및 포트 %s 해제 완료', STRATA_PORT)


def _tail_serve_log(lines=25):
    try:
        content = SERVE_LOG_PATH.read_text(encoding='utf-8', errors='replace').splitlines()
        return '\n'.join(content[-lines:])
    except OSError:
        return ''


def _wait_for_strata_ready(proc, timeout):
    deadline = time.monotonic() + timeout
    last_err = None
    while time.monotonic() < deadline:
        rc = proc.poll()
        if rc is not None:
            tail = _tail_serve_log()
            raise RuntimeError(f'Strata가 준비 전 종료되었습니다 (exit={rc}). 로그:\n{tail}')
        try:
            status, payload = _http_json('GET', f'{STRATA_BASE_URL}/v1/models', timeout=3.0)
            if status == 200 and isinstance(payload, dict):
                models = payload.get('data')
                if isinstance(models, list) and models:
                    first = models[0]
                    model_id = first.get('id') if isinstance(first, dict) else None
                    model_status = (first.get('status') or {}).get('value') if isinstance(first, dict) else None
                    if isinstance(model_id, str) and model_id.strip() and model_status in (None, 'loaded'):
                        logger.info('Strata 준비 완료: model=%s (%s)', model_id, STRATA_BASE_URL)
                        return model_id.strip()
        except Exception as exc:
            last_err = exc
        time.sleep(0.5)
    tail = _tail_serve_log()
    raise TimeoutError(
        f'Strata /v1/models 준비 대기 시간 초과 ({timeout}s, 마지막 오류: {last_err}). 로그:\n{tail}'
    )


def _has_valid_json(text):
    cleaned = _THINK_BLOCK_RE.sub('', text)
    if '</think>' in cleaned:
        cleaned = cleaned.split('</think>', 1)[1]
    cleaned = cleaned.strip()
    if not cleaned:
        return False
    m = _CODE_FENCE_RE.match(cleaned)
    if m:
        cleaned = m.group(1).strip()
    try:
        json.loads(cleaned)
        return True
    except ValueError:
        pass
    decoder = json.JSONDecoder()
    for idx, ch in enumerate(cleaned):
        if ch in '{[':
            try:
                decoder.raw_decode(cleaned, idx)
                return True
            except ValueError:
                continue
    return False


def _post_chat_with_recovery(payload):
    """Send chat completion to Strata, recovering in-session from structured_output_failed 502."""
    url = f'{STRATA_BASE_URL}/v1/chat/completions'
    wants_json = isinstance(payload.get('response_format'), dict)

    status, data = _http_json('POST', url, payload, timeout=INFERENCE_TIMEOUT)
    if status == 502 and 'structured_output_failed' in json.dumps(data, ensure_ascii=False) and wants_json:
        logger.warning('Strata structured_output_failed(502) — response_format 제거 후 동일 세션에서 재시도')
        retry1 = {k: v for k, v in payload.items() if k != 'response_format'}
        retry1['temperature'] = 0.1
        status, data = _http_json('POST', url, retry1, timeout=INFERENCE_TIMEOUT)
        if status == 200:
            content = ((data.get('choices') or [{}])[0].get('message') or {}).get('content', '')
            if not (isinstance(content, str) and _has_valid_json(content)):
                logger.warning('1차 재시도 JSON 미포함 — chat_template_kwargs 제거 후 동일 세션에서 2차 재시도')
                retry2 = {k: v for k, v in retry1.items() if k != 'chat_template_kwargs'}
                status, data = _http_json('POST', url, retry2, timeout=INFERENCE_TIMEOUT)
    return status, data


def _resolve_strata_profile(profile_path):
    """Resolve Strata profile wrapper JSON (with source_config) to its runnable launch config."""
    path = Path(profile_path)
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding='utf-8'))
            if isinstance(data, dict) and 'args' not in data and isinstance(data.get('source_config'), str):
                resolved = data['source_config'].strip()
                if resolved and Path(resolved).is_file():
                    logger.info('Strata 프로필 해석: %s -> %s', profile_path, resolved)
                    return resolved
        except (OSError, ValueError):
            pass
    return str(profile_path)


class StrataSession:
    """Keeps one on-demand Strata instance alive across a single message's calls, with idle auto-cleanup."""

    def __init__(self, idle_timeout=60.0):
        self.idle_timeout = idle_timeout
        self._lock = threading.Lock()
        self._lock_file = None
        self._proc = None
        self._pgid = None
        self._log_handle = None
        self._model_id = None
        self._session_id = None
        self._last_used = 0.0
        self._in_use = False
        self._watchdog = threading.Thread(target=self._watch_idle, daemon=True)
        self._watchdog.start()

    def _watch_idle(self):
        while True:
            time.sleep(2.0)
            with self._lock:
                if (
                    self._proc is not None
                    and not self._in_use
                    and (time.monotonic() - self._last_used) >= self.idle_timeout
                ):
                    logger.warning(
                        '세션 %s 유휴 타임아웃(%.0fs) 도달 — Strata 자동 종료',
                        self._session_id, self.idle_timeout,
                    )
                    self._stop_locked()

    def _start_locked(self, session_id):
        RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
        self._lock_file = LOCK_PATH.open('a+')
        logger.info('세션(%s) GPU 락 대기 중: %s', session_id, LOCK_PATH)
        fcntl.flock(self._lock_file.fileno(), fcntl.LOCK_EX)
        logger.info('세션(%s) GPU 락 획득 완료', session_id)
        try:
            unload_ollama_models()
            if _is_port_open(STRATA_HOST, STRATA_PORT):
                raise RuntimeError(
                    f'포트 {STRATA_HOST}:{STRATA_PORT}가 이미 사용 중입니다. 기존 프로세스를 확인하세요.'
                )
            resolved_profile = _resolve_strata_profile(STRATA_PROFILE)
            cmd = [
                STRATA_BIN,
                'serve',
                '--profile', resolved_profile,
                '--host', STRATA_HOST,
                '--port', str(STRATA_PORT),
                '--offline',
                '--shutdown-timeout', '5',
            ]
            logger.info('세션(%s) Strata 온디맨드 기동: %s', session_id, ' '.join(cmd))
            self._log_handle = SERVE_LOG_PATH.open('w', encoding='utf-8')
            self._proc = subprocess.Popen(
                cmd,
                start_new_session=True,
                stdin=subprocess.DEVNULL,
                stdout=self._log_handle,
                stderr=subprocess.STDOUT,
                close_fds=True,
            )
            self._pgid = os.getpgid(self._proc.pid)
            self._session_id = session_id
            logger.info('세션(%s) Strata 프로세스 시작됨 (pid=%s, pgid=%s)', session_id, self._proc.pid, self._pgid)
            self._model_id = _wait_for_strata_ready(self._proc, STARTUP_TIMEOUT)
            self._last_used = time.monotonic()
        except Exception:
            self._stop_locked()
            raise

    def _stop_locked(self):
        proc, pgid = self._proc, self._pgid
        log_handle, lock_file = self._log_handle, self._lock_file
        self._proc = None
        self._pgid = None
        self._log_handle = None
        self._lock_file = None
        self._model_id = None
        self._session_id = None
        if proc is not None:
            _terminate_process_group(proc, pgid)
        if log_handle is not None:
            log_handle.close()
        if lock_file is not None:
            try:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
            finally:
                lock_file.close()
            logger.info('GPU 락 해제 완료')

    def infer(self, session_id, request_payload):
        with self._lock:
            if self._proc is not None and (self._session_id != session_id or self._proc.poll() is not None):
                self._stop_locked()
            if self._proc is None:
                self._start_locked(session_id)
            self._in_use = True
            self._last_used = time.monotonic()
            model_id = self._model_id
        try:
            payload = dict(request_payload)
            if not payload.get('model') or str(payload.get('model')).lower() == 'auto':
                payload['model'] = model_id
            payload['stream'] = False
            t0 = time.monotonic()
            status, response_data = _post_chat_with_recovery(payload)
            elapsed = time.monotonic() - t0
            logger.info('세션(%s) Strata 추론 완료: HTTP %s (%.2fs)', session_id, status, elapsed)
            return status, response_data
        finally:
            with self._lock:
                self._in_use = False
                self._last_used = time.monotonic()

    def close(self, session_id=None):
        with self._lock:
            if self._proc is None:
                return False
            if session_id is not None and self._session_id != session_id:
                return False
            logger.info('세션(%s) 명시적 종료 요청 -> Strata 즉시 종료', self._session_id)
            self._stop_locked()
            return True


def run_ondemand_inference(request_payload):
    """Acquire GPU lock, unload Ollama, start Strata, run inference, and always tear down Strata."""
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    with LOCK_PATH.open('a+') as lock_file:
        logger.info('GPU 락 대기 중: %s', LOCK_PATH)
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        logger.info('GPU 락 획득 완료')
        proc = None
        pgid = None
        log_handle = None
        try:
            unload_ollama_models()

            if _is_port_open(STRATA_HOST, STRATA_PORT):
                raise RuntimeError(
                    f'포트 {STRATA_HOST}:{STRATA_PORT}가 이미 사용 중입니다. 기존 프로세스를 확인하세요.'
                )

            resolved_profile = _resolve_strata_profile(STRATA_PROFILE)
            cmd = [
                STRATA_BIN,
                'serve',
                '--profile', resolved_profile,
                '--host', STRATA_HOST,
                '--port', str(STRATA_PORT),
                '--offline',
                '--shutdown-timeout', '5',
            ]
            logger.info('Strata 온디맨드 기동: %s', ' '.join(cmd))
            log_handle = SERVE_LOG_PATH.open('w', encoding='utf-8')
            proc = subprocess.Popen(
                cmd,
                start_new_session=True,
                stdin=subprocess.DEVNULL,
                stdout=log_handle,
                stderr=subprocess.STDOUT,
                close_fds=True,
            )
            pgid = os.getpgid(proc.pid)
            logger.info('Strata 프로세스 시작됨 (pid=%s, pgid=%s)', proc.pid, pgid)

            model_id = _wait_for_strata_ready(proc, STARTUP_TIMEOUT)

            payload = dict(request_payload)
            if not payload.get('model') or str(payload.get('model')).lower() == 'auto':
                payload['model'] = model_id
            payload['stream'] = False

            t0 = time.monotonic()
            status, response_data = _post_chat_with_recovery(payload)
            elapsed = time.monotonic() - t0
            logger.info('Strata 추론 완료: HTTP %s (%.2fs)', status, elapsed)
            return status, response_data
        finally:
            if proc is not None:
                _terminate_process_group(proc, pgid)
            if log_handle is not None:
                log_handle.close()
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
            logger.info('GPU 락 해제 완료')


def main():
    parser = argparse.ArgumentParser(description='On-demand Strata Qwen4 inference runner')
    parser.add_argument('--stdin-json', action='store_true', help='Read OpenAI chat completion JSON payload from stdin')
    parser.add_argument('--prompt', help='Simple single-turn user prompt for quick CLI testing')
    parser.add_argument('--system', default='간결하게 한국어로 답하라.', help='System prompt when using --prompt')
    parser.add_argument('--temperature', type=float, default=0.0)
    parser.add_argument('--max-tokens', type=int, default=512)
    args = parser.parse_args()

    if args.stdin_json:
        raw = sys.stdin.read()
        if not raw.strip():
            raise SystemExit('stdin JSON payload가 비어 있습니다.')
        payload = json.loads(raw)
    elif args.prompt:
        payload = {
            'model': DEFAULT_MODEL_ID,
            'messages': [
                {'role': 'system', 'content': args.system},
                {'role': 'user', 'content': args.prompt},
            ],
            'temperature': args.temperature,
            'max_tokens': args.max_tokens,
            'chat_template_kwargs': {'enable_thinking': False},
        }
    else:
        parser.error('--stdin-json 또는 --prompt 중 하나를 지정하세요.')

    status, data = run_ondemand_inference(payload)
    if args.stdin_json:
        # Envelope with HTTP status so the bridge can mirror exact status codes.
        json.dump({'status': status, 'data': data}, sys.stdout, ensure_ascii=False)
        sys.stdout.write('\n')
        sys.stdout.flush()
    else:
        if status >= 400:
            logger.error('추론 실패 HTTP %s: %s', status, data)
            raise SystemExit(1)
        content = ((data.get('choices') or [{}])[0].get('message') or {}).get('content', '')
        print(content)


if __name__ == '__main__':
    main()
