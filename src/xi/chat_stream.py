"""Bounded Chat Completions streaming, with callbacks on the calling thread.

An async transport enforces the whole-request deadline, including silent reads.
The synchronous Runtime only receives a ModelResponse after complete validation.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
import os
from queue import Empty, Queue
from threading import Thread
import time
from typing import Any, Callable, Mapping
import urllib.request


@asynccontextmanager
async def open_stream_client(**options):
    """Own the SDK client and its explicitly selected HTTPX transport."""
    import httpx
    from openai import AsyncOpenAI

    proxy_source = os.environ.get("XI_HTTP_PROXY_SOURCE", "auto")
    if proxy_source not in {"auto", "environment"}:
        raise ValueError("XI_HTTP_PROXY_SOURCE must be auto or environment")
    http_options: dict[str, Any] = {
        "timeout": options["timeout"],
        "follow_redirects": True,
    }
    if proxy_source == "environment" and not urllib.request.getproxies_environment():
        # An explicit transport disables HTTPX's system-proxy discovery. Keep
        # trust_env enabled for CA settings; configured environment proxies
        # still use the normal HTTPX path, including NO_PROXY handling.
        http_options["transport"] = httpx.AsyncHTTPTransport(trust_env=True)

    # SDK 3.3.1's default httpx2/httpcore2 stack can fail async-generator
    # cleanup after SSE stops before HTTP EOF. Keep the supported HTTPX
    # transport explicit, and close it even if SDK construction fails.
    async with httpx.AsyncClient(**http_options) as transport:
        async with AsyncOpenAI(**options, http_client=transport) as client:
            yield client


class StreamProtocolError(ValueError):
    pass


class StreamRequestError(RuntimeError):
    def __init__(self, cause: Exception, timing: dict, usage: dict) -> None:
        self.cause = cause
        self.timing = timing
        self.usage = usage
        phase = timing.get("timeout_phase")
        self.reason = f"{phase}_timeout" if phase else (
            "provider_stream_error" if timing.get("stage") == "provider_stream_error" else
            "incomplete_or_invalid_stream" if isinstance(cause, StreamProtocolError) else type(cause).__name__)
        super().__init__(f"流式请求失败：{self.reason}")


def _mapping(value: Any) -> dict:
    if hasattr(value, "model_dump"):
        value = value.model_dump()
    if not isinstance(value, Mapping):
        raise StreamProtocolError("Expected a structured stream chunk")
    return dict(value)


class ChatStreamAccumulator:
    """Assemble interleaved tool deltas; no partial tool call leaves this object."""

    def __init__(self) -> None:
        self.started = time.monotonic()
        self.headers_seconds = None
        self.http_status = None
        self.first_chunk_seconds = None
        self.first_content_seconds = None
        self.first_text_seconds = None
        self.last_chunk_seconds = None
        self.max_chunk_gap_seconds = 0.0
        self.chunks = 0
        self.characters = 0
        self.reasoning_characters = 0
        self.provider_context: dict[str, list[str]] = {}
        self.text: list[str] = []
        self.calls: dict[int, dict] = {}
        self.usage: dict = {}
        self.finish_reason: str | None = None

    def metrics(self) -> dict:
        values = {"stream": True, "headers_seconds": self.headers_seconds, "http_status": self.http_status,
                  "first_chunk_seconds": self.first_chunk_seconds, "first_content_seconds": self.first_content_seconds,
                  "first_text_seconds": self.first_text_seconds, "elapsed_seconds": time.monotonic() - self.started,
                  "max_chunk_gap_seconds": self.max_chunk_gap_seconds, "chunks": self.chunks,
                  "text_characters": sum(map(len, self.text)), "reasoning_characters": self.reasoning_characters,
                  "tool_call_count": len(self.calls)}
        return {key: round(value, 4) if isinstance(value, float) else value for key, value in values.items()}

    def feed(self, value: Any) -> dict:
        chunk = _mapping(value)
        elapsed = time.monotonic() - self.started
        self.chunks += 1
        if self.chunks > 50_000:
            raise StreamProtocolError("Too many stream chunks")
        if self.first_chunk_seconds is None:
            self.first_chunk_seconds = elapsed
        if self.last_chunk_seconds is not None:
            self.max_chunk_gap_seconds = max(self.max_chunk_gap_seconds, elapsed - self.last_chunk_seconds)
        self.last_chunk_seconds = elapsed
        if chunk.get("usage") is not None:
            # Providers send a final total, not an amount to add per chunk.
            self.usage = _mapping(chunk["usage"])
        choices = chunk.get("choices") or []
        update: dict[str, Any] = {"text": "", "tool_arguments_characters": 0, "reasoning_characters": 0}
        for raw_choice in choices:
            choice = _mapping(raw_choice)
            if choice.get("index", 0) != 0:
                continue
            delta = _mapping(choice.get("delta") or {})
            content = delta.get("content") or ""
            reasoning_fields = {key: delta[key] for key in ("reasoning", "reasoning_content") if delta.get(key) is not None}
            if any(not isinstance(value, str) for value in reasoning_fields.values()):
                raise StreamProtocolError("Expected text continuation fields")
            reasoning = "".join(reasoning_fields.values())
            if not isinstance(content, str) or not isinstance(reasoning, str):
                raise StreamProtocolError("Expected text deltas")
            tool_deltas = delta.get("tool_calls") or []
            if self.finish_reason is not None and (content or reasoning or tool_deltas):
                raise StreamProtocolError("Content continued after finish_reason")
            if content:
                self.text.append(content)
                update["text"] += content
                if self.first_text_seconds is None:
                    self.first_text_seconds = elapsed
            self.reasoning_characters += len(reasoning)
            for key, value in reasoning_fields.items():
                self.provider_context.setdefault(key, []).append(value)
            update["reasoning_characters"] += len(reasoning)
            self.characters += len(content) + len(reasoning)
            for raw_tool in tool_deltas:
                tool = _mapping(raw_tool)
                index = tool.get("index")
                if type(index) is not int or not 0 <= index < 128 or tool.get("type") not in (None, "function"):
                    raise StreamProtocolError("Invalid tool delta index or type")
                target = self.calls.setdefault(index, {"id": "", "name": "", "arguments": []})
                function = _mapping(tool.get("function") or {})
                for field, fragment in (("id", tool.get("id")), ("name", function.get("name"))):
                    if fragment is not None:
                        if not isinstance(fragment, str):
                            raise StreamProtocolError("Invalid tool identity delta")
                        if fragment != target[field]:
                            target[field] += fragment
                        self.characters += len(fragment)
                arguments = function.get("arguments") or ""
                if not isinstance(arguments, str):
                    raise StreamProtocolError("Tool arguments must stream as text")
                target["arguments"].append(arguments)
                update["tool_arguments_characters"] += len(arguments)
                self.characters += len(arguments)
            if content or reasoning or tool_deltas:
                if self.first_content_seconds is None:
                    self.first_content_seconds = elapsed
            if choice.get("finish_reason") is not None:
                self.finish_reason = str(choice["finish_reason"])
        if self.characters > 1_000_000:
            raise StreamProtocolError("Stream response exceeds the size limit")
        return update

    def finish(self) -> dict:
        if self.finish_reason is None:
            raise StreamProtocolError("Stream ended without finish_reason")
        if self.calls and self.finish_reason not in {"tool_calls", "stop"}:
            raise StreamProtocolError("Tool generation did not finish normally")
        calls, ids = [], set()
        for index in sorted(self.calls):
            call = self.calls[index]
            if not call["id"] or not call["name"] or call["id"] in ids:
                raise StreamProtocolError("Missing or duplicate tool identity")
            raw_arguments = "".join(call["arguments"])
            try:
                arguments = json.loads(raw_arguments)
            except (TypeError, ValueError) as exc:
                raise StreamProtocolError("Incomplete or invalid tool arguments") from exc
            if not isinstance(arguments, dict):
                raise StreamProtocolError("Tool arguments must be an object")
            ids.add(call["id"])
            calls.append({"id": call["id"], "name": call["name"], "arguments": arguments})
        return {"text": "".join(self.text), "tool_calls": calls, "usage": self.usage,
                "finish_reason": self.finish_reason, "timing": self.metrics(),
                "provider_context": {key: "".join(parts) for key, parts in self.provider_context.items()}}


def _timeout_phase(error: Exception) -> str | None:
    if isinstance(error, TimeoutError):
        return "total"
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        if type(error).__name__ in {"ConnectTimeout", "ReadTimeout", "WriteTimeout", "PoolTimeout"}:
            return type(error).__name__.removesuffix("Timeout").lower()
        error = error.__cause__
    return None


def receive_chat_stream(
    client_factory: Callable, request: dict, *, total_timeout: float,
    observer: Callable[[str, dict], None] | None = None, check_active: Callable[[], None] | None = None,
) -> dict:
    if check_active is not None:
        check_active()
    accumulator = ChatStreamAccumulator()
    mailbox: Queue = Queue()
    control: dict[str, Any] = {}

    async def consume():
        from openai import APIError
        from .provider_diagnostics import provider_error_diagnostics

        control.update(loop=asyncio.get_running_loop(), task=asyncio.current_task())
        response = None
        try:
            async with client_factory() as client:
                async with asyncio.timeout(total_timeout):
                    stream = await client.chat.completions.create(**request, stream=True, stream_options={"include_usage": True})
                    response = stream.response
                    accumulator.headers_seconds = time.monotonic() - accumulator.started
                    accumulator.http_status = stream.response.status_code
                    mailbox.put(("event", "model_stream_open", accumulator.metrics()))
                    async with stream:
                        async for chunk in stream:
                            update = accumulator.feed(chunk)
                            if accumulator.chunks == 1:
                                mailbox.put(("event", "model_stream_progress", accumulator.metrics()))
                            if any(update.values()):
                                mailbox.put(("event", "model_stream_delta", update))
                    result = accumulator.finish()
            mailbox.put(("result", result))
        except asyncio.CancelledError:
            mailbox.put(("cancelled",))
        except Exception as exc:
            timing = accumulator.metrics()
            timing.update(timeout_phase=_timeout_phase(exc),
                          stage="waiting_headers" if accumulator.headers_seconds is None else
                                "waiting_first_chunk" if accumulator.first_chunk_seconds is None else "streaming")
            if getattr(exc, "status_code", None) is not None:
                timing.update(stage="http_error", http_status=exc.status_code)
            elif type(exc) is APIError and accumulator.headers_seconds is not None:
                # The SDK raises this exact base class for SSE error envelopes;
                # its HTTP, timeout and validation exceptions are subclasses.
                # Keep the source of the failure, never the provider error body.
                timing["stage"] = "provider_stream_error"
            if isinstance(exc, StreamProtocolError):
                timing["protocol_error"] = str(exc)
            diagnostic = provider_error_diagnostics(exc, response=response)
            if diagnostic:
                timing["provider_diagnostics"] = diagnostic
            mailbox.put(("error", StreamRequestError(exc, timing, dict(accumulator.usage))))

    def worker():
        try:
            asyncio.run(consume())
        except BaseException as exc:
            mailbox.put(("error", exc))

    thread = Thread(target=worker, name="xi-stream-reader")
    thread.start()
    ended = False
    interruption = None
    last_progress = time.monotonic()
    try:
        while True:
            if check_active is not None:
                check_active()
            try:
                message = mailbox.get(timeout=0.1)
            except Empty:
                message = None
            if observer is not None and time.monotonic() - last_progress >= 5:
                observer("model_stream_progress", accumulator.metrics())
                last_progress = time.monotonic()
            if message is None:
                continue
            kind = message[0]
            if kind == "event":
                if observer is not None:
                    observer(message[1], message[2])
            elif kind == "result":
                ended = True
                if observer is not None:
                    observer("model_stream_finished", message[1]["timing"])
                return message[1]
            elif kind == "error":
                ended = True
                raise message[1]
            else:
                ended = True
                raise RuntimeError("Stream reader cancelled")
    except BaseException as exc:
        interruption = exc
        raise
    finally:
        if not ended:
            # Wait for loop startup if cancellation arrives immediately after start.
            while thread.is_alive() and "loop" not in control:
                thread.join(timeout=0.01)
            if thread.is_alive() and "loop" in control:
                try:
                    control["loop"].call_soon_threadsafe(control["task"].cancel)
                except RuntimeError:
                    pass  # The loop completed between the check and cancellation.
        thread.join()
        if interruption is not None and not isinstance(interruption, StreamRequestError):
            interruption.usage = dict(accumulator.usage)
            interruption.timing = accumulator.metrics()
