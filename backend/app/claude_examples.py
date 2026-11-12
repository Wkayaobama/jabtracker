"""Working examples for AI / chat features in this app.

Cookbook of Anthropic SDK calls for the 95% of needs a generated app has:
  - non-streaming chat
  - streaming chat (server-sent events to the browser)
  - vision (images in messages)
  - tool use (function calling)
  - structured JSON output via tool use
  - multi-turn conversations

Auth: barebones. `get_client()` reads `ANTHROPIC_API_KEY` (via
`settings.anthropic_api_key`) and constructs an `AsyncAnthropic` that
talks directly to `api.anthropic.com`. No gateway, no proxy.

Model selection: `settings.ai_model` defaults to "claude-sonnet-4-6".
Override per-call if a specific request needs Opus for reasoning or
Haiku for high-volume simple tasks.
"""
from __future__ import annotations

import json
import os
from typing import Any, AsyncIterator, Optional

from anthropic import AsyncAnthropic

from app.config import settings


# ---------------------------------------------------------------------------
# Single shared client. The SDK handles connection pooling internally.
# ---------------------------------------------------------------------------

_client: Optional[AsyncAnthropic] = None


def get_client() -> AsyncAnthropic:
    """Construct (once) the AI client.

    Reads `ANTHROPIC_API_KEY` (via `settings.anthropic_api_key`, which
    pydantic-settings populates from `.env` and process env). Talks
    directly to `api.anthropic.com`.

    Raises `RuntimeError` if no key is configured.
    """
    global _client
    if _client is None:
        key = (settings.anthropic_api_key or os.environ.get("ANTHROPIC_API_KEY", "")).strip()
        if not key:
            raise RuntimeError(
                "ANTHROPIC_API_KEY is not set. Add it to .env or export it "
                "in the process environment."
            )
        _client = AsyncAnthropic(api_key=key)
    return _client


# ---------------------------------------------------------------------------
# Non-streaming chat — simplest possible call
# ---------------------------------------------------------------------------


async def chat_once(
    *,
    user_message: str,
    system_prompt: Optional[str] = None,
    history: Optional[list[dict]] = None,
    model: Optional[str] = None,
    max_tokens: int = 1024,
) -> str:
    """Send a single user message + optional history, get back the assistant's
    reply as plain text.

    `history` is the list of prior turns: [{"role": "user"|"assistant",
    "content": "..."}]. Pass it to keep context across turns.
    """
    client = get_client()
    messages = list(history or [])
    messages.append({"role": "user", "content": user_message})

    kwargs: dict[str, Any] = {
        "model": model or settings.ai_model,
        "max_tokens": max_tokens,
        "messages": messages,
    }
    if system_prompt:
        kwargs["system"] = system_prompt

    resp = await client.messages.create(**kwargs)
    return "".join(
        block.text for block in resp.content if block.type == "text"
    )


# ---------------------------------------------------------------------------
# Streaming chat — for live "tokens appear as they're generated" UX
# ---------------------------------------------------------------------------
#
# Usage from a FastAPI route:
#
#   from fastapi.responses import StreamingResponse
#
#   @router.post("/api/chat")
#   async def chat(req: ChatRequest):
#       async def gen():
#           async for chunk in stream_chat(
#               user_message=req.message,
#               history=req.history,
#               system_prompt="You are a helpful assistant.",
#           ):
#               yield f'data: {json.dumps({"text": chunk})}\n\n'
#           yield 'data: {"done": true}\n\n'
#       return StreamingResponse(gen(), media_type="text/event-stream")


async def stream_chat(
    *,
    user_message: str,
    system_prompt: Optional[str] = None,
    history: Optional[list[dict]] = None,
    model: Optional[str] = None,
    max_tokens: int = 1024,
) -> AsyncIterator[str]:
    """Yield text chunks as Claude generates them."""
    client = get_client()
    messages = list(history or [])
    messages.append({"role": "user", "content": user_message})

    kwargs: dict[str, Any] = {
        "model": model or settings.ai_model,
        "max_tokens": max_tokens,
        "messages": messages,
    }
    if system_prompt:
        kwargs["system"] = system_prompt

    async with client.messages.stream(**kwargs) as stream:
        async for text in stream.text_stream:
            yield text


# ---------------------------------------------------------------------------
# Vision — sending images to Claude
# ---------------------------------------------------------------------------


async def chat_with_image(
    *,
    user_message: str,
    image_base64: Optional[str] = None,
    image_url: Optional[str] = None,
    image_media_type: str = "image/jpeg",
    model: Optional[str] = None,
    max_tokens: int = 1024,
) -> str:
    """Send a message with an attached image. Returns the assistant's text."""
    client = get_client()

    if image_base64:
        image_block = {
            "type": "image",
            "source": {
                "type": "base64",
                "media_type": image_media_type,
                "data": image_base64,
            },
        }
    elif image_url:
        image_block = {
            "type": "image",
            "source": {"type": "url", "url": image_url},
        }
    else:
        raise ValueError("Provide either image_base64 or image_url")

    resp = await client.messages.create(
        model=model or settings.ai_model,
        max_tokens=max_tokens,
        messages=[
            {
                "role": "user",
                "content": [image_block, {"type": "text", "text": user_message}],
            }
        ],
    )
    return "".join(b.text for b in resp.content if b.type == "text")


# ---------------------------------------------------------------------------
# Tool use — let Claude call functions you define
# ---------------------------------------------------------------------------


async def chat_with_tools(
    *,
    user_message: str,
    tools: list[dict],
    tool_handler,  # async callable: name, input -> result
    system_prompt: Optional[str] = None,
    model: Optional[str] = None,
    max_tokens: int = 1024,
    max_rounds: int = 5,
) -> str:
    """Run a tool-using loop. Returns the final text reply.

    `tools` is a list of tool schemas like:
        [{
          "name": "search_products",
          "description": "Search the product catalog",
          "input_schema": {
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"]
          }
        }]

    `tool_handler` is an async function `(name: str, input: dict) -> str|dict`
    that you implement to actually run each tool and return its result.
    """
    client = get_client()
    messages: list[dict] = [{"role": "user", "content": user_message}]

    for _ in range(max_rounds):
        kwargs: dict[str, Any] = {
            "model": model or settings.ai_model,
            "max_tokens": max_tokens,
            "tools": tools,
            "messages": messages,
        }
        if system_prompt:
            kwargs["system"] = system_prompt

        resp = await client.messages.create(**kwargs)

        messages.append({"role": "assistant", "content": resp.content})

        if resp.stop_reason != "tool_use":
            return "".join(b.text for b in resp.content if b.type == "text")

        tool_results = []
        for block in resp.content:
            if block.type != "tool_use":
                continue
            try:
                result = await tool_handler(block.name, block.input)
                tool_results.append({
                    "type": "tool_result",
                    "tool_use_id": block.id,
                    "content": (
                        result if isinstance(result, str)
                        else json.dumps(result)
                    ),
                })
            except Exception as e:
                tool_results.append({
                    "type": "tool_result",
                    "tool_use_id": block.id,
                    "content": f"Error: {e}",
                    "is_error": True,
                })

        messages.append({"role": "user", "content": tool_results})

    return "Tool loop hit max rounds without completing."


# ---------------------------------------------------------------------------
# Structured JSON output — guarantee a specific shape
# ---------------------------------------------------------------------------


async def extract_structured(
    *,
    user_message: str,
    schema: dict,
    schema_name: str = "extracted_data",
    schema_description: str = "Extracted structured data",
    system_prompt: Optional[str] = None,
    model: Optional[str] = None,
    max_tokens: int = 1024,
) -> dict:
    """Get a JSON dict matching `schema` from Claude.

    Example:
        schema = {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "age": {"type": "integer"},
                "interests": {"type": "array", "items": {"type": "string"}}
            },
            "required": ["name", "age", "interests"]
        }
        result = await extract_structured(
            user_message="John is 32 and likes hiking and chess",
            schema=schema,
        )
        # result == {"name": "John", "age": 32, "interests": ["hiking", "chess"]}
    """
    client = get_client()
    tool = {
        "name": schema_name,
        "description": schema_description,
        "input_schema": schema,
    }

    kwargs: dict[str, Any] = {
        "model": model or settings.ai_model,
        "max_tokens": max_tokens,
        "tools": [tool],
        "tool_choice": {"type": "tool", "name": schema_name},
        "messages": [{"role": "user", "content": user_message}],
    }
    if system_prompt:
        kwargs["system"] = system_prompt

    resp = await client.messages.create(**kwargs)

    for block in resp.content:
        if block.type == "tool_use" and block.name == schema_name:
            return block.input

    raise RuntimeError("Claude did not return structured output")


# ---------------------------------------------------------------------------
# Error handling cheat-sheet
# ---------------------------------------------------------------------------
#
#   from anthropic import APIError, RateLimitError, AuthenticationError
#
#   - AuthenticationError (401) → bad/missing ANTHROPIC_API_KEY. Fail fast,
#     surface to the user — don't retry.
#   - RateLimitError (429) → backoff + retry once (e.g. 5s). The SDK has
#     automatic retries on by default; you usually don't need to handle
#     this manually unless you want custom UX.
#   - APIError (5xx) → upstream issue. Treat as bad-gateway and retry.
#   - APIConnectionError → network. Retry.
#
# The SDK's defaults (retries=2, timeout=600s) are sane for most apps.
