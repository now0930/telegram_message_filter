"""Unified async LLM client supporting OpenAI-compatible (Strata, etc.) and Ollama backends."""
import asyncio
from contextlib import asynccontextmanager
import json
import logging
import os
import re
import uuid

import httpx

logger = logging.getLogger(__name__)

DEFAULT_OLLAMA_MODEL = 'hf.co/sky7350/Mica-v0.1-4B:Q5_K_M'
DEFAULT_OLLAMA_HOST = 'http://ollama:11434'
DEFAULT_OPENAI_BASE_URL = 'http://host.docker.internal:8080/v1'
DEFAULT_LLM_TIMEOUT = 180.0

_THINK_BLOCK_RE = re.compile(r'<think>.*?</think>', re.DOTALL | re.IGNORECASE)
_CODE_FENCE_RE = re.compile(r'^```(?:json)?\s*\n?(.*?)\n?```$', re.DOTALL | re.IGNORECASE)


class _ChatMessage(dict):
    """Dict-like chat message also supporting attribute access (.content)."""

    @property
    def content(self):
        return self['content']


class _ChatResponse(dict):
    """Dict-like chat response also supporting attribute access (.message.content)."""

    @property
    def message(self):
        return self['message']


def make_chat_response(content):
    return _ChatResponse(message=_ChatMessage(content=content))


def strip_thinking(text):
    cleaned = _THINK_BLOCK_RE.sub('', text)
    if '</think>' in cleaned:
        cleaned = cleaned.split('</think>', 1)[1]
    return cleaned.strip()


def extract_json_text(text):
    """Extract a JSON object/value string from model output, stripping think tags and code fences."""
    cleaned = strip_thinking(text)
    if not cleaned:
        raise ValueError('모델 응답이 비어 있습니다.')
    fence_match = _CODE_FENCE_RE.match(cleaned)
    if fence_match:
        cleaned = fence_match.group(1).strip()
    try:
        json.loads(cleaned)
        return cleaned
    except json.JSONDecodeError:
        pass
    decoder = json.JSONDecoder()
    for index, ch in enumerate(cleaned):
        if ch in '{[':
            try:
                _, end = decoder.raw_decode(cleaned, index)
                return cleaned[index:end]
            except json.JSONDecodeError:
                continue
    raise ValueError(f'응답에서 유효한 JSON을 찾지 못했습니다: {cleaned[:200]}')


def _normalize_base_url(url):
    base = url.strip().rstrip('/')
    if base.endswith('/chat/completions'):
        base = base[:-len('/chat/completions')]
    if not base.endswith('/v1'):
        base = base + '/v1'
    return base


def _with_schema_instruction(messages, schema):
    if not isinstance(schema, dict):
        return messages
    schema_text = json.dumps(schema, ensure_ascii=False, separators=(',', ':'))
    instruction = (
        '\n\n[출력 형식 규칙]\n'
        '반드시 아래 JSON Schema를 정확히 따르는 단일 JSON 객체만 출력하라. '
        '설명, 마크다운 코드블록(```), <think> 태그 등 JSON 외의 텍스트는 절대 출력하지 마라.\n'
        f'JSON Schema: {schema_text}'
    )
    updated = [dict(m) for m in messages]
    if updated and updated[0].get('role') == 'system':
        updated[0]['content'] = str(updated[0].get('content', '')) + instruction
    else:
        updated.insert(0, {'role': 'system', 'content': instruction.strip()})
    return updated


def get_llm_backend():
    backend = os.getenv('LLM_BACKEND', '').strip().lower()
    if backend:
        if backend not in ('openai', 'ollama'):
            raise ValueError(f'지원하지 않는 LLM_BACKEND입니다: {backend} (openai 또는 ollama)')
        return backend
    if (
        os.getenv('LLM_UNIX_SOCKET', '').strip()
        or os.getenv('LLM_BASE_URL', '').strip()
        or os.getenv('OPENAI_BASE_URL', '').strip()
    ):
        return 'openai'
    return 'ollama'


def get_llm_model():
    backend = get_llm_backend()
    if backend == 'openai':
        return (
            os.getenv('LLM_MODEL', '').strip()
            or os.getenv('OPENAI_MODEL', '').strip()
            or 'auto'
        )
    return (
        os.getenv('LLM_MODEL', '').strip()
        or os.getenv('OLLAMA_MODEL', '').strip()
        or DEFAULT_OLLAMA_MODEL
    )


def get_llm_timeout():
    raw = os.getenv('LLM_TIMEOUT', '').strip()
    if raw:
        return float(raw)
    return DEFAULT_LLM_TIMEOUT if get_llm_backend() == 'openai' else 90.0


class OpenAICompatibleClient:
    """Async OpenAI-compatible chat client matching ollama.AsyncClient.chat() interface."""

    def __init__(self, base_url, api_key='', timeout=DEFAULT_LLM_TIMEOUT, enable_thinking=False, unix_socket=''):
        self.base_url = _normalize_base_url(base_url)
        self.unix_socket = unix_socket.strip()
        self.api_key = api_key.strip()
        self.timeout = timeout
        self.enable_thinking = enable_thinking
        headers = {'Content-Type': 'application/json', 'Connection': 'close'}
        if self.api_key:
            headers['Authorization'] = f'Bearer {self.api_key}'
        limits = httpx.Limits(max_keepalive_connections=0)
        transport = httpx.AsyncHTTPTransport(uds=self.unix_socket, limits=limits) if self.unix_socket else None
        self._http = httpx.AsyncClient(
            base_url=self.base_url,
            headers=headers,
            timeout=timeout,
            limits=limits,
            transport=transport,
        )
        self._resolved_model = None
        self._use_chat_template_kwargs = True
        self._response_format_mode = 'json_schema'  # 'json_schema' -> 'json_object' -> 'none'
        self._active_session_id = None

    async def close(self):
        if self._active_session_id:
            await self._end_session(self._active_session_id)
            self._active_session_id = None
        await self._http.aclose()

    async def _end_session(self, session_id):
        if not self.unix_socket or not session_id:
            return
        try:
            await self._http.post('/session/end', headers={'X-Strata-Session': session_id}, timeout=20.0)
        except Exception as exc:
            logger.warning('온디맨드 세션(%s) 종료 요청 실패: %s', session_id, exc)

    @asynccontextmanager
    async def session(self):
        """Keep one on-demand Strata instance alive for a message's LLM calls, then tear down immediately."""
        if not self.unix_socket or self._active_session_id is not None:
            yield
            return
        session_id = uuid.uuid4().hex[:12]
        self._active_session_id = session_id
        try:
            yield
        finally:
            self._active_session_id = None
            await self._end_session(session_id)

    async def _resolve_model(self, model):
        if model and model.lower() != 'auto':
            return model
        if self._resolved_model:
            return self._resolved_model
        response = await self._http.get('/models')
        response.raise_for_status()
        payload = response.json()
        models = payload.get('data') if isinstance(payload, dict) else None
        if isinstance(models, list) and models:
            first = models[0]
            model_id = first.get('id') if isinstance(first, dict) else None
            if isinstance(model_id, str) and model_id.strip():
                self._resolved_model = model_id.strip()
                logger.info('OpenAI 호환 서버 모델 자동 감지: %s (%s)', self._resolved_model, self.base_url)
                return self._resolved_model
        raise RuntimeError(
            f'{self.base_url}/models 에서 활성 모델을 찾지 못했습니다. '
            'LLM_MODEL 환경변수를 직접 지정하세요.'
        )

    def _build_payload(self, model, messages, options, think, schema, *,
                       allow_response_format=True, allow_thinking_override=True,
                       temperature_override=None):
        effective_messages = _with_schema_instruction(messages, schema) if schema else messages
        payload = {
            'model': model,
            'messages': effective_messages,
            'stream': False,
        }
        options = options or {}
        if temperature_override is not None:
            payload['temperature'] = temperature_override
        elif 'temperature' in options:
            payload['temperature'] = options['temperature']
        if 'num_predict' in options:
            # Allow enough headroom in case the server ignores enable_thinking=false.
            payload['max_tokens'] = max(int(options['num_predict']), 512)
        else:
            env_max_tokens = os.getenv('LLM_MAX_TOKENS', '').strip()
            if env_max_tokens:
                payload['max_tokens'] = int(env_max_tokens)

        use_thinking = self.enable_thinking if think is None else bool(think)
        if allow_thinking_override and not use_thinking and self._use_chat_template_kwargs:
            payload['chat_template_kwargs'] = {'enable_thinking': False}

        if allow_response_format and isinstance(schema, dict):
            if self._response_format_mode == 'json_schema':
                payload['response_format'] = {
                    'type': 'json_schema',
                    'json_schema': {'name': 'response', 'strict': True, 'schema': schema},
                }
            elif self._response_format_mode == 'json_object':
                payload['response_format'] = {'type': 'json_object'}
        return payload

    def _downgrade_compatibility(self, payload):
        if 'chat_template_kwargs' in payload and self._use_chat_template_kwargs:
            self._use_chat_template_kwargs = False
            logger.info('서버가 chat_template_kwargs를 지원하지 않아 제외하고 재시도합니다.')
            return True
        if 'response_format' in payload:
            if self._response_format_mode == 'json_schema':
                self._response_format_mode = 'json_object'
                logger.info('서버가 json_schema response_format을 지원하지 않아 json_object로 재시도합니다.')
                return True
            if self._response_format_mode == 'json_object':
                self._response_format_mode = 'none'
                logger.info('서버가 response_format을 지원하지 않아 프롬프트 기반 JSON 출력으로 재시도합니다.')
                return True
        return False

    async def chat(self, model, messages, options=None, think=None, format=None, **_extra):
        resolved_model = await self._resolve_model(model)
        transient_attempts = 0
        allow_response_format = True
        allow_thinking_override = True
        temperature_override = None
        while True:
            payload = self._build_payload(
                resolved_model, messages, options, think, format,
                allow_response_format=allow_response_format,
                allow_thinking_override=allow_thinking_override,
                temperature_override=temperature_override,
            )
            req_headers = {'X-Strata-Session': self._active_session_id} if self._active_session_id else None
            try:
                response = await self._http.post('/chat/completions', json=payload, headers=req_headers)
            except httpx.TransportError as exc:
                if transient_attempts < 2:
                    transient_attempts += 1
                    delay = 2 * transient_attempts
                    logger.warning('LLM 연결 오류(%s), %s초 후 재시도 (%d/2)', exc, delay, transient_attempts)
                    await asyncio.sleep(delay)
                    continue
                raise
            if response.status_code in (400, 422) and self._downgrade_compatibility(payload):
                continue
            if response.status_code == 502 and 'structured_output_failed' in response.text and allow_response_format:
                logger.warning(
                    '서버 structured_output_failed(502) 발생 — response_format 없이 프롬프트 기반 JSON 추출로 재시도합니다.'
                )
                allow_response_format = False
                temperature_override = 0.1
                continue
            if response.status_code in (502, 503, 504):
                body_preview = response.text[:300]
                if transient_attempts < 2:
                    transient_attempts += 1
                    delay = 2 * transient_attempts
                    logger.warning(
                        'LLM 서버 일시 오류 HTTP %s (%s), %s초 후 재시도 (%d/2)',
                        response.status_code, body_preview, delay, transient_attempts,
                    )
                    await asyncio.sleep(delay)
                    continue
                logger.error('LLM 서버 오류 HTTP %s: %s', response.status_code, body_preview)
            response.raise_for_status()
            data = response.json()

            choices = data.get('choices') if isinstance(data, dict) else None
            if not isinstance(choices, list) or not choices:
                raise ValueError(f'OpenAI 호환 응답에 choices가 없습니다: {str(data)[:300]}')
            message = choices[0].get('message') or {}
            content = message.get('content')
            if not isinstance(content, str) or not content.strip():
                if allow_thinking_override:
                    logger.warning('모델이 빈 응답을 반환해 thinking 제어 없이 1회 재시도합니다.')
                    allow_thinking_override = False
                    allow_response_format = False
                    temperature_override = 0.1
                    continue
                has_reasoning = bool(message.get('reasoning_content'))
                hint = ' (reasoning_content만 반환됨 - max_tokens 상향 또는 thinking 비활성화 필요)' if has_reasoning else ''
                raise ValueError(f'모델이 빈 응답을 반환했습니다{hint}.')

            if isinstance(format, dict):
                try:
                    content = extract_json_text(content)
                except ValueError:
                    if allow_thinking_override:
                        logger.warning('JSON 추출 실패로 thinking 제어 없이 1회 재시도합니다.')
                        allow_thinking_override = False
                        allow_response_format = False
                        temperature_override = 0.1
                        continue
                    raise
            else:
                content = strip_thinking(content)
            return make_chat_response(content)


def create_llm_client():
    """Create the configured async LLM client (OpenAI-compatible or Ollama)."""
    backend = get_llm_backend()
    timeout = get_llm_timeout()
    if backend == 'openai':
        unix_socket = os.getenv('LLM_UNIX_SOCKET', '').strip()
        base_url = (
            os.getenv('LLM_BASE_URL', '').strip()
            or os.getenv('OPENAI_BASE_URL', '').strip()
            or ('http://strata-ondemand/v1' if unix_socket else DEFAULT_OPENAI_BASE_URL)
        )
        api_key = os.getenv('LLM_API_KEY', '').strip() or os.getenv('OPENAI_API_KEY', '').strip()
        enable_thinking = os.getenv('LLM_ENABLE_THINKING', 'false').strip().lower() == 'true'
        if unix_socket:
            logger.info('LLM 백엔드: openai 호환 온디맨드 UDS (%s, timeout=%ss)', unix_socket, timeout)
        else:
            logger.info('LLM 백엔드: openai 호환 (%s, timeout=%ss)', _normalize_base_url(base_url), timeout)
        return OpenAICompatibleClient(
            base_url=base_url,
            api_key=api_key,
            timeout=timeout,
            enable_thinking=enable_thinking,
            unix_socket=unix_socket,
        )

    from ollama import AsyncClient
    host = os.getenv('OLLAMA_HOST', DEFAULT_OLLAMA_HOST)
    logger.info('LLM 백엔드: ollama (%s, timeout=%ss)', host, timeout)
    return AsyncClient(host=host, timeout=timeout)
