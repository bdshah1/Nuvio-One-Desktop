"""Bounded, profile-owned copies of already-prepared Music downloads.

Promote by hard link on the staging filesystem. No phone upload, new encode,
or duplicate file write. Receiver leases keep an active queue readable.
"""
from dataclasses import dataclass, field
import json
import math
import os
from pathlib import Path
import re
import shutil
import tempfile
import threading
import time

from cast_range import byte_range
from media_service import ServiceError

ARTIFACT = re.compile(r"[a-f0-9]{32}")
GIB = 1024**3
MAX_ENTRIES = 2000


@dataclass
class RetainedAudio:
    id: str
    owner: tuple
    directory: Path
    bytes: int
    duration: float
    touched: float
    leases: int = 0
    readers: int = 0
    deleting: bool = False
    cancelled: threading.Event = field(default_factory=threading.Event)

    @property
    def file(self):
        return self.directory / "audio.m4a"


class MusicRetention:
    def __init__(self, root, limit=0, profile_limit=4*GIB, ttl=7*86400, reserve=10*GIB):
        self.root = Path(root) / "retained-music"
        self.limit, self.profile_limit = limit, min(profile_limit, limit)
        self.ttl, self.reserve = ttl, reserve
        self.lock = threading.RLock()
        self.entries = {}
        if not limit:
            return
        self.root.mkdir(mode=0o700, exist_ok=True)
        for path in self.root.iterdir():
            if path.is_symlink() or not path.is_dir():
                continue
            if path.name.startswith(".retain-"):
                shutil.rmtree(path, ignore_errors=True)
                continue
            if not ARTIFACT.fullmatch(path.name):
                continue
            if (path / "delete-pending").exists():
                shutil.rmtree(path, ignore_errors=True)
                continue
            try:
                manifest = path / "receipt.json"
                with manifest.open(encoding="utf-8") as handle:
                    data = json.load(handle)
                owner, size, duration = tuple(data["owner"]), data["bytes"], float(data["duration"])
                file = path / "audio.m4a"
                if (len(owner) != 2 or not all(isinstance(v, str) and v for v in owner) or type(size) is not int or size <= 0
                        or not math.isfinite(duration) or duration <= 0 or file.is_symlink() or manifest.is_symlink()
                        or not file.is_file() or file.stat().st_size != size):
                    raise ValueError()
                self.entries[path.name] = RetainedAudio(path.name, owner, path, size, duration, manifest.stat().st_mtime)
            except (OSError, ValueError, KeyError, TypeError):
                shutil.rmtree(path, ignore_errors=True)
        self.prune()

    def _remove(self, entry):
        if entry.leases or entry.readers:
            return False
        shutil.rmtree(entry.directory, ignore_errors=True)
        if entry.directory.exists():
            return False
        entry.cancelled.set()
        self.entries.pop(entry.id, None)
        return True

    def _touch(self, entry):
        entry.touched = time.time()
        try:
            os.utime(entry.directory / "receipt.json", None)
        except OSError:
            pass

    def _evict(self, owner, size):
        while True:
            entries = list(self.entries.values())
            profile_over = sum(e.bytes for e in entries if e.owner == owner) + size > self.profile_limit
            total_over = sum(e.bytes for e in entries) + size > self.limit or len(entries) + bool(size) > MAX_ENTRIES
            if not profile_over and not total_over:
                return True
            candidates = [e for e in entries if not e.leases and not e.readers and (not profile_over or e.owner == owner)]
            if not candidates or not self._remove(min(candidates, key=lambda e: e.touched)):
                return False

    def prune(self):
        with self.lock:
            now = time.time()
            for entry in list(self.entries.values()):
                if entry.deleting or entry.touched + self.ttl < now:
                    self._remove(entry)
            for owner in {entry.owner for entry in self.entries.values()}:
                self._evict(owner, 0)
            while self.entries and shutil.disk_usage(self.root).free < self.reserve:
                candidates = [e for e in self.entries.values() if not e.leases and not e.readers]
                if not candidates or not self._remove(min(candidates, key=lambda e: e.touched)):
                    break

    def retain(self, job):
        if not self.limit or job.kind != "music" or job.purpose != "download" or job.state != "ready":
            return None
        with self.lock:
            self.prune()
            if job.id in self.entries:
                return self.receipt(job.owner, job.id)
            if (not 0 < job.bytes <= self.profile_limit or shutil.disk_usage(self.root).free < self.reserve
                    or not self._evict(job.owner, job.bytes)):
                return None
            temporary = Path(tempfile.mkdtemp(prefix=".retain-", dir=self.root))
            destination = self.root / job.id
            try:
                os.link(job.file, temporary / "audio.m4a")
                (temporary / "receipt.json").write_text(json.dumps({"owner": job.owner, "bytes": job.bytes,
                    "duration": job.duration}), encoding="utf-8")
                os.rename(temporary, destination)
                self.entries[job.id] = RetainedAudio(job.id, job.owner, destination, job.bytes, job.duration, time.time())
                return job.id
            except OSError:
                return None
            finally:
                if temporary.exists():
                    shutil.rmtree(temporary, ignore_errors=True)

    def receipt(self, owner, identifier):
        with self.lock:
            self.prune()
            entry = self.entries.get(identifier) if isinstance(identifier, str) else None
            if entry and entry.owner != owner:
                raise ServiceError(403, "profile_unverified")
            return entry.id if entry and not entry.deleting and entry.touched + self.ttl >= time.time() else None

    def lease(self, owner, identifier):
        entries, release = self.lease_many(owner, [identifier])
        return entries[identifier], release

    def lease_many(self, owner, identifiers):
        with self.lock:
            self.prune()
            entries = {}
            for identifier in identifiers:
                entry = self.entries.get(identifier) if isinstance(identifier, str) else None
                if entry and entry.owner != owner:
                    raise ServiceError(403, "profile_unverified")
                if not entry or entry.deleting or entry.touched + self.ttl < time.time():
                    raise ServiceError(404, "retained_music_expired")
                entries[identifier] = entry
            for entry in entries.values():
                self._touch(entry)
                entry.leases += 1
        released = False

        def release():
            nonlocal released
            with self.lock:
                if not released:
                    released = True
                    for entry in entries.values():
                        entry.leases -= 1
                    self.prune()

        return entries, release

    def read(self, entry, range_header):
        with self.lock:
            if self.entries.get(entry.id) is not entry or not entry.leases:
                raise ServiceError(410, "retained_music_expired")
            start, end, partial = byte_range(range_header, entry.bytes)
            file = entry.file.open("rb")
            try:
                file.seek(start)
            except Exception:
                file.close()
                raise
            entry.readers += 1
            self._touch(entry)
            return entry, file, start, end, partial, self.done

    def done(self, entry):
        with self.lock:
            entry.readers -= 1
            self.prune()

    def delete(self, owner, identifier):
        with self.lock:
            entry = self.entries.get(identifier) if isinstance(identifier, str) else None
            if entry is None:
                return
            if entry.owner != owner:
                raise ServiceError(403, "profile_unverified")
            (entry.directory / "delete-pending").touch()
            entry.deleting = True
            self._remove(entry)
