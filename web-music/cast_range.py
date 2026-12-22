"""Bounded, receiver-driven reads from an authorized browser File.

Only requested aligned chunks can be submitted. A sender never creates a file
on the server, and cache entries are released with the cast session.
"""
from collections import OrderedDict
from dataclasses import dataclass
import re
import secrets
import threading
import time

from media_service import ServiceError

CHUNK = 1024 * 1024
CACHE_BYTES = 16 * CHUNK
MAX_REQUESTS = 4
LOOKAHEAD_BYTES = 4 * CHUNK
RANGE = re.compile(r"bytes=(\d{0,12})-(\d{0,12})")


def byte_range(header, size):
    """Return inclusive bounds; a missing range is a normal full GET."""
    if header is None:
        return 0, size - 1, False
    match = RANGE.fullmatch(header)
    if not match or not any(match.groups()):
        raise ServiceError(416, "invalid_range")
    first, last = match.groups()
    if not first:
        if int(last) == 0:
            raise ServiceError(416, "invalid_range")
        start, end = max(0, size - int(last)), size - 1
    else:
        start, end = int(first), min(size - 1, int(last)) if last else size - 1
    if start > end or start >= size:
        raise ServiceError(416, "invalid_range")
    return start, end, True


@dataclass
class Request:
    id: str
    offset: int
    length: int
    delivered: float = 0
    readers: int = 0
    data: bytes | None = None


class RangeSource:
    def __init__(self, size, lookahead=0):
        self.size = size
        self.lookahead = min(max(0, lookahead), CACHE_BYTES // 2)
        self.next_window = None
        self.changed = threading.Condition()
        self.cache = OrderedDict()
        self.cached_bytes = 0
        self.pending = {}
        self.closed = False

    def close(self):
        with self.changed:
            self.closed = True
            self.pending.clear()
            self.cache.clear()
            self.cached_bytes = 0
            self.changed.notify_all()

    def live(self):
        if self.closed:
            raise ServiceError(410, "cast_ended")

    def prefetch(self, offset):
        if not self.lookahead:
            return
        with self.changed:
            self.live()
            start = max(0, offset // CHUNK * CHUNK)
            self.next_window = (start, min(self.size, start+self.lookahead))
            self.changed.notify_all()

    def schedule_prefetch(self):
        if self.next_window is None:
            return
        start, end = self.next_window
        for offset in range(start, end, CHUNK):
            if len(self.pending) >= MAX_REQUESTS:
                break
            if offset in self.cache or offset in self.pending:
                continue
            self.pending[offset] = Request(secrets.token_hex(16), offset, min(CHUNK, self.size-offset))

    def read(self, offset, count):
        if offset < 0 or count < 1 or offset + count > self.size or count > CHUNK - offset % CHUNK:
            raise ServiceError(416, "invalid_range")
        aligned = offset // CHUNK * CHUNK
        deadline = time.monotonic() + 10
        with self.changed:
            self.live()
            while aligned not in self.cache and aligned not in self.pending:
                if len(self.pending) < MAX_REQUESTS:
                    self.pending[aligned] = Request(secrets.token_hex(16), aligned, min(CHUNK, self.size - aligned))
                    self.changed.notify_all()
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ServiceError(503, "cast_source_busy")
                self.changed.wait(remaining)
                self.live()
            request = self.pending.get(aligned)
            if request:
                request.readers += 1
            try:
                while aligned not in self.cache and not (request and request.data is not None):
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise ServiceError(503, "cast_source_waiting")
                    self.changed.wait(remaining)
                    self.live()
                data = request.data if request and request.data is not None else self.cache[aligned]
                if aligned in self.cache:
                    self.cache.move_to_end(aligned)
                start = offset - aligned
                return memoryview(data)[start:start + count]
            finally:
                if request:
                    request.readers -= 1
                    if request.readers == 0 and self.pending.get(aligned) is request:
                        self.pending.pop(aligned, None)
                        self.changed.notify_all()

    def next(self):
        deadline = time.monotonic() + 5
        with self.changed:
            self.live()
            while True:
                self.schedule_prefetch()
                now = time.monotonic()
                request = next((r for r in self.pending.values() if now - r.delivered >= 2), None)
                if request:
                    request.delivered = now
                    return {"id": request.id, "offset": request.offset, "length": request.length}
                if now >= deadline:
                    return None
                self.changed.wait(min(1, deadline - now))
                self.live()

    def submit(self, request_id, data):
        with self.changed:
            self.live()
            request = next((r for r in self.pending.values() if r.id == request_id), None)
            if not request:
                return False
            if len(data) != request.length:
                raise ServiceError(400, "invalid_cast_chunk")
            while self.cache and self.cached_bytes + len(data) > CACHE_BYTES:
                _, expired = self.cache.popitem(last=False)
                self.cached_bytes -= len(expired)
            request.data = data
            self.cache[request.offset] = data
            self.cached_bytes += len(data)
            self.pending.pop(request.offset, None)
            self.changed.notify_all()
            return True
