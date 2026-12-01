"""OpenAI-compatible /v1/chat/completions on top of a Claude subscription.

PaperAgent's agent and judge workers (openai SDK, LLM_BASE_URL) talk to this
service like any OpenAI-compatible API. Each request runs one Claude Code turn
through the Claude Agent SDK, authenticated with CLAUDE_CODE_OAUTH_TOKEN
(`claude setup-token`), so no paid API key is used. For the project owner's
own experiments only: do not expose it to other users.

    response_format   → json_schema: the SDK's structured output; the
                        validated object is returned as the message content
    usage             → taken from the Claude Code result (input includes cache)
    OpenAI tools      → in-process MCP tools; a PreToolUse hook defers every
                        call, so Claude's tool calls come back to the caller
                        instead of executing here
    message history   → system prompt + a rendered transcript (the SDK cannot
                        take prior assistant/tool messages directly)
    system prompt     → written to a temporary file (--system-prompt-file): as a
                        command-line argument it is capped at 128 KiB by Linux,
                        and callers put whole papers and submissions there so
                        that Claude's prompt cache can reuse them
    stream=true       → SSE chunks: text deltas, then tool_calls, then [DONE]
    subscription use  → every Claude Code run reports how much of the subscription's
                        5-hour and 7-day limits is used; the latest report is served at
                        GET /v1/usage (the web holds back new work near the limit), and a
                        429 for the limit carries the time it resets ("resets_at=<unix>")
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
import time
import uuid
from collections.abc import AsyncIterator
from typing import Any

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    HookMatcher,
    RateLimitEvent,
    RateLimitInfo,
    ResultMessage,
    StreamEvent,
    ToolUseBlock,
    create_sdk_mcp_server,
    query,
    tool,
)
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

log = logging.getLogger("claude-bridge")
logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"))

MCP_SERVER = "lg"
MCP_PREFIX = f"mcp__{MCP_SERVER}__"
DEFAULT_MODEL = os.environ.get("CLAUDE_MODEL", "sonnet")
EFFORT = os.environ.get("CLAUDE_EFFORT", "").strip() or None  # low | medium | high | ...
API_KEY = os.environ.get("BRIDGE_API_KEY", "").strip()
# Every request is one Claude Code process (~200 MB); the VM has 4 GB.
SEMAPHORE = asyncio.Semaphore(int(os.environ.get("BRIDGE_MAX_CONCURRENCY", "2")))
TIMEOUT = float(os.environ.get("BRIDGE_TIMEOUT_SECONDS", "300"))
# Empty working directory: no CLAUDE.md or project settings get picked up.
WORKDIR = tempfile.mkdtemp(prefix="claude-bridge-")
# System prompts go to files here, not on the command line: Linux refuses a single argument over 128 KiB
# (MAX_ARG_STRLEN) and the judge's system prompt (paper + submission) is often larger.
SYSTEM_DIR = tempfile.mkdtemp(prefix="claude-bridge-system-")

BRIDGE_NOTE = (
    "You are running behind an API bridge: the transcript below is the conversation so far. "
    "Lines tagged <assistant_tool_call> are tool calls you already made and <tool_result> holds what they "
    "returned. To call a tool now, use the real tool-use mechanism (never write a tool call as text). "
    "Reply only with your next assistant turn."
)

# Latest subscription usage reported by Claude Code (RateLimitEvent, sent at the start of every run).
# Kept in memory: after a restart it is unknown until the next run, and callers treat unknown as "go ahead".
# Top-level status/resets_at/type say whether requests are refused now and until when (a window marked
# rejected alone does not mean refusal); windows hold each window's share used.
USAGE: dict[str, Any] = {"updated_at": None, "status": None, "resets_at": None, "type": None, "windows": {},
                         "limited_at": None}


def record_usage(info: RateLimitInfo, now: float | None = None) -> None:
    """Keep the usage of every window in the report (five_hour, seven_day, ...): used share, reset time, status."""
    raw = info.raw or {}
    windows = {}
    for name, w in (raw.get("unifiedWindows") or {}).items():
        if isinstance(w, dict):
            windows[name] = {"utilization": w.get("utilization"), "resets_at": w.get("resetsAt"), "status": w.get("status")}
    if not windows and info.rate_limit_type:  # older reports name only the window that applies
        windows[info.rate_limit_type] = {"utilization": info.utilization, "resets_at": info.resets_at, "status": info.status}
    USAGE.update(updated_at=now or time.time(), status=info.status, resets_at=info.resets_at, type=info.rate_limit_type,
                 windows=windows or USAGE["windows"])
    if info.status == "rejected":
        USAGE["limited_at"] = USAGE["updated_at"]


def limit_resets_at(info: RateLimitInfo | None = None, now: float | None = None) -> int | None:
    """When the limit that was hit resets: the run's own report, else the latest rejected window.
    Times already past are dropped (a stale time would make callers retry at once)."""
    now = time.time() if now is None else now
    if info is not None and info.status == "rejected" and info.resets_at and info.resets_at > now:
        return int(info.resets_at)
    times = [w.get("resets_at") for w in USAGE["windows"].values()
             if w.get("status") == "rejected" and w.get("resets_at") and w["resets_at"] > now]
    return int(max(times)) if times else None


app = FastAPI(title="claude-bridge")


class BridgeError(Exception):
    def __init__(self, status: int, message: str, kind: str = "api_error"):
        super().__init__(message)
        self.status, self.message, self.kind = status, message, kind


# ---------------------------------------------------------------------------
# OpenAI request → Claude Agent SDK
# ---------------------------------------------------------------------------


def _text(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    parts = []
    for part in content:
        if isinstance(part, str):
            parts.append(part)
        elif isinstance(part, dict) and part.get("type") == "text":
            parts.append(part.get("text", ""))
    return "\n".join(parts)


def build_prompt(messages: list[dict]) -> tuple[str, str]:
    """(system prompt, user prompt). A lone user message is sent as is."""
    system = "\n\n".join(_text(m.get("content")) for m in messages if m.get("role") in ("system", "developer"))
    rest = [m for m in messages if m.get("role") not in ("system", "developer")]
    if len(rest) == 1 and rest[0].get("role") == "user":
        return system, _text(rest[0].get("content"))

    lines = ["<conversation>"]
    for m in rest:
        role = m.get("role")
        if role == "user":
            lines.append(f"<user>\n{_text(m.get('content'))}\n</user>")
        elif role == "assistant":
            if text := _text(m.get("content")).strip():
                lines.append(f"<assistant>\n{text}\n</assistant>")
            for call in m.get("tool_calls") or []:
                fn = call.get("function", {})
                lines.append(
                    f'<assistant_tool_call id="{call.get("id")}" name="{fn.get("name")}">'
                    f"{fn.get('arguments', '{}')}</assistant_tool_call>"
                )
        elif role == "tool":
            lines.append(f'<tool_result id="{m.get("tool_call_id")}">\n{_text(m.get("content"))}\n</tool_result>')
    lines.append("</conversation>")
    system = f"{system}\n\n{BRIDGE_NOTE}" if system else BRIDGE_NOTE
    return system, "\n".join(lines)


def build_tools(openai_tools: list[dict] | None) -> list:
    out = []
    for t in openai_tools or []:
        fn = t.get("function", t)
        schema = dict(fn.get("parameters") or {})
        schema.setdefault("type", "object")
        schema.setdefault("properties", {})

        async def _never(_args: dict) -> dict:  # the PreToolUse hook defers every call first
            return {"content": [{"type": "text", "text": "deferred"}]}

        out.append(tool(fn["name"], fn.get("description", ""), schema)(_never))
    return out


async def _defer_tool(_input: dict, _tool_use_id: str | None, _ctx: Any) -> dict:
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "defer"}}


def resolve_model(requested: str | None) -> str:
    m = (requested or "").strip()
    if m.startswith("claude") or m in ("sonnet", "opus", "haiku", "fable"):
        return m
    return DEFAULT_MODEL


def _write_system(text: str) -> str:
    fd, path = tempfile.mkstemp(prefix="system-", suffix=".txt", dir=SYSTEM_DIR)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    return path


async def run_claude(body: dict) -> AsyncIterator[tuple[str, Any]]:
    """Yields ("text", str) deltas, then ("tool_calls", [...]) and ("done", finish_reason)."""
    messages = body.get("messages") or []
    system, prompt = build_prompt(messages)
    tool_choice = body.get("tool_choice")
    tools = [] if tool_choice == "none" else build_tools(body.get("tools"))
    if tool_choice == "required" and tools:
        system += "\n\nYou must call at least one tool in this turn."
    elif isinstance(tool_choice, dict) and tools:
        system += f"\n\nYou must call the tool `{tool_choice.get('function', {}).get('name')}` in this turn."

    response_format = body.get("response_format") or {}
    schema = None
    if response_format.get("type") == "json_schema":
        schema = (response_format.get("json_schema") or {}).get("schema")
    elif response_format.get("type") == "json_object":
        system += "\n\nReply with one JSON object and nothing else."

    system_path = _write_system(system) if system else None
    options = ClaudeAgentOptions(
        model=resolve_model(body.get("model")),
        system_prompt={"type": "file", "path": system_path} if system_path else None,
        tools=[],  # no built-in Claude Code tools (Bash, Read, ...)
        mcp_servers={MCP_SERVER: create_sdk_mcp_server(MCP_SERVER, tools=tools)} if tools else {},
        allowed_tools=[f"{MCP_PREFIX}{t.name}" for t in tools],
        strict_mcp_config=True,
        setting_sources=[],
        hooks={"PreToolUse": [HookMatcher(matcher=None, hooks=[_defer_tool])]} if tools else None,
        include_partial_messages=True,
        # Structured output arrives as a StructuredOutput tool call, which needs room for a retry.
        max_turns=4 if schema else 1,
        output_format={"type": "json_schema", "schema": schema} if schema else None,
        cwd=WORKDIR,
        effort=EFFORT,
        env={"ENABLE_TOOL_SEARCH": "false", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"},
        extra_args={"no-session-persistence": None},
    )
    try:
        async for item in _stream(prompt, options, schema):
            yield item
    finally:
        if system_path:
            os.unlink(system_path)


async def _stream(prompt: str, options: ClaudeAgentOptions, schema: dict | None) -> AsyncIterator[tuple[str, Any]]:
    calls: list[dict] = []
    seen: set[str] = set()
    limit: RateLimitInfo | None = None
    async for msg in query(prompt=prompt, options=options):
        if isinstance(msg, RateLimitEvent):
            limit = msg.rate_limit_info
            record_usage(limit)
        elif isinstance(msg, StreamEvent):
            ev = msg.event
            if schema:
                continue  # the answer is the validated object on the result, not the streamed text
            if ev.get("type") == "content_block_delta" and ev.get("delta", {}).get("type") == "text_delta":
                yield "text", ev["delta"]["text"]
        elif isinstance(msg, AssistantMessage):
            if msg.error:
                status, message, kind = _error_status(msg.error)
                if msg.error == "rate_limit":
                    USAGE["limited_at"] = time.time()
                    reset = limit_resets_at(limit)
                    if reset:  # callers wait until then (agent/llm.py, judge/judge.py read it from the message)
                        message += f" (resets_at={reset})"
                raise BridgeError(status, message, kind)
            for block in msg.content:
                if isinstance(block, ToolUseBlock) and block.name == "StructuredOutput":
                    continue
                if isinstance(block, ToolUseBlock) and block.id not in seen:
                    seen.add(block.id)
                    calls.append({"id": block.id, "name": block.name.removeprefix(MCP_PREFIX), "input": block.input})
        elif isinstance(msg, ResultMessage):
            deferred = msg.deferred_tool_use
            if deferred and deferred.id not in seen:
                calls.append({"id": deferred.id, "name": deferred.name.removeprefix(MCP_PREFIX), "input": deferred.input})
            if msg.is_error and not calls and (schema or msg.subtype != "error_max_turns"):
                raise BridgeError(502, f"Claude run failed: {msg.subtype} {msg.result or ''}".strip())
            log.info(
                "model=%s turns=%s duration_ms=%s tool_calls=%s usage=%s",
                options.model, msg.num_turns, msg.duration_ms, [c["name"] for c in calls], msg.usage,
            )
            if schema:
                if msg.structured_output is None:
                    raise BridgeError(502, f"Claude returned no structured output ({msg.subtype})")
                yield "text", json.dumps(msg.structured_output, ensure_ascii=False)
            yield "usage", msg.usage or {}
    if calls:
        yield "tool_calls", calls
    yield "done", "tool_calls" if calls else "stop"


def _error_status(error: str) -> tuple[int, str, str]:
    return {
        "rate_limit": (429, "Claude subscription rate limit reached", "rate_limit_error"),
        "authentication_failed": (401, "Claude authentication failed — check CLAUDE_CODE_OAUTH_TOKEN", "authentication_error"),
        "billing_error": (402, "Claude subscription billing error", "billing_error"),
    }.get(error, (502, f"Claude error: {error}", "api_error"))


# ---------------------------------------------------------------------------
# HTTP surface
# ---------------------------------------------------------------------------


def _error(e: BridgeError) -> JSONResponse:
    return JSONResponse({"error": {"message": e.message, "type": e.kind}}, status_code=e.status)


def _check_auth(request: Request) -> None:
    if API_KEY and request.headers.get("authorization", "") != f"Bearer {API_KEY}":
        raise BridgeError(401, "invalid bridge API key", "authentication_error")


def _openai_usage(u: dict) -> dict:
    cached = u.get("cache_read_input_tokens") or 0
    prompt = (u.get("input_tokens") or 0) + cached + (u.get("cache_creation_input_tokens") or 0)
    completion = u.get("output_tokens") or 0
    return {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": prompt + completion,
            "prompt_tokens_details": {"cached_tokens": cached}}


def _openai_tool_calls(calls: list[dict]) -> list[dict]:
    return [
        {"index": i, "id": c["id"], "type": "function",
         "function": {"name": c["name"], "arguments": json.dumps(c["input"], ensure_ascii=False)}}
        for i, c in enumerate(calls)
    ]


@app.get("/health")
async def health() -> dict:
    return {"ok": True, "model": DEFAULT_MODEL, "token": bool(os.environ.get("CLAUDE_CODE_OAUTH_TOKEN"))}


@app.get("/v1/usage")
async def usage() -> dict:
    """Latest subscription usage per window (no Claude run; shares and reset times only, so no API key needed)."""
    return {**USAGE, "now": time.time()}


@app.get("/v1/models")
async def models() -> dict:
    names = [DEFAULT_MODEL, "sonnet", "opus", "haiku"]
    return {"object": "list", "data": [{"id": n, "object": "model", "owned_by": "anthropic"} for n in dict.fromkeys(names)]}


@app.post("/v1/chat/completions")
async def chat_completions(request: Request):
    try:
        _check_auth(request)
    except BridgeError as e:
        return _error(e)
    body = await request.json()
    cid = f"chatcmpl-{uuid.uuid4().hex[:24]}"
    created = int(time.time())
    model = resolve_model(body.get("model"))

    # The run happens in a task feeding a queue; the response waits for its first item so
    # auth / rate-limit failures become real HTTP errors (and the openai client's retries apply).
    queue: asyncio.Queue = asyncio.Queue()

    async def producer() -> None:
        try:
            # The wait for a free slot counts toward the timeout too, so a client always gets an
            # answer (504 at worst) before its own timeout and never retries while this run still holds a slot.
            async with asyncio.timeout(TIMEOUT):
                async with SEMAPHORE:
                    async for item in run_claude(body):
                        await queue.put(item)
        except BridgeError as e:
            await queue.put(("error", e))
        except TimeoutError:
            await queue.put(("error", BridgeError(504, f"Claude did not answer within {TIMEOUT:.0f}s")))
        except Exception as e:  # noqa: BLE001 — surface anything to the client
            log.exception("claude run failed")
            await queue.put(("error", BridgeError(502, f"{type(e).__name__}: {e}")))
        finally:
            await queue.put(None)

    task = asyncio.create_task(producer())
    try:
        first = await queue.get()
    except asyncio.CancelledError:  # client went away while waiting: stop the Claude run too
        task.cancel()
        raise
    if first is not None and first[0] == "error":
        await task
        return _error(first[1])

    async def items() -> AsyncIterator[tuple[str, Any]]:
        item = first
        while item is not None:
            yield item
            item = await queue.get()

    if not body.get("stream"):
        text, calls, finish, usage = [], [], "stop", {}
        try:
            async for kind, value in items():
                if kind == "error":
                    return _error(value)
                if kind == "text":
                    text.append(value)
                elif kind == "tool_calls":
                    calls = value
                elif kind == "usage":
                    usage = value
                elif kind == "done":
                    finish = value
        finally:
            if not task.done():  # error or client disconnect: don't leave the Claude run holding a slot
                task.cancel()
        message: dict[str, Any] = {"role": "assistant", "content": "".join(text) or None}
        if calls:
            message["tool_calls"] = [{k: v for k, v in c.items() if k != "index"} for c in _openai_tool_calls(calls)]
        return {
            "id": cid, "object": "chat.completion", "created": created, "model": model,
            "choices": [{"index": 0, "message": message, "finish_reason": finish}],
            "usage": _openai_usage(usage),
        }

    def chunk(delta: dict, finish: str | None = None) -> str:
        data = {"id": cid, "object": "chat.completion.chunk", "created": created, "model": model,
                "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
        return f"data: {json.dumps(data, ensure_ascii=False)}\n\n"

    async def sse() -> AsyncIterator[str]:
        try:
            yield chunk({"role": "assistant", "content": ""})
            async for kind, value in items():
                if kind == "error":
                    yield f"data: {json.dumps({'error': {'message': value.message, 'type': value.kind}})}\n\n"
                    return
                if kind == "text":
                    yield chunk({"content": value})
                elif kind == "tool_calls":
                    yield chunk({"tool_calls": _openai_tool_calls(value)})
                elif kind == "done":
                    yield chunk({}, value)
            yield "data: [DONE]\n\n"
        finally:
            if not task.done():  # stream closed early (client disconnect): stop the Claude run
                task.cancel()

    return StreamingResponse(sse(), media_type="text/event-stream")
