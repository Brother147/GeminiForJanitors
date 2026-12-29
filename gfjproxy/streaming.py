"""Helpers for streaming OpenAI-compatible and Gemini SSE responses."""

import json
import threading
import uuid
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, suppress
from queue import Empty, Full, Queue
from typing import Any

import httpx2

from .http_client import http_client
from .models import JaiStreamChunk

STREAM_HEARTBEAT_INTERVAL = 10.0
_QUEUE_END = object()
_QUEUE_ERROR = object()


class StreamingHTTPError(RuntimeError):
    """Raised when an upstream streaming connection fails."""

    def __init__(self, status_code: int | None = None):
        self.status_code = status_code
        if status_code is None:
            message = "Upstream provider stream failed"
        else:
            message = f"Upstream provider returned HTTP {status_code}"
        super().__init__(message)


class StreamingProviderError(RuntimeError):
    """Raised when an upstream SSE event reports an application-level error."""


class StreamingTimeoutError(RuntimeError):
    """Raised when an upstream streaming request times out."""


class _ManagedStream(Iterator[str | JaiStreamChunk]):
    """Lazy HTTP stream with explicit ownership, heartbeats, and cleanup.

    The upstream request is opened on the first ``next()`` but in a background
    worker. The consumer can therefore emit a heartbeat while connection setup,
    response headers, or the provider's first token are still pending.
    """

    def __init__(
        self,
        open_factory: Callable[[], tuple[AbstractContextManager, Any]],
        iterator_factory: Callable[[Any], Iterator[Any]],
        *,
        heartbeat_interval: float = STREAM_HEARTBEAT_INTERVAL,
    ):
        self._open_factory = open_factory
        self._iterator_factory = iterator_factory
        self._heartbeat_interval = heartbeat_interval
        self._context: AbstractContextManager | None = None
        self._iterator: Iterator[Any] | None = None
        self._worker: threading.Thread | None = None
        self._queue: Queue[tuple[object, Any]] = Queue(maxsize=32)
        self._stop_event = threading.Event()
        self._closed = False
        self._started = False
        self._state_lock = threading.Lock()

    def __iter__(self) -> "_ManagedStream":
        return self

    def _ensure_started(self) -> None:
        with self._state_lock:
            if self._closed or self._started:
                return
            self._started = True
            self._worker = threading.Thread(
                target=self._pump,
                name="gfjproxy-stream",
                daemon=True,
            )
            self._worker.start()

    def _put(self, kind: object, value: Any) -> None:
        while not self._stop_event.is_set():
            try:
                self._queue.put((kind, value), timeout=0.25)
                return
            except Full:
                continue

    def _install_context(self, context: AbstractContextManager) -> bool:
        with self._state_lock:
            if self._closed or self._stop_event.is_set():
                return False
            self._context = context
            return True

    def _install_upstream(
        self, context: AbstractContextManager, iterator: Iterator[Any]
    ) -> bool:
        with self._state_lock:
            if self._closed or self._stop_event.is_set():
                return False
            self._context = context
            self._iterator = iterator
            return True

    def _pump(self) -> None:
        context: AbstractContextManager | None = None
        iterator: Iterator[Any] | None = None

        try:
            context, response = self._open_factory()
            if self._stop_event.is_set():
                _close_stream(context)
                return

            if not self._install_context(context):
                _close_stream(context)
                return

            try:
                response.raise_for_status()
            except httpx2.HTTPStatusError as exc:
                with suppress(Exception):
                    response.read()
                status_code = getattr(exc.response, "status_code", None)
                self._put(
                    _QUEUE_ERROR,
                    StreamingHTTPError(
                        status_code if isinstance(status_code, int) else None
                    ),
                )
                return

            if self._stop_event.is_set():
                return

            iterator = self._iterator_factory(response)
            if not self._install_upstream(context, iterator):
                close = getattr(iterator, "close", None)
                if callable(close):
                    with suppress(Exception):
                        close()
                _close_stream(context)
                return

            for chunk in iterator:
                if self._stop_event.is_set():
                    break
                self._put(None, chunk)
        except httpx2.TimeoutException:
            if not self._stop_event.is_set():
                self._put(_QUEUE_ERROR, StreamingTimeoutError())
        except httpx2.HTTPError:
            if not self._stop_event.is_set():
                self._put(_QUEUE_ERROR, StreamingHTTPError())
        except Exception as exc:  # noqa: BLE001 - propagate provider/parser errors
            if not self._stop_event.is_set():
                self._put(_QUEUE_ERROR, exc)
        finally:
            # The producer thread owns and closes its parser iterator. The
            # consumer may close the HTTP context to interrupt network reads,
            # but must never call generator.close() while next() is executing.
            if iterator is not None:
                close_iterator = getattr(iterator, "close", None)
                if callable(close_iterator):
                    with suppress(Exception):
                        close_iterator()
            if context is not None and not self._stop_event.is_set():
                _close_stream(context)
            with self._state_lock:
                if self._context is context:
                    self._context = None
                if self._iterator is iterator:
                    self._iterator = None
            if not self._stop_event.is_set():
                self._put(_QUEUE_END, None)

    def __next__(self) -> str | JaiStreamChunk:
        with self._state_lock:
            if self._closed:
                raise StopIteration

        self._ensure_started()

        while True:
            try:
                kind, value = self._queue.get(timeout=self._heartbeat_interval)
            except Empty:
                # Empty text is intentionally used by the response layer as an
                # explicit downstream heartbeat.
                return ""

            if kind is _QUEUE_END:
                self.close()
                raise StopIteration
            if kind is _QUEUE_ERROR:
                self.close()
                if isinstance(value, BaseException):
                    raise value
                raise RuntimeError("Unknown streaming provider error")
            return value

    def close(self) -> None:
        with self._state_lock:
            if self._closed:
                return
            self._closed = True
            self._stop_event.set()
            context = self._context
            worker = self._worker
            self._context = None
            self._worker = None

        # Closing the response context interrupts a blocked network read. The
        # producer thread closes its iterator in its own finally block.
        if context is not None:
            _close_stream(context)

        if worker is not None and worker is not threading.current_thread():
            worker.join(timeout=1.0)


def _decode_line(line: str | bytes) -> str:
    if isinstance(line, bytes):
        return line.decode("utf-8", errors="replace")
    return line


def _iter_sse_data(response: Any) -> Iterator[str]:
    """Parse SSE framing, including multi-line data fields and final events."""
    data_lines: list[str] = []
    for raw_line in response.iter_lines():
        line = _decode_line(raw_line).rstrip("\r")
        if line == "":
            if data_lines:
                yield "\n".join(data_lines)
                data_lines.clear()
            continue
        if line.startswith(":"):
            continue  # SSE comment/keepalive
        field, separator, value = line.partition(":")
        if not separator:
            value = ""
        elif value.startswith(" "):
            value = value[1:]
        if field == "data":
            # Standards-compliant SSE terminates each event with a blank line.
            # Some providers/compatibility shims omit that separator and emit
            # one complete JSON object per data line. If the buffered payload is
            # already a complete JSON value, flush it before accepting the next
            # data field. Incomplete multi-line JSON remains combined per SSE.
            if data_lines:
                buffered = "\n".join(data_lines)
                complete_event = buffered == "[DONE]"
                if not complete_event:
                    try:
                        json.loads(buffered)
                        complete_event = True
                    except json.JSONDecodeError:
                        pass
                if complete_event:
                    yield buffered
                    data_lines.clear()
            data_lines.append(value)
        # event/id/retry are not used by these provider adapters.
    if data_lines:
        yield "\n".join(data_lines)


def _extract_content(value: Any) -> str | None:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        pieces = [
            part.get("text", "")
            for part in value
            if isinstance(part, dict) and isinstance(part.get("text"), str)
        ]
        return "".join(pieces)
    return None


def _map_finish_reason(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = value.lower()
    return {
        "stop": "stop",
        "end_turn": "stop",
        "stop_sequence": "stop",
        "length": "length",
        "max_tokens": "length",
        "max_token": "length",
        "content_filter": "content_filter",
        "safety": "content_filter",
        "tool_calls": "tool_calls",
        "function_call": "tool_calls",
    }.get(normalized, normalized)


def _raise_sse_error(chunk: dict[str, Any], provider: str) -> None:
    error = chunk.get("error")
    if not isinstance(error, dict):
        return
    code = error.get("code")
    message = error.get("message")
    details = ""
    if code:
        details += f" ({code})"
    if message:
        details += f": {message}"
    raise StreamingProviderError(f"{provider} returned an SSE error{details}")


def _iter_openai_text(response: Any) -> Iterator[str | JaiStreamChunk]:
    for data in _iter_sse_data(response):
        if data == "[DONE]":
            return
        if not data:
            yield ""
            continue
        try:
            chunk = json.loads(data)
        except json.JSONDecodeError:
            # Ignore malformed vendor keepalives, but don't treat arbitrary
            # payload text as model output.
            continue
        if not isinstance(chunk, dict):
            continue

        _raise_sse_error(chunk, "OpenAI-compatible provider")
        choices = chunk.get("choices")
        if not isinstance(choices, list):
            yield ""  # usage-only event
            continue

        if not choices:
            yield ""
            continue

        for choice in choices:
            if not isinstance(choice, dict):
                continue
            delta = choice.get("delta")
            if not isinstance(delta, dict):
                delta = choice.get("message")
            if not isinstance(delta, dict):
                delta = {}

            content = _extract_content(delta.get("content"))
            reasoning_value = delta.get("reasoning")
            if not isinstance(reasoning_value, str):
                reasoning_value = delta.get("reasoning_content")
            reasoning = reasoning_value if isinstance(reasoning_value, str) else None
            reasoning_details = delta.get("reasoning_details")
            tool_calls_value = delta.get("tool_calls")
            tool_calls = tool_calls_value if isinstance(tool_calls_value, list) else None
            finish_reason = _map_finish_reason(choice.get("finish_reason"))

            if reasoning is not None or reasoning_details is not None or tool_calls or finish_reason:
                yield JaiStreamChunk(
                    content=content,
                    reasoning=reasoning,
                    reasoning_details=reasoning_details,
                    tool_calls=tool_calls,
                    finish_reason=finish_reason,
                )
            elif content is not None:
                yield content
            else:
                yield ""


def _iter_gemini_text(response: Any) -> Iterator[str | JaiStreamChunk]:
    for data in _iter_sse_data(response):
        if data == "[DONE]":
            return
        if not data:
            yield ""
            continue
        try:
            chunk = json.loads(data)
        except json.JSONDecodeError:
            continue
        if not isinstance(chunk, dict):
            continue

        _raise_sse_error(chunk, "Gemini-compatible provider")
        candidates = chunk.get("candidates", [])
        if not isinstance(candidates, list) or not candidates:
            yield ""
            continue

        for candidate in candidates:
            if not isinstance(candidate, dict):
                continue
            content_obj = candidate.get("content")
            parts = content_obj.get("parts", []) if isinstance(content_obj, dict) else []
            if not isinstance(parts, list):
                parts = []
            visible: list[str] = []
            thoughts: list[str] = []
            tool_calls: list[dict[str, Any]] = []
            for part in parts:
                if not isinstance(part, dict):
                    continue
                text = part.get("text")
                if isinstance(text, str):
                    (thoughts if part.get("thought", False) else visible).append(text)
                function_call = part.get("functionCall")
                if isinstance(function_call, dict) and isinstance(function_call.get("name"), str):
                    tool_calls.append({
                        "index": len(tool_calls),
                        "id": f"call_{uuid.uuid4().hex[:24]}",
                        "type": "function",
                        "function": {
                            "name": function_call["name"],
                            "arguments": json.dumps(function_call.get("args", {}), ensure_ascii=False),
                        },
                    })

            finish_reason = _map_finish_reason(candidate.get("finishReason"))
            content_text = "".join(visible)
            reasoning_text = "".join(thoughts)
            if reasoning_text or tool_calls or finish_reason:
                yield JaiStreamChunk(
                    content=content_text or None,
                    reasoning=reasoning_text or None,
                    tool_calls=tool_calls or None,
                    finish_reason=finish_reason,
                )
            elif content_text:
                yield content_text
            else:
                yield ""


def _open_context(
    url: str,
    *,
    request: dict[str, Any],
    headers: dict[str, str],
    timeout: float,
) -> tuple[Any, Any]:
    """Open an HTTP streaming response and return its context + response."""
    context = http_client.stream(
        "POST", url, json=request, headers=headers, timeout=timeout
    )
    try:
        response = context.__enter__()
    except BaseException as exc:
        context.__exit__(type(exc), exc, exc.__traceback__)
        raise
    return context, response


def _close_stream(context: Any) -> None:
    """Close an HTTP stream context without leaking cleanup errors."""
    exit_method = getattr(context, "__exit__", None)
    if callable(exit_method):
        exit_method(None, None, None)
        return
    close_method = getattr(context, "close", None)
    if callable(close_method):
        close_method()


def _managed_stream(
    url: str,
    *,
    request: dict[str, Any],
    headers: dict[str, str],
    timeout: float,
    parser: Callable[[Any], Iterator[Any]],
) -> _ManagedStream:
    return _ManagedStream(
        lambda: _open_context(
            url, request=request, headers=headers, timeout=timeout
        ),
        parser,
    )


def openai_chat_completion(
    url: str,
    *,
    request: dict[str, Any],
    headers: dict[str, str],
    timeout: float,
) -> dict[str, Any] | Iterator[Any]:
    """Send an OpenAI-compatible chat request."""

    if not request.get("stream"):
        response = http_client.post(url, json=request, headers=headers, timeout=timeout)
        response.raise_for_status()
        return response.json()

    return _managed_stream(
        url,
        request=request,
        headers=headers,
        timeout=timeout,
        parser=_iter_openai_text,
    )


def gemini_sse_completion(
    url: str,
    *,
    request: dict[str, Any],
    headers: dict[str, str],
    timeout: float,
) -> Iterator[Any]:
    """Stream content and thought deltas from a Gemini-compatible SSE endpoint."""

    return _managed_stream(
        url,
        request=request,
        headers=headers,
        timeout=timeout,
        parser=_iter_gemini_text,
    )
