"""Contract tests for the hosted demo; cloud responses are synthetic."""
import json

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from api import agentarts
from src.integrations.agentarts.client import (
    RuntimeConfig, RuntimeFailure, execution_profile, invoke_order,
)
from src.integrations.agentarts.order_demo import Invocation, verify_order

URL = 'https://example.cn-southwest-2.huaweicloud-agentarts.com/runtimes/demo/invocations'


def test_profile_fails_closed(monkeypatch):
    monkeypatch.setenv('AGENT_EXECUTION_PROFILE', 'agentarts')
    monkeypatch.delenv('AGENTARTS_RUNTIME_URL', raising=False)
    monkeypatch.delenv('AGENTARTS_RUNTIME_API_KEY', raising=False)
    with pytest.raises(RuntimeError, match='AGENTARTS_RUNTIME_URL'):
        execution_profile()
    monkeypatch.setenv('AGENTARTS_RUNTIME_URL', URL)
    monkeypatch.setenv('AGENTARTS_RUNTIME_API_KEY', 'synthetic-key')
    monkeypatch.delenv('API_AUTH_TOKEN', raising=False)
    with pytest.raises(RuntimeError, match='API_AUTH_TOKEN'):
        execution_profile()
    monkeypatch.setenv('API_AUTH_TOKEN', 'synthetic-gateway-token')
    assert execution_profile() == RuntimeConfig(URL, 'synthetic-key')
    assert 'synthetic-key' not in repr(execution_profile())
    monkeypatch.setenv('AGENT_EXECUTION_PROFILE', 'local')
    assert execution_profile() is None


@pytest.mark.parametrize('url', [URL.replace('https:', 'http:'), URL + '?key=secret',
                                 URL.replace('.com/', '.com.example.net/'),
                                 URL.replace('https://', 'https://user:pwd@')])
def test_runtime_address_is_restricted(url, monkeypatch):
    monkeypatch.setenv('AGENTARTS_RUNTIME_URL', url)
    monkeypatch.setenv('AGENTARTS_RUNTIME_API_KEY', 'synthetic-key')
    with pytest.raises(RuntimeError, match='调用地址'):
        RuntimeConfig.from_env()


@pytest.mark.asyncio
async def test_order_result_is_traceable_to_shared_fixture():
    result = await verify_order(Invocation(request_id='a'*32))
    assert result.status == 'needs_review'
    assert result.source_version == 1
    assert [(d.field, d.before, d.after) for d in result.differences] == [
        ('quantity', 2, 3), ('amount_fen', 5600, 8400),
    ]


def test_gateway_payload_and_request_correlation():
    def respond(request):
        payload = json.loads(request.content)
        assert set(payload) == {'case', 'request_id'}
        assert request.headers['authorization'] == 'Bearer synthetic-key'
        assert request.headers['x-hw-agentarts-session-id'] == payload['request_id']
        return httpx.Response(200, headers={'x-request-id': 'platform-id'}, json={
            **payload, 'protocol': 'omniable.order-verification.v1',
            'run_id': 'b'*32, 'status': 'matched', 'order_id': 'DEMO-01',
            'source_version': 1, 'differences': [],
        })
    result = invoke_order(RuntimeConfig(URL, 'synthetic-key'), 'match',
                          transport=httpx.MockTransport(respond))
    assert result['provider'] == 'agentarts'
    assert result['platform_request_id'] == 'platform-id'
    assert result['result']['status'] == 'matched'


@pytest.mark.parametrize(('status', 'code'), [(302, 'upstream_error'), (403, 'auth'),
                                              (429, 'quota_or_rate_limit'), (200, 'invalid_response')])
def test_gateway_failures_never_redirect_or_return_local_result(status, code):
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(status, headers={'location': 'https://other.example'},
                              json={'error': 'upstream text'})

    with pytest.raises(RuntimeFailure) as exc:
        invoke_order(RuntimeConfig(URL, 'synthetic-key'), 'match',
                     transport=httpx.MockTransport(respond))
    assert exc.value.code == code
    assert len(requests) == 1


def test_route_requires_auth_and_rejects_uploaded_order(monkeypatch):
    app = FastAPI()
    app.include_router(agentarts.create_router(RuntimeConfig(URL, 'synthetic-key')))

    @app.middleware('http')
    async def authenticate(request: Request, call_next):
        request.state.api_authenticated = request.headers.get('authorization') == 'Bearer test'
        return await call_next(request)

    def fail(config, case):
        raise RuntimeFailure('timeout', 'c'*32)

    monkeypatch.setattr(agentarts, 'invoke_order', fail)
    with TestClient(app) as client:
        route = '/agent/agentarts/order-verification'
        assert client.post(route, json={}).status_code == 401
        auth = {'authorization': 'Bearer test'}
        assert client.post(route, headers=auth, json={'order': 'private'}).status_code == 422
        response = client.post(route, headers=auth, json={'case': 'match'})
        assert response.status_code == 504
        assert response.json()['detail']['request_id'] == 'c'*32
