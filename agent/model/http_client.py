"""Cancellable async HTTP requests behind the synchronous model stream interface."""
import asyncio
import json
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from openai import APIError, APIStatusError, AsyncOpenAI, AsyncStream, DefaultAsyncHttpxClient

from ..core.cancellation import ExecutionContext


class ModelHttpClient:
    def __init__(self, **options):
        self.client = AsyncOpenAI(http_client=DefaultAsyncHttpxClient(trust_env=False), **options)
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

    def stream(self, options: dict, context: ExecutionContext | None = None):
        yield from self._stream(lambda: self.client.chat.completions.create(**options), context)

    def stream_responses(self, options: dict, context: ExecutionContext | None = None):
        if context:
            context.cancellation.raise_if_cancelled()
        body = json.dumps(options, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
        if len(body) > 64 * 1024 * 1024:
            raise ValueError("Responses 请求超过 64 MiB，请缩短或压缩视频，或减少其他附件。")
        # The typed SDK may not know a proxy's inline `input_video` extension.
        # Send exactly the measured JSON and parse the SDK's raw SSE dictionaries.
        client = self.client.with_options(max_retries=0)
        try:
            yield from self._stream(lambda: client.post(
                "/responses", cast_to=dict[str, Any], content=body, stream=True, stream_cls=AsyncStream[dict[str, Any]],
                options={"headers": {"Content-Type": "application/json", "Accept": "text/event-stream"}},
            ), context)
        except APIStatusError as exc:
            if exc.status_code == 404:
                raise RuntimeError("Responses 返回 HTTP 404，请确认网关已开放 /responses 且当前线路支持该模型。") from None
            # A proxy error can reflect the inline media back; it must not enter the journal.
            raise RuntimeError(f"Responses 请求失败（HTTP {exc.status_code}）") from None
        except APIError as exc:
            raise RuntimeError(f"Responses 请求失败（{type(exc).__name__}）") from None

    def _stream(self, open_stream, context: ExecutionContext | None):
        if context:
            context.cancellation.raise_if_cancelled()
        response = None
        try:
            response = self._wait(open_stream(), context)
            iterator = response.__aiter__()
            while True:
                if context:
                    context.cancellation.raise_if_cancelled()
                try:
                    raw = self._wait(anext(iterator), context)
                except StopAsyncIteration:
                    break
                if context:
                    context.cancellation.raise_if_cancelled()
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
