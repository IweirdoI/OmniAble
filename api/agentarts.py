"""Dedicated authenticated surface for the fixed, synthetic AgentArts demo."""
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict

from src.integrations.agentarts.client import RuntimeConfig, RuntimeFailure, invoke_order
from src.integrations.agentarts.order_demo import Case


class OrderProbe(BaseModel):
    model_config = ConfigDict(extra='forbid')
    case: Case = 'discrepancy'


def create_router(runtime: RuntimeConfig | None) -> APIRouter:
    router = APIRouter(prefix='/agent/agentarts')

    @router.get('/status')
    def status():
        return {'enabled': runtime is not None}

    @router.post('/order-verification')
    def verify_order(payload: OrderProbe, request: Request):
        if runtime is None:
            raise HTTPException(status_code=503, detail='AgentArts 云端核验尚未配置。')
        if not getattr(request.state, 'api_authenticated', False):
            raise HTTPException(status_code=401, detail='AgentArts 云端核验需要网关认证。')
        try:
            return invoke_order(runtime, payload.case)
        except RuntimeFailure as exc:
            raise HTTPException(status_code=504 if exc.code == 'timeout' else 502, detail={
                'message': f'AgentArts 调用失败（{exc.code}）。',
                'code': exc.code, 'request_id': exc.request_id,
                'upstream_status': exc.upstream_status,
            }) from exc

    return router
