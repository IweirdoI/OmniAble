"""Print JSON evidence for the fixed OmniAble sample, without logging credentials."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from importlib.metadata import version
from pathlib import Path
from uuid import uuid4

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.integrations.agentarts.client import RuntimeConfig, RuntimeFailure, invoke_order
from src.integrations.agentarts.order_demo import Invocation, Result, verify_order

EXPECTED = {
    'discrepancy': ('needs_review', 1, [('quantity', 2, 3), ('amount_fen', 5600, 8400)]),
    'match': ('matched', 1, []),
    'missing_source': ('missing_source', None, []),
    'stale_source': ('stale_source', 1, []),
}


def evidence(result: Result) -> dict:
    actual = (result.status, result.source_version, [
        (item.field, item.before, item.after) for item in result.differences
    ])
    return {'case': result.case, 'passed': actual == EXPECTED[result.case],
            'status': result.status, 'request_id': result.request_id, 'run_id': result.run_id}


async def local_cases(sdk: bool) -> dict:
    if not sdk:
        cases = [evidence(await verify_order(Invocation(request_id=uuid4().hex, case=case)))
                 for case in EXPECTED]
        return {'layer': 'local_langgraph', 'cases': cases}

    from src.integrations.agentarts.runtime import app

    cases = []
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url='http://runtime.test') as client:
        ping = await client.get('/ping')
        for case in EXPECTED:
            request = Invocation(request_id=uuid4().hex, case=case)
            response = await client.post('/invocations', json=request.model_dump(), headers={
                'x-hw-agentarts-session-id': request.request_id,
            })
            response.raise_for_status()
            result = Result.model_validate(response.json())
            record = evidence(result)
            record['passed'] &= result.request_id == request.request_id and result.case == case
            cases.append(record)
    return {'layer': 'local_sdk', 'sdk_version': version('agentarts-sdk'),
            'ping_status': ping.status_code, 'cases': cases}


def live_cases() -> dict:
    runtime = RuntimeConfig.from_env()
    cases = []
    for case in EXPECTED:
        try:
            data = invoke_order(runtime, case)
            cases.append({**evidence(Result.model_validate(data['result'])),
                          'platform_request_id': data['platform_request_id']})
        except RuntimeFailure as exc:
            cases.append({'case': case, 'passed': False, 'code': exc.code,
                          'request_id': exc.request_id, 'upstream_status': exc.upstream_status})
            break  # avoid additional billable requests after an upstream failure
    return {'layer': 'live_runtime', 'cases': cases}


def model_probe() -> dict:
    key = os.getenv('AGENTARTS_MAAS_API_KEY', '').strip()
    model = os.getenv('AGENTARTS_MAAS_MODEL', '').strip()
    if not key or not model:
        raise RuntimeError('需要 AGENTARTS_MAAS_API_KEY 和 AGENTARTS_MAAS_MODEL。')
    endpoint = 'https://api.modelarts-maas.com/openai/v1/chat/completions'
    tool = {
        'type': 'function', 'function': {
            'name': 'lookup_demo_order', 'description': '读取指定编号的虚构订单。',
            'parameters': {
                'type': 'object', 'properties': {'order_id': {'type': 'string'}},
                'required': ['order_id'], 'additionalProperties': False,
            },
        },
    }
    result = {'layer': 'live_maas', 'case': 'function_call', 'passed': False}
    try:
        with httpx.Client(timeout=20, trust_env=False, follow_redirects=False) as client:
            response = client.post(endpoint, headers={'Authorization': f'Bearer {key}'}, json={
                'model': model, 'max_tokens': 256, 'tools': [tool],
                'messages': [{'role': 'user', 'content': '使用 lookup_demo_order 查询虚构订单 DEMO-01。'}],
            })
            response.raise_for_status()
        calls = response.json()['choices'][0]['message']['tool_calls']
        function = calls[0]['function']
        result['passed'] = (len(calls) == 1 and function['name'] == 'lookup_demo_order'
                            and json.loads(function['arguments']) == {'order_id': 'DEMO-01'})
    except httpx.HTTPStatusError as exc:
        result['upstream_status'] = exc.response.status_code
    except (httpx.RequestError, KeyError, TypeError, IndexError, ValueError):
        result['code'] = 'no_verified_tool_call'
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--sdk-local', action='store_true', help='Test local SDK ASGI endpoints.')
    mode.add_argument('--runtime', action='store_true', help='Invoke the configured cloud Runtime (up to four requests).')
    mode.add_argument('--model', action='store_true', help='Make one real MaaS function-calling request.')
    args = parser.parse_args()
    try:
        if args.model:
            report = model_probe()
            passed = report['passed']
        else:
            report = live_cases() if args.runtime else asyncio.run(local_cases(args.sdk_local))
            passed = len(report['cases']) == len(EXPECTED) and all(c['passed'] for c in report['cases'])
            passed = passed and report.get('ping_status', 200) == 200
    except (RuntimeError, ImportError, httpx.HTTPError, ValueError) as exc:
        # Report only the type, never raw upstream messages or credential values.
        report = {'error': type(exc).__name__,
                  'mode': 'runtime' if args.runtime else 'model' if args.model else 'local'}
        passed = False
    print(json.dumps({'passed': passed, **report}, ensure_ascii=False, indent=2))
    return 0 if passed else 1


if __name__ == '__main__':
    raise SystemExit(main())
