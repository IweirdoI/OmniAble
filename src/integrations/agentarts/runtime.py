"""AgentArts SDK entrypoint. Install using the isolated deployment dependencies."""
from agentarts.sdk import AgentArtsRuntimeApp
from pydantic import ValidationError

from src.integrations.agentarts.order_demo import Invocation, verify_order

app = AgentArtsRuntimeApp(max_concurrency=4)


@app.entrypoint
async def invoke(payload):
    try:
        request = Invocation.model_validate(payload)
    except ValidationError:
        return {'error': 'invalid_order_demo_request'}
    result = await verify_order(request)
    return result.model_dump()
