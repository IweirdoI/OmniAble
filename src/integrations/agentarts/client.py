"""Server-side AgentArts Runtime connection for the order demo."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
from pydantic import ValidationError

from src.integrations.agentarts.order_demo import Case, Invocation, Result


@dataclass(frozen=True)
class RuntimeConfig:
    url: str
    api_key: str = field(repr=False)

    @classmethod
    def from_env(cls):
        url = os.getenv('AGENTARTS_RUNTIME_URL', '').strip()
        api_key = os.getenv('AGENTARTS_RUNTIME_API_KEY', '').strip()
        if not url or not api_key:
            raise RuntimeError('AgentArts 需要 AGENTARTS_RUNTIME_URL 和 AGENTARTS_RUNTIME_API_KEY。')
        try:
            parts = urlsplit(url)
            valid = (
                parts.scheme == 'https' and parts.hostname is not None
                and parts.hostname.endswith('.huaweicloud-agentarts.com')
                and parts.port in (None, 443) and parts.username is None and parts.password is None
                and not parts.query and not parts.fragment
                and re.fullmatch(r'/runtimes/[a-zA-Z0-9_-]+/invocations', parts.path)
            )
        except ValueError:
            valid = False
        if not valid or any(c.isspace() for c in url):
            raise RuntimeError('AGENTARTS_RUNTIME_URL 必须是控制台提供的 HTTPS Runtime 调用地址。')
        if not re.fullmatch(r'[!-~]+', api_key):
            raise RuntimeError('AGENTARTS_RUNTIME_API_KEY 格式无效。')
        return cls(url, api_key)


def execution_profile() -> RuntimeConfig | None:
    profile = os.getenv('AGENT_EXECUTION_PROFILE', 'local').strip().lower()
    if profile == 'local':
        return None
    if profile != 'agentarts':
        raise RuntimeError('AGENT_EXECUTION_PROFILE 仅支持 local 或 agentarts。')
    runtime = RuntimeConfig.from_env()
    if not os.getenv('API_AUTH_TOKEN', '').strip():
        raise RuntimeError('AgentArts 网关需要 API_AUTH_TOKEN。')
    return runtime


class RuntimeFailure(Exception):
    def __init__(self, code: str, request_id: str, upstream_status: int | None = None):
        super().__init__(code)
        self.code = code
        self.request_id = request_id
        self.upstream_status = upstream_status


def invoke_order(config: RuntimeConfig, case: Case, *, transport=None) -> dict:
    request = Invocation(request_id=uuid4().hex, case=case)
    try:
        with httpx.Client(timeout=15, trust_env=False, follow_redirects=False, transport=transport) as client:
            with client.stream('POST', config.url, json=request.model_dump(), headers={
                'Authorization': f'Bearer {config.api_key}',
                'x-hw-agentarts-session-id': request.request_id,
            }) as response:
                response.raise_for_status()
                body = bytearray()
                for chunk in response.iter_bytes(chunk_size=8192):
                    body.extend(chunk)
                    if len(body) > 32768:
                        raise RuntimeFailure('invalid_response', request.request_id)
                trace = response.headers.get('x-request-id')
        result = Result.model_validate_json(body)
        if result.request_id != request.request_id or result.case != case:
            raise RuntimeFailure('invalid_response', request.request_id)
    except httpx.TimeoutException as exc:
        raise RuntimeFailure('timeout', request.request_id) from exc
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        code = {401: 'auth', 403: 'auth', 404: 'runtime_not_found', 429: 'quota_or_rate_limit'}
        raise RuntimeFailure(code.get(status, 'upstream_error'), request.request_id, status) from exc
    except httpx.RequestError as exc:
        raise RuntimeFailure('unreachable', request.request_id) from exc
    except ValidationError as exc:
        raise RuntimeFailure('invalid_response', request.request_id) from exc
    return {
        'provider': 'agentarts',
        'result': result.model_dump(),
        'platform_request_id': trace if trace and re.fullmatch(r'[a-zA-Z0-9_-]{1,128}', trace) else None,
    }
