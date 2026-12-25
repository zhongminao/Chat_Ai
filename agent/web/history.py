"""Bounded display-history pages over the authoritative event journal.

The first request captures an immutable high-water sequence. Earlier pages use
that same sequence and never include events written after it.
"""

PAGE_EVENTS = 1000
TERMINAL = {'turn.completed', 'turn.cancelled', 'turn.failed'}


def _ends_interaction(record: dict) -> bool:
    # A resumed turn is still the old interaction, not a new page boundary.
    return record['type'] in TERMINAL and not record.get('recoverable')


def _start_of_interaction(records: list[dict]) -> int | None:
    """Do not begin a page with the middle of a turn (including its compaction)."""
    for pos in range(len(records) - 1, -1, -1):
        if records[pos]['type'] == 'turn.started':
            return pos
        if _ends_interaction(records[pos]):
            return pos + 1
    return None


def display_event(event: dict) -> dict:
    # Preserve event sequence numbers; tool continuation data is not display history.
    if event['type'] == 'guidance.queued' and 'fingerprint' in event:
        return {key: value for key, value in event.items() if key != 'fingerprint'}
    if event['type'] == 'tool_call.delta':
        return {key: value for key, value in event.items() if key != 'delta'}
    if event['type'] == 'reasoning.delta':
        return {key: value for key, value in event.items() if key != 'text'}
    if event['type'] == 'model.completed' and 'reasoning_content' in event:
        return {key: value for key, value in event.items() if key != 'reasoning_content'}
    if event['type'] == 'context.compacted' and 'messages' in event:
        return {key: value for key, value in event.items() if key != 'messages'}
    return event


def history_page(log, *, before: int | None = None, through: int | None = None) -> dict:
    latest, _ = log.view_snapshot()
    snapshot = latest if before is None else through
    if snapshot is None or not 0 <= snapshot <= latest or (before is not None and not 1 <= before <= snapshot):
        raise ValueError('Invalid history cursor or snapshot')
    end = snapshot if before is None else before - 1
    after = max(0, end - PAGE_EVENTS)
    recent = log.read(after, through=end) if end else []
    starts_with_terminal = bool(recent and _ends_interaction(recent[0]))
    chunks = [recent[1:] if starts_with_terminal else recent]
    if recent and not starts_with_terminal and recent[0]['type'] != 'turn.started':
        # The nominal page may start in the middle of a turn. Walk back
        # only as far as necessary, using the same frozen high-water mark.
        while after:
            previous = max(0, after - PAGE_EVENTS)
            earlier = log.read(previous, through=after)
            start = _start_of_interaction(earlier)
            chunks.append(earlier[start:])
            if start is not None:
                break
            after = previous
    events = [display_event(event) for chunk in reversed(chunks) for event in chunk]
    minimum = events[0]['seq'] if events else 0
    return {'events': events, 'snapshot_seq': snapshot, 'min_seq': minimum, 'has_more': minimum > 1}
