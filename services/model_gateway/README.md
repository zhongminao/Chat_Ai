# Optional cloud model gateway

This loopback-only gateway forwards requests to fixed cloud APIs. It does not run,
start, or proxy local models. It can run alongside the old API gateway on `18100` until clients have switched.

From the repository root, make `GPT_API_KEY` and/or `DEEPSEEK_API_KEY` available in
your shell environment, then run in the foreground:

```sh
python -m pip install -r services/model_gateway/requirements.txt
python services/model_gateway/gateway.py --config services/model_gateway/config.example.yaml
```

The example listens at `127.0.0.1:18101`. Use these API base paths:

| Provider | Base path | Upstream key environment variable | Generation API |
|---|---|---|---|
| Passion8 chat | `/gpt-chat/v1` | `GPT_API_KEY` | `/chat/completions` |
| Passion8 dedicated Responses | `/gpt-res/v1` | `GPT63_API_KEY` | `/responses` |
| DeepSeek | `/deepseek/v1` | `DEEPSEEK_API_KEY` | `/chat/completions` |

Each split GPT route uses its own key for both discovery and generation, with no fallback.
A route configured with `protocol: chat` or `protocol: responses` rejects the other
protocol with `404`. The implicit-protocol `/gpt/v1` route remains available for legacy clients.
The upstream HTTP connection pool reuses connections idle for up to 120 seconds.
This is an idle reuse limit, not a timeout for active streams.
The gateway supplies upstream credentials from the environment; it does not forward
client credentials or authenticate local callers. Do not expose it beyond loopback.
A provider with `enabled: false` returns `503`. A request also returns `503`
if the key selected for that request is missing.

For legacy shared routes, optional `api_key_env_by_model` maps exact model IDs to
key environment variable names for generation only. Matched models do not fall
back to the provider key. Discovery and other models still use the provider key,
so this mapping cannot add models to the catalog. Generation requests must provide
a JSON object with a model ID when this mapping is configured.

`dedicated_route: true` marks all discovered models on a dedicated provider route;
models with a dedicated key mapping also get this flag. It describes routing, not
line health, and exposes no credential or environment variable name.

- `GET /health` reports gateway liveness only.
- `POST /{provider}/v1/chat/completions` forwards the request body as-is, streams the
  upstream response, and cancels upstream work on downstream disconnect.
- `POST /gpt-res/v1/responses` (or `/gpt/v1/responses` on the legacy route)
  forwards to GPT's upstream `/responses` without
  converting the body or SSE events. For inline MP4 with an upstream that supports
  it, send an `input_video` item with `video_url: "data:video/mp4;base64,..."`.
  Read text from `response.output_text.delta` events. The complete JSON request
  must fit in 64 MiB; leave room for Base64 expansion and the rest of the body.
  No video decoding, file upload route, or other Responses methods are provided.
- `GET /{provider}/v1/models` makes one upstream `GET /models` per request (no cache,
  retries, or chat probes). Model entries include `reasoning_efforts` when known and
  `default_reasoning_effort` when known and present in that list. Valid upstream
  standardized levels take precedence. For DeepSeek native `effort.supported_levels`,
  the gateway prepends `none` if absent and uses it as the default to keep thinking off by default.
  GPT's example `reasoning_fallback` attaches levels only to matching discovered IDs;
  it never creates a model entry.

Tests use fake credentials and mock or ephemeral loopback upstreams:

```sh
python -m unittest discover -s services/model_gateway -v
```

## Host deployment

The host runs this gateway as the independent user service
`chat-ai-model-gateway.service`, with its own virtual environment and configuration
under `~/.local/share/chat-ai-model-gateway/`. The deployed port is `18100`;
`18101` in the repository example is for standalone testing. The deployed service
loads its credentials from `~/.config/chat_ai/chat.env`. Ordinary chat_ai deployments
do not restart this service. The local-model gateway and the existing KVM tunnel
are managed separately.

## Model stream timing

The Agent and this cloud gateway write one `model_stream` JSON summary each at
INFO, not a line per chunk. In Uvicorn's normal logging configuration these go
through `uvicorn.error.model_stream.agent` and `uvicorn.error.model_stream.gateway`.
An embedded or CLI process can enable those loggers explicitly. Gateway Uvicorn
access logging is disabled so query strings do not enter access logs.

Join on `request_id`: the Agent assigns one UUIDv4 per Chat Completions or
Responses request and sends it in `X-ChatAI-Stream-ID`. Existing SDK retries
before stream delivery keep the same ID; `attempts` counts HTTP sends, so that
ID can match more than one gateway summary. A missing, duplicate, or malformed
header gets a fresh ID at this gateway. The cloud gateway does not forward the
ID to the provider. The separate local-model proxy does not gain gateway-side
timing from this code; Agent metrics still apply to local model requests.

- Gateway times start on entry to a recognized generation route. Raw-body times
  are when the gateway reads nonempty upstream bytes; downstream times are
  **after** `await send` of each nonempty ASGI body. This is delivery to the ASGI
  server, not proof the client received the bytes. Local error response bodies
  contribute only to downstream counters. Empty terminating frames do not count.
- Agent times start at HTTP request preparation, after Responses JSON encoding.
  Raw counters describe successful HTTP response bytes observed by HTTPX before
  content decoding. First decoded event, first parsed `ModelChunk`, and first
  nonempty `ModelChunk.content` are separate timemarks. The latter is availability
  of answer text to the turn, not the buffered `message.delta`, browser paint, or
  a measurement of reasoning or tool arguments.
- Durations are monotonic milliseconds relative to each process's own request
  start. Compare stages within a summary; do not subtract the two clocks.
  Inter-chunk gaps are between nonempty observations and can include backpressure
  or consumer time; they are not upstream token-generation rates. A milestone
  that was never reached, or a gap with fewer than two observations, is `null`.

The summaries contain only the bounded ID, fixed protocol/outcome labels, status
codes, timings, and counts. They do not contain URLs, headers, prompts, delta
content, credentials, tokens, or upstream exception messages. No stream buffering,
replays, or additional model requests are introduced.
