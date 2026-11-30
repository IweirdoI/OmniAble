"""Read-only AgentArts workload for the repository's synthetic order practice."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Literal, TypedDict
from uuid import uuid4

from langgraph.graph import END, START, StateGraph
from pydantic import BaseModel, ConfigDict, Field

_SAMPLE_PATH = Path(__file__).resolve().parents[3] / 'frontend/src/order-practice-sample.json'
SAMPLE = json.loads(_SAMPLE_PATH.read_text(encoding='utf-8'))
Case = Literal['discrepancy', 'match', 'missing_source', 'stale_source']


class Invocation(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    request_id: str = Field(pattern=r'^[a-f0-9]{32}$')
    case: Case = 'discrepancy'


class Difference(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    field: Literal['product', 'quantity', 'unit_price_fen', 'amount_fen']
    before: str | int
    after: str | int


class Result(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    protocol: Literal['omniable.order-verification.v1']
    request_id: str = Field(pattern=r'^[a-f0-9]{32}$')
    run_id: str = Field(pattern=r'^[a-f0-9]{32}$')
    case: Case
    status: Literal['matched', 'needs_review', 'missing_source', 'stale_source']
    order_id: Literal['DEMO-01']
    source_version: int | None
    differences: list[Difference] = Field(max_length=4)


class OrderState(TypedDict, total=False):
    case: Case
    expected_source_version: int
    source: dict | None
    draft: dict
    status: str
    source_version: int | None
    differences: list[dict]


def load_sources(state: OrderState) -> OrderState:
    case = state['case']
    source = SAMPLE['source'] if case != 'missing_source' else None
    draft = SAMPLE['source']['fields'] if case == 'match' else SAMPLE['draft']['fields']
    expected_version = SAMPLE['source']['version'] - int(case == 'stale_source')
    return {'source': source, 'draft': draft, 'expected_source_version': expected_version}


def verify_fields(state: OrderState) -> OrderState:
    source = state['source']
    if source is None:
        return {'status': 'missing_source', 'source_version': None, 'differences': []}
    version = source['version']
    if state['expected_source_version'] != version:
        return {'status': 'stale_source', 'source_version': version, 'differences': []}
    fields = source['fields']
    if fields['quantity'] * fields['unit_price_fen'] != fields['amount_fen']:
        raise ValueError('Synthetic confirmation source has inconsistent totals')
    draft = state['draft']
    differences = [
        {'field': field, 'before': draft[field], 'after': confirmed}
        for field, confirmed in fields.items() if draft[field] != confirmed
    ]
    return {'status': 'needs_review' if differences else 'matched',
            'source_version': version, 'differences': differences}


builder = StateGraph(OrderState)
builder.add_node('load_sources', load_sources)
builder.add_node('verify_fields', verify_fields)
builder.add_edge(START, 'load_sources')
builder.add_edge('load_sources', 'verify_fields')
builder.add_edge('verify_fields', END)
graph = builder.compile()


async def verify_order(request: Invocation) -> Result:
    state = await graph.ainvoke({'case': request.case})
    return Result(protocol='omniable.order-verification.v1', request_id=request.request_id,
                  run_id=uuid4().hex, case=request.case, order_id=SAMPLE['order_id'],
                  status=state['status'], source_version=state['source_version'],
                  differences=state['differences'])
