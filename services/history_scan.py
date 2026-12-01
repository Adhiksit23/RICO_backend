"""Read complete intervals from newest-first, page-numbered IoT endpoints."""
from datetime import timedelta


class IncompleteScan(RuntimeError):
    def __init__(self, start, end, page, reason):
        self.page = page
        self.checkpoint = None
        self.saved = 0
        super().__init__(f'{start.isoformat()} to {end.isoformat()}, page {page}: {reason}')


def _has_more(body, rows, page):
    meta = body.get('pagination') or body.get('meta') or {}
    has_next = meta.get('hasNextPage', meta.get('has_next_page'))
    total = next((int(meta[k]) for k in ('totalPages', 'total_pages', 'lastPage')
                  if meta.get(k) is not None), None)
    if has_next is not None and not isinstance(has_next, bool):
        raise ValueError('invalid hasNextPage')
    if total is not None and (total < 0 or (rows and page > total)
                              or (has_next is not None and has_next != (page < total))):
        raise ValueError('inconsistent pagination')
    more = has_next if has_next is not None else (page < total if total is not None else bool(rows))
    if not rows and (more or (page > 1 and total is not None and page <= total)):
        raise ValueError('empty page before end of history')
    return more


def scan_windows(start, end, fetch, field, *, max_pages=50, stop_after=None):
    """Yield (completed end, [(page, row)]). Split dense intervals oldest first.

    Without pagination metadata, only an empty page proves exhaustion. The
    optional stop predicate is for fast inspection polls, never checkpointed.
    """
    pending = []
    for page in range(1, max_pages + 1):
        try:
            body = fetch(start, end, page)
            if body.get('success') is False:
                raise ValueError('upstream reported failure')
            rows = body[field]
            if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
                raise ValueError(f'invalid {field} array')
            more = _has_more(body, rows, page)
            pending.extend((page, row) for row in rows)
            done = not more or (stop_after is not None and stop_after(rows))
        except Exception as exc:
            raise IncompleteScan(start, end, page, str(exc)) from exc
        if done:
            yield end, pending
            return

    seconds = int((end - start).total_seconds())
    if seconds < 2:
        raise IncompleteScan(start, end, page, 'page limit at minimum window size')
    del pending
    middle = start + timedelta(seconds=seconds // 2)
    for lo, hi in ((start, middle), (middle, end)):
        yield from scan_windows(lo, hi, fetch, field, max_pages=max_pages, stop_after=stop_after)
