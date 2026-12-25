"""SSE initialization, bounded history replay and live session events."""
import asyncio
import json
import logging
import queue
from contextlib import aclosing

from anyio import CancelScope
from starlette.responses import StreamingResponse

from ..core.agent_factory import restore_session_model
from ..core.session_runtime import SessionRuntime
from .history import display_event


TERMINAL = {'turn.completed', 'turn.cancelled', 'turn.failed'}
HEARTBEAT = ': heartbeat\n\n'
HEARTBEAT_SECONDS = 15
logger = logging.getLogger(__name__)


def initialize(runtime: SessionRuntime, after: int) -> tuple[dict, list[dict]]:
    with runtime.lock:
        log = runtime.session.events
        # Guidance mutations and publication of an active run use this same
        # lock, so these fields represent the journal high-water mark even
        # though older replay frames follow session.init on the wire.
        sequence, latest = log.view_snapshot()
        reset = after > sequence
        cursor = 0 if reset else after
        changed = latest.get('model.changed', {})
        catalog = runtime.registry.catalog
        model = changed.get('new') or runtime.meta.get('model') or catalog.default().as_dict()
        model = restore_session_model(runtime.registry.config, catalog, model,
                                      explicit=(changed or runtime.meta).get('modelRouteExplicit', False))
        measured = latest.get('context.measured', {})
        usage = ({key: measured[key] for key in ('usedTokens', 'limitTokens', 'estimated')}
                 if measured.get('seq', 0) > changed.get('seq', 0) else None)
        terminal_seq = max(latest.get(kind, {}).get('seq', 0) for kind in TERMINAL)
        started_seq = max(latest.get(kind, {}).get('seq', 0) for kind in ('turn.started', 'turn.resumed'))
        busy = runtime.busy and (not terminal_seq or started_seq > terminal_seq)
        state = {'type': 'session.init', 'id': runtime.session.id, 'seq': sequence, 'after': cursor,
                 'reset': reset, 'busy': busy, 'runId': runtime.steering.run_id if busy else None,
                 'pendingGuidance': runtime.steering.pending,
                 'model': model, 'contextUsage': usage, 'parent_session_id': runtime.parent_session_id,
                 'images': runtime.session.images.list()}
    return state, log.read(cursor, through=sequence) if cursor < sequence else []


def encode(data: dict, sequence: int | None = None) -> str:
    prefix = f'id: {sequence}\n' if sequence is not None else ''
    return prefix + 'data: ' + json.dumps(data, ensure_ascii=False) + '\n\n'


async def _session_frames(runtime: SessionRuntime, after: int, live):
    """Shared replay/live lifecycle, before applying transport framing."""
    # Subscribe before reading the journal so writes during initialization enter the queue.
    channel = runtime.bus.subscribe()
    try:
        state, records = await asyncio.to_thread(initialize, runtime, after)
        cursor = state['after']
        yield state, cursor  # Never acknowledge the replay boundary before its events.
        for event in records:
            cursor = event['seq']
            yield display_event(event), cursor
        yield {'type': 'session.ready', 'seq': state['seq']}, None
        clock = asyncio.get_running_loop().time
        last_frame = clock()
        while await live():
            try:
                event = channel.get_nowait()
            except queue.Empty:
                await asyncio.sleep(.1)
                if clock() - last_frame >= HEARTBEAT_SECONDS:
                    yield None, None
                    last_frame = clock()
                continue
            if event['seq'] <= cursor:
                continue
            # Recover a gap before advancing, including commits published out of order.
            pending = ([event] if event['seq'] == cursor + 1
                       else await asyncio.to_thread(runtime.session.events.read, cursor))
            for item in pending:
                cursor = item['seq']
                yield display_event(item), cursor
                last_frame = clock()
    finally:
        runtime.bus.unsubscribe(channel)


async def session_events(runtime: SessionRuntime, request, after: int, *, stopping=None, allowed=None):
    async def live():
        return not (stopping is not None and stopping.is_set()) and not await request.is_disconnected()

    async with aclosing(_session_frames(runtime, after, live)) as frames:
        async for data, sequence in frames:
            if allowed is not None and not await allowed():
                break
            yield HEARTBEAT if data is None else encode(data, sequence)


async def mux_session_events(lookup, cursors: dict[str, int], *, stopping=None, allowed=None):
    # Bound the fan-in so large replay batches don't accumulate a second copy
    # of the journal when the connection applies backpressure.
    output: asyncio.Queue[tuple[str, bool]] = asyncio.Queue(maxsize=64)

    async def forward(session_id: str, after: int):
        try:
            runtime = await asyncio.to_thread(lookup, session_id)

            async def live():
                return not runtime.closed

            async with aclosing(_session_frames(runtime, after, live)) as frames:
                async for data, _ in frames:
                    if runtime.closed:
                        break
                    if data is not None:
                        await output.put((encode({'id': session_id, 'event': data}), False))
        except FileNotFoundError:
            error = 'Session not found'
        except Exception:
            logger.exception('Session event stream failed for %r', session_id)
            error = 'Session event stream failed'
        else:  # Registry deletion marks the existing runtime closed.
            error = 'Session not found'
        await output.put((encode({'id': session_id, 'error': error}), True))

    workers = [asyncio.create_task(forward(session_id, after)) for session_id, after in cursors.items()]
    active = len(workers)
    clock = asyncio.get_running_loop().time
    last_frame = clock()
    try:
        while active and not (stopping is not None and stopping.is_set()):
            try:
                frame, failed = await asyncio.wait_for(output.get(), timeout=.1)
            except TimeoutError:
                if clock() - last_frame < HEARTBEAT_SECONDS:
                    continue
                frame = HEARTBEAT
            else:
                active -= failed
            if allowed is not None and not await allowed():
                break
            yield frame
            last_frame = clock()
    finally:
        for worker in workers:
            worker.cancel()
        with CancelScope(shield=True):
            await asyncio.gather(*workers, return_exceptions=True)


class EventStreamingResponse(StreamingResponse):
    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            # A disconnect during send leaves the iterator suspended at yield.
            # Close explicitly instead of waiting for async generator finalization.
            with CancelScope(shield=True):
                await self.body_iterator.aclose()
