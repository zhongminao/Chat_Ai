"""Search visible archived conversation text without a second event store."""
from contextlib import closing


SEARCH_TEXT = {'turn.started': 'prompt', 'guidance.applied': 'content',
               'model.interrupted': 'answer', 'turn.completed': 'answer', 'turn.cancelled': 'answer',
               'turn.failed': 'answer'}


def _contains(events, query):
    tail = ''
    with closing(events.iter_records()) as records:
        for event in records:
            kind = event['type']
            if kind == 'message.delta':
                text = tail + event['text'].casefold()
                if query in text:
                    return True
                tail = text[-(len(query) - 1):] if len(query) > 1 else ''
            elif kind in ('model.started', 'model.completed', 'turn.started'):
                tail = ''
            if kind in SEARCH_TEXT and query in (event.get(SEARCH_TEXT[kind]) or '').casefold():
                return True
    return False


def search_archives(store, owner_id, query):
    matches = []
    for item in store.list_summaries(owner_id):
        if not item['archived'] or item['empty'] or item['parent_session_id']:
            continue
        identifier = item['id']
        if query in (item['title'] or '').casefold():
            matches.append(identifier)
            continue
        try:
            if _contains(store.open(identifier).events, query):
                matches.append(identifier)
        except FileNotFoundError:
            # The session may have been deleted after the summary snapshot.
            try:
                store.path(identifier)
            except FileNotFoundError:
                continue
            raise
    return matches
