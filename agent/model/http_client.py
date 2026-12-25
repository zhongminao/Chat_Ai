"""Cancellable async HTTP requests behind the synchronous model stream interface."""
import asyncio
import json
from contextlib import closing
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from httpx import ReadError, ReadTimeout, RemoteProtocolError
from openai import APIConnectionError, APIError, APIStatusError, AsyncOpenAI, AsyncStream, DefaultAsyncHttpxClient

from ..core.cancellation import ExecutionContext, RunCancelled
from .protocol import ModelStreamInterrupted
from .stream_observability import HEADER, ModelStreamTiming, opening, request_started, response_started


class ModelHttpClient:
    def __init__(self, **options):
        self.client = AsyncOpenAI(http_client=DefaultAsyncHttpxClient(trust_env=False, follow_redirects=False, event_hooks={
            "request": [request_started], "response": [response_started],
        }), **options)
        self.loop = asyncio.new_event_loop()

    def _wait(self, operation, context: ExecutionContext | None):
        task = asyncio.ensure_future(operation, loop=self.loop)
        remove = (context.cancellation.add_callback(
            lambda: self.loop.call_soon_threadsafe(task.cancel)
        ) if context else lambda: None)
        try:
            return self.loop.run_until_complete(task)
        except (asyncio.CancelledError, Exception):
            if context:
                context.cancellation.raise_if_cancelled()
            raise
        finally:
            remove()

    def stream(self, options: dict, context: ExecutionContext | None = None, *, parse=None):
        timing = ModelStreamTiming("chat_completions")
        extra = {key: value for key, value in (options.get("extra_headers") or {}).items()
                 if key.lower() != HEADER.lower()}
        extra[HEADER] = timing.request_id
        try:
            yield from self._observe(lambda: self.client.chat.completions.create(
                **{**options, "extra_headers": extra},
            ), context, timing, parse)
        except APIStatusError as exc:
            # The turn journal stores exception messages. Keep the SDK status
            # type, but don't let a provider echo prompts or auth into it.
            raise type(exc)(f"Chat Completions 请求失败（HTTP {exc.status_code}）",
                            response=exc.response, body=None) from None
        except APIError as exc:
            raise RuntimeError(f"Chat Completions 请求失败（{type(exc).__name__}）") from None

    def stream_responses(self, options: dict, context: ExecutionContext | None = None, *, parse=None):
        if context:
            context.cancellation.raise_if_cancelled()
        body = json.dumps(options, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
        if len(body) > 64 * 1024 * 1024:
            raise ValueError("Responses 请求超过 64 MiB，请缩短或压缩视频，或减少其他附件。")
        # The typed SDK may not know a proxy's inline `input_video` extension.
        # Send exactly the measured JSON and parse the SDK's raw SSE dictionaries.
        timing = ModelStreamTiming("responses")
        try:
            yield from self._observe(lambda: self.client.post(
                "/responses", cast_to=dict[str, Any], content=body, stream=True, stream_cls=AsyncStream[dict[str, Any]],
                options={"headers": {"Content-Type": "application/json", "Accept": "text/event-stream",
                                     HEADER: timing.request_id}},
            ), context, timing, parse)
        except APIStatusError as exc:
            if exc.status_code == 404:
                raise RuntimeError("Responses 返回 HTTP 404，请确认网关已开放 /responses 且当前线路支持该模型。") from None
            # A proxy error can reflect the inline media back; it must not enter the journal.
            raise RuntimeError(f"Responses 请求失败（HTTP {exc.status_code}）") from None
        except APIError as exc:
            raise RuntimeError(f"Responses 请求失败（{type(exc).__name__}）") from None

    def _observe(self, open_stream, context, timing, parse):
        outcome = "error"
        try:
            with closing(self._stream(open_stream, context, timing)) as events:
                if parse is None:
                    yield from events
                else:
                    with closing(parse(events)) as chunks:
                        for chunk in chunks:
                            timing.chunk(bool(chunk.content))
                            yield chunk
            outcome = "completed"
        except (RunCancelled, asyncio.CancelledError):
            outcome = "cancelled"
            raise
        except GeneratorExit:
            outcome = "cancelled" if context and context.cancellation.is_cancelled() else "closed"
            raise
        except ModelStreamInterrupted:
            outcome = "interrupted"
            raise
        except APIStatusError:
            outcome = "http_error"
            raise
        finally:
            timing.report(outcome)

    def _stream(self, open_stream, context: ExecutionContext | None, timing: ModelStreamTiming):
        if context:
            context.cancellation.raise_if_cancelled()
        response = None
        try:
            # HTTP hooks see the timing only while opening this request (including
            # existing SDK retries); no ContextVar state lasts across generator yields.
            token = opening.set(timing)
            try:
                response = self._wait(open_stream(), context)
            except APIConnectionError as exc:
                # The SDK already applied its existing pre-stream retry policy.
                # Do not treat DNS, connection refusal, or configuration as an interrupted turn.
                if isinstance(exc.__cause__, (RemoteProtocolError, ReadError)):
                    raise ModelStreamInterrupted("Model connection closed before streaming.") from None
                raise
            finally:
                opening.reset(token)
            iterator = response.__aiter__()
            while True:
                if context:
                    context.cancellation.raise_if_cancelled()
                try:
                    raw = self._wait(anext(iterator), context)
                except StopAsyncIteration:
                    break
                except (RemoteProtocolError, ReadError, ReadTimeout):
                    raise ModelStreamInterrupted("Model connection interrupted while streaming.") from None
                if context:
                    context.cancellation.raise_if_cancelled()
                timing.decoded()
                yield raw
        finally:
            if response is not None:
                self.loop.run_until_complete(response.close())

    def post_json(self, path: str, body: dict, context: ExecutionContext | None = None):
        """Cancellable provider auxiliary request, using the same HTTP resources."""
        if context:
            context.cancellation.raise_if_cancelled()
        base = urlsplit(str(self.client.base_url))
        url = urlunsplit((base.scheme, base.netloc, base.path.rstrip("/").removesuffix("/v1") + path, "", ""))

        return self._wait(self.client.post(url, cast_to=dict[str, Any], body=body), context)

    def close(self):
        if not self.loop.is_closed():
            try:
                self.loop.run_until_complete(self.loop.shutdown_asyncgens())
                self.loop.run_until_complete(self.client.close())
            finally:
                self.loop.close()
