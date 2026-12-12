"""Submit M1 subtitles over MCP with bounded retries and durable receipt lookup."""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from mcp import ClientSession, types
from mcp.client.streamable_http import httpx2, streamable_http_client
from mcp.shared.exceptions import MCPError

from perihelion.config import get_settings

from .workflow import subtitle_payload_hash

_TRANSIENT_HTTP = {408, 429, 500, 502, 503, 504}
_SUBMIT = "submit_m1_subtitles"
_QUERY = "get_m1_subtitle_request"


class RetryableDeliveryError(Exception):
    """The caller can retry this operation using the same request ID."""


def _is_transient(exc: BaseException) -> bool:
    if isinstance(exc, BaseExceptionGroup):
        return all(_is_transient(cause) for cause in exc.exceptions)
    if isinstance(exc, MCPError):
        return exc.code in {types.REQUEST_TIMEOUT, types.CONNECTION_CLOSED}
    return isinstance(
        exc,
        (TimeoutError, httpx2.TimeoutException, httpx2.NetworkError, httpx2.RemoteProtocolError),
    )


async def _call(endpoint: str, token: str, name: str, args: dict[str, Any]) -> dict[str, Any]:
    post_error: int | None = None

    async def record_http_error(response: httpx2.Response) -> None:
        nonlocal post_error
        if response.request.method == "POST" and response.status_code >= 400:
            post_error = response.status_code

    try:
        async with asyncio.timeout(12):
            async with (
                httpx2.AsyncClient(
                    headers={"Authorization": f"Bearer {token}"},
                    event_hooks={"response": [record_http_error]},
                    timeout=10,
                ) as client,
                streamable_http_client(endpoint, http_client=client) as (
                    reader,
                    writer,
                ),
                ClientSession(reader, writer) as session,
            ):
                await session.initialize()
                result = await session.call_tool(name, args)
    except Exception as exc:
        if post_error is not None:
            if post_error in _TRANSIENT_HTTP:
                raise RetryableDeliveryError(f"temporary HTTP {post_error}") from exc
            raise ValueError(f"MCP endpoint returned HTTP {post_error}") from exc
        if _is_transient(exc):
            raise RetryableDeliveryError("MCP connection interrupted or timed out") from exc
        raise ValueError(f"MCP tool call failed: {exc}") from exc
    if result.is_error:
        message = " ".join(
            item.text for item in result.content if isinstance(item, types.TextContent)
        )
        if "M1_RETRYABLE_BUSY:" in message:
            raise RetryableDeliveryError(message)
        raise ValueError(message or "MCP tool returned an error")
    if result.structured_content is None:
        raise ValueError("MCP tool returned no structured response")
    return result.structured_content


async def deliver(
    call: Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]],
    payload: dict[str, Any],
    *,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> dict[str, Any]:
    request_id = payload.get("request_id")
    if not request_id:
        raise ValueError("subtitle delivery requires a stable request_id")
    query = {
        "project_id": payload["project_id"],
        "request_id": request_id,
        "expected_payload_hash": subtitle_payload_hash(
            payload["project_id"],
            payload["audio_sha256"],
            payload["expected_revision"],
            payload["srt_text"],
        ),
    }
    for attempt in range(4):
        try:
            if attempt:
                status = await call(_QUERY, query)
                if status["status"] == "committed":
                    return status["receipt"]
            return await call(_SUBMIT, payload)
        except RetryableDeliveryError:
            if attempt < 3:
                # Equal failures should spread out over the whole exponential window.
                await sleep(random.uniform(0, min(8.0, 0.5 * 2**attempt)))
    try:
        status = await call(_QUERY, query)
        if status["status"] == "committed":
            return status["receipt"]
    except RetryableDeliveryError:
        pass
    raise ValueError(
        f"submission outcome unknown for request_id {request_id}. "
        "Query the request or retry the original payload with the same request_id."
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Deliver reviewed SRT to an M1 MCP endpoint")
    parser.add_argument("--endpoint", required=True, help="Streamable HTTP MCP endpoint")
    parser.add_argument("payload", type=Path, help="JSON with all submit_m1_subtitles arguments")
    args = parser.parse_args()
    try:
        payload = json.loads(args.payload.read_text(encoding="utf-8-sig"))
        token = get_settings().api_token

        async def call(name: str, parameters: dict[str, Any]) -> dict[str, Any]:
            return await _call(args.endpoint, token, name, parameters)

        result = asyncio.run(deliver(call, payload))
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(2) from None
    print(json.dumps(result, ensure_ascii=True, indent=2))


if __name__ == "__main__":
    main()
