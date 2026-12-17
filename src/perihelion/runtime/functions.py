"""Provider-neutral function calling. Only one advisory choice can cross this boundary."""

from typing import Literal

from .agents import Advice
from .context import Context
from .models import Model


class FunctionCall(Model):
    type: Literal["function_call"]
    name: Literal["choose_action"]
    arguments: str


def definition(ctx):
    ctx = Context.model_validate(ctx)
    if not ctx.allowed_actions:
        raise ValueError("no action available")
    schema = Advice.model_json_schema()
    schema["properties"]["action"]["enum"] = ctx.allowed_actions
    return {
        "type": "function",
        "name": "choose_action",
        "description": "Propose one allowed action for host validation.",
        "strict": True,
        "parameters": schema,
    }


def parse(ctx, raw):
    call = FunctionCall.model_validate(raw)
    answer = Advice.model_validate_json(call.arguments)
    if answer.action not in ctx.allowed_actions:
        raise ValueError("ungranted action")
    return answer


def function_invoker(complete):
    """Adapt an async host callback returning one normalized function call for CodexAdapter."""

    async def invoke(ctx):
        response = await complete(ctx.model_dump(), [definition(ctx)])
        return parse(ctx, response)

    return invoke
