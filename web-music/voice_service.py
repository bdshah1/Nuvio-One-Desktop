"""Scoped, asynchronous Home Assistant voice presets for the existing Cast controller."""
from dataclasses import dataclass, field
from collections import deque, OrderedDict
import hashlib
import hmac
import http.client
import json
import math
import os
from pathlib import Path
import re
import threading
import time
import uuid

import media_service as media
from catalog import long_radio_track


VOICE_PREFIX = "/cast/web/voice/v1/"
START_PATH = VOICE_PREFIX + "start"
ALIASES_PATH = VOICE_PREFIX + "aliases"
JOB_PATH = re.compile(VOICE_PREFIX + r"jobs/([a-f0-9-]{36})")
TOKEN = re.compile(r"[a-f0-9]{64}")
START_SECONDS = 150
JOB_SECONDS = 600
DEDUPE_SECONDS = 10
MAX_JOBS = 64
MAX_REQUESTS = 256
RADIO_START_CACHE_SECONDS = 300
RADIO_START_CACHE_LIMIT = 32
ERRORS = frozenset(("cast_receiver_busy", "cast_receiver_unavailable", "cast_load_failed",
                    "cast_source_unavailable", "cast_stop_failed", "cast_takeover_failed", "resolver_busy", "resolver_timeout",
                    "session_limit", "resolver_rate_limit", "voice_unauthorized", "voice_authority_unavailable",
                    "no_browser_hls", "media_unavailable", "retained_music_expired", "profile_unverified",
                    "cast_ended", "voice_cancelled", "voice_deadline", "voice_start_failed",
                    "catalog_busy", "catalog_unavailable", "radio_no_tracks", "shared_storage_unavailable",
                    "shared_audio_unavailable", "shared_backend_conflict", "shared_backend_unavailable", "shared_playlist_empty"))


def fail(status, code):
    return media.ServiceError(status, code)


def token_for(authorization):
    if not isinstance(authorization, str) or not authorization.startswith("Bearer "):
        raise fail(401, "voice_unauthorized")
    token = authorization[7:]
    if not TOKEN.fullmatch(token):
        raise fail(401, "voice_unauthorized")
    return token


def uuid_for(value):
    try:
        if not isinstance(value, str) or str(uuid.UUID(value)) != value:
            raise ValueError()
        return value
    except (ValueError, TypeError, AttributeError):
        raise fail(400, "invalid_voice_request") from None


@dataclass(frozen=True)
class Preset:
    id: str
    owner: tuple
    profile: int
    device: str
    video: str | None
    title: str
    retained_id: str | None = None
    radio_seeds: tuple = ()
    playlist_id: str | None = None
    catalog_playlist_id: str | None = None
    entries: tuple = field(default=(), compare=False)

    @classmethod
    def from_row(cls, row):
        try:
            if row.get("playlist_id") is not None:
                playlist=uuid_for(row["playlist_id"])
                entries=row["entries"]
                if (isinstance(entries, list) and len(entries) == 1 and isinstance(entries[0], dict)
                        and set(entries[0]) == {"listId", "catalogId", "provider", "kind"}
                        and entries[0].get("listId") == playlist
                        and entries[0].get("provider") == "youtube"
                        and entries[0].get("kind") == "playlist"
                        and isinstance(entries[0].get("catalogId"), str)
                        and re.fullmatch(r"[A-Za-z0-9_-]{3,160}", entries[0]["catalogId"])):
                    grant = cls(uuid_for(row["grant_id"]), (uuid_for(row["account_id"]), uuid_for(row["profile_uuid"])),
                                row["profile_index"], uuid_for(row["receiver_id"]), None, row["title"],
                                playlist_id=playlist, catalog_playlist_id=entries[0]["catalogId"])
                    if type(grant.profile) is not int or not 1 <= grant.profile <= 6 or not isinstance(grant.title, str) or not 1 <= len(grant.title) <= 200:
                        raise ValueError()
                    return grant
                grant=cls(uuid_for(row["grant_id"]), (uuid_for(row["account_id"]),uuid_for(row["profile_uuid"])),
                          row["profile_index"],uuid_for(row["receiver_id"]),None,row["title"],playlist_id=playlist,
                          entries=tuple(entries))
                if (type(grant.profile) is not int or not 1<=grant.profile<=6 or not isinstance(grant.title,str)
                        or not 1<=len(grant.title)<=200 or not isinstance(entries,list) or len(entries)>500
                        or any(not isinstance(entry,dict) or entry.get("listId")!=playlist or uuid_for(entry["id"])!=entry["id"] for entry in entries)):
                    raise ValueError()
                return grant
            grant = cls(uuid_for(row["grant_id"]),
                        (uuid_for(row["account_id"]), uuid_for(row["profile_uuid"])),
                        row["profile_index"], uuid_for(row["receiver_id"]),
                        row["video_id"], row["title"], row.get("retained_id"),
                        tuple(row["radio_seeds"]) if row.get("radio_seeds") is not None else ())
            if (type(grant.profile) is not int or not 1 <= grant.profile <= 6
                    or not isinstance(grant.video, str) or not media.VIDEO_ID.fullmatch(grant.video)
                    or not isinstance(grant.title, str) or not 1 <= len(grant.title) <= 200
                    or (grant.retained_id is not None and
                        (not isinstance(grant.retained_id, str) or not re.fullmatch(r"[a-f0-9]{32}", grant.retained_id)))
                    or (row.get("radio_seeds") is not None and
                        (not isinstance(row["radio_seeds"], list) or not 1 <= len(grant.radio_seeds) <= 3
                         or any(not isinstance(seed, str) or not media.VIDEO_ID.fullmatch(seed) for seed in grant.radio_seeds)
                         or len(set(grant.radio_seeds)) != len(grant.radio_seeds)
                         or grant.radio_seeds[0] != grant.video or grant.retained_id is not None))):
                raise ValueError()
            return grant
        except (KeyError, TypeError, ValueError, media.ServiceError):
            raise fail(503, "voice_authority_unavailable") from None


class Authority:
    """The existing Home API, using only a publishable key and the presented capability."""
    def __init__(self, api_key):
        if (not isinstance(api_key, str) or not 1 <= len(api_key) <= 8192
                or any(not 33 <= ord(char) <= 126 for char in api_key)):
            raise ValueError("Invalid voice API key")
        self.api_key = api_key

    def call(self, rpc, fields, maximum):
        conn = None
        try:
            conn = media.home_account_connection(3)
            conn.request("POST", "/rest/v1/rpc/" + rpc,
                         json.dumps(fields),
                         {"Content-Type": "application/json", "apikey": self.api_key})
            with conn.getresponse() as response:
                if response.status in (401, 403):
                    raise fail(401, "voice_unauthorized")
                if response.status != 200:
                    raise fail(503, "voice_authority_unavailable")
                body = response.read(maximum + 1)
                if len(body) > maximum:
                    raise ValueError()
                return json.loads(body)
        except (OSError, ValueError, http.client.HTTPException):
            raise fail(503, "voice_authority_unavailable") from None
        finally:
            if conn is not None:
                conn.close()

    def __call__(self, token, alias=None):
        if alias is None:
            rows = self.call("nuvio_voice_resolve", {"p_token":token}, 4096)
        else:
            rows = self.call("nuvio_music_voice_resolve", {"p_token":token,"p_alias":alias}, 2*1024**2)
        if rows == []:
            raise fail(401, "voice_unauthorized")
        if not isinstance(rows,list) or len(rows)!=1:
            raise fail(503,"voice_authority_unavailable")
        return Preset.from_row(rows[0])

    def aliases(self,token):
        result=self.call("nuvio_music_voice_aliases",{"p_token":token},65536)
        if not isinstance(result,list) or len(result)>500 or any(not isinstance(alias,str) or not 1<=len(alias)<=80 for alias in result):
            raise fail(503,"voice_authority_unavailable")
        return result

    def mark_verified(self, token, alias, grant_id):
        try:
            key = Path(os.environ["MUSIC_PLAYLIST_WORKER_TOKEN_FILE"]).read_text(encoding="ascii").strip()
        except (KeyError,OSError,ValueError):
            raise fail(503,"voice_authority_unavailable") from None
        result = self.call("nuvio_music_voice_verified", {"p_token":token,"p_alias":alias,"p_provider_token":key,"p_grant_id":grant_id}, 4096)
        if result is not True:
            raise fail(403,"voice_unauthorized")


@dataclass
class Job:
    preset: Preset
    digest: bytes
    alias: str | None = None
    id: str = field(default_factory=lambda: str(uuid.uuid4()))
    created: float = field(default_factory=time.monotonic)
    updated: float = field(default_factory=time.monotonic)
    state: str = "starting"
    error: str | None = None
    session: str | None = None

    def snapshot(self):
        return {"jobId": self.id, "state": self.state, "error": self.error}


def _normalize_voice_tracks(items, id_key="video"):
    """Normalize voice playlist tracks, skipping entries missing a valid ID or title."""
    normalized = []
    for item in items or ():
        if not isinstance(item, dict):
            continue
        video = item.get(id_key)
        title = str(item.get("title") or "").strip()[:200]
        if not isinstance(video, str) or not media.VIDEO_ID.fullmatch(video) or not title:
            continue
        artist = str(item.get("artist") or "").strip()[:200]
        raw_duration = item.get("duration")
        duration = raw_duration if type(raw_duration) in (int, float) and math.isfinite(raw_duration) and 0 <= raw_duration <= 86400 else 0
        normalized.append({
            "video": video,
            "title": title,
            "artist": artist,
            "duration": duration,
            "album": item.get("album"),
            "year": item.get("year"),
        })
    return normalized


class Voice:
    def __init__(self, controller, authority, accounts, source_for, clock=time.monotonic, wait=time.sleep):
        self.controller, self.authority, self.accounts = controller, authority, frozenset(accounts)
        self.source_for, self.clock, self.wait = source_for, clock, wait
        self.lock = threading.RLock()
        self.slots = threading.BoundedSemaphore(2)
        self.warm_slots = threading.BoundedSemaphore(2)
        self.jobs, self.requests = {}, {}
        self.attempts = deque()
        self.radio_start_cache = OrderedDict()

    def resolve(self, token, alias=None):
        preset = self.authority(token) if alias is None else self.authority(token,alias)
        if preset.owner[0] not in self.accounts:
            raise fail(403, "voice_unauthorized")
        if (alias is not None) != bool(preset.playlist_id):
            raise fail(403,"voice_unauthorized")
        return preset

    def aliases(self,authorization):
        token=token_for(authorization)
        return {"aliases":self.authority.aliases(token)}

    def recheck(self, token, preset, alias=None):
        if self.resolve(token,alias) != preset:
            raise fail(403, "voice_unauthorized")

    def station_tracks(self, seeds):
        # Initial recommendations are public catalog data, independent of the
        # owner and receiver. Media grants and audio sources remain job-scoped.
        key = tuple(seeds)
        with self.lock:
            cached = self.radio_start_cache.get(key)
            if cached and self.clock() < cached[0]:
                self.radio_start_cache.move_to_end(key)
                return [track.copy() for track in cached[1]]
            self.radio_start_cache.pop(key, None)
        # Only the first playable recommendation is needed to get the station
        # on air. The Cast radio engine fills the queue using all original seeds
        # in the background once the receiver starts playing.
        try:
            tracks = self.controller.radio_tracks([key[0]], [])
        except media.ServiceError as error:
            if len(key) == 1 or error.code not in ("catalog_unavailable", "radio_no_tracks"):
                raise
            tracks = []
        if len(key) > 1 and (not tracks or long_radio_track(tracks[0])):
            try:
                remaining = self.controller.radio_tracks(list(key[1:]), [])
            except media.ServiceError:
                if not tracks:
                    raise
            else:
                tracks = sorted([*tracks, *remaining], key=long_radio_track)
        if tracks:
            with self.lock:
                self.radio_start_cache[key] = (self.clock() + RADIO_START_CACHE_SECONDS,
                                               tuple(track.copy() for track in tracks))
                self.radio_start_cache.move_to_end(key)
                while len(self.radio_start_cache) > RADIO_START_CACHE_LIMIT:
                    self.radio_start_cache.popitem(last=False)
        return tracks

    def prune(self):
        now = self.clock()
        for key, job in list(self.jobs.items()):
            if job.state != "starting" and now - job.updated > JOB_SECONDS and not self.still_playing(job):
                del self.jobs[key]
        for request, job in list(self.requests.items()):
            if job.id not in self.jobs:
                del self.requests[request]

    def still_playing(self, job, *, include_paused=True):
        if job.state != "playing" or not job.session:
            return False
        try:
            session = self.controller.owned(job.session, job.preset.owner)
        except media.ServiceError:
            return False
        status = session.cast.media_controller.status if session.cast else None
        states = ("PLAYING", "PAUSED", "BUFFERING") if include_paused else ("PLAYING", "BUFFERING")
        return bool(status and self.controller.owns_media(session, status.content_id)
                    and status.player_state in states)

    def submit(self, authorization, body):
        token = token_for(authorization)
        if not isinstance(body, dict) or set(body) not in ({"requestId"},{"requestId","alias"}):
            raise fail(400, "invalid_voice_request")
        request = uuid_for(body["requestId"])
        alias=body.get("alias")
        if "alias" in body and (not isinstance(alias,str) or not 1<=len(alias)<=80 or alias!=alias.strip() or any(ord(c)<32 for c in alias)):
            raise fail(400,"invalid_voice_request")
        with self.lock:
            now = self.clock()
            while self.attempts and now - self.attempts[0] >= 60:
                self.attempts.popleft()
            if len(self.attempts) >= 30:
                raise fail(429, "voice_busy")
            self.attempts.append(now)
        preset = self.resolve(token,alias)
        digest = hashlib.sha256(token.encode("ascii")).digest()
        with self.lock:
            self.prune()
            existing = self.requests.get(request)
            if existing:
                if existing.preset != preset or existing.alias!=alias or not hmac.compare_digest(existing.digest, digest):
                    raise fail(409, "invalid_voice_request")
                return existing.snapshot()
            if len(self.requests) >= MAX_REQUESTS:
                raise fail(429, "voice_busy")
            for job in self.jobs.values():
                recent_failure = job.state != "playing" and self.clock() - job.updated <= DEDUPE_SECONDS
                if (job.preset == preset and job.alias==alias and hmac.compare_digest(job.digest, digest)
                        and (job.state == "starting" or recent_failure
                             or self.still_playing(job, include_paused=not preset.radio_seeds))):
                    self.requests[request] = job
                    return job.snapshot()
            if len(self.jobs) >= MAX_JOBS or not self.slots.acquire(blocking=False):
                raise fail(429, "voice_busy")
            now = self.clock()
            job = Job(preset, digest, alias=alias, created=now, updated=now)
            self.jobs[job.id] = self.requests[request] = job
            try:
                threading.Thread(target=self.run, args=(job, token), daemon=True).start()
            except Exception:
                self.slots.release()
                del self.jobs[job.id]
                del self.requests[request]
                raise fail(503, "voice_start_failed") from None
            return job.snapshot()

    def status(self, authorization, job_id):
        token = token_for(authorization)
        with self.lock:
            self.prune()
            job = self.jobs.get(uuid_for(job_id))
            if not job or not hmac.compare_digest(job.digest, hashlib.sha256(token.encode("ascii")).digest()):
                raise fail(404, "voice_job_missing")
            return job.snapshot()

    def finish(self, job, state, error=None, timings=None):
        with self.lock:
            job.state, job.error, job.updated = state, error, self.clock()
        # Never log bearer, account, source ID, title, media URL or receiver address.
        print(json.dumps({"voiceJob": job.id[:8], "state": state, "error": error, **(timings or {})}), flush=True)

    def run(self, job, token):
        preset = job.preset
        started = time.monotonic()
        deadline = started + START_SECONDS
        timings = {}
        session = None
        succeeded = False
        station_tracks = None
        playlist_track_title = None
        transient_source = ("no_browser_hls", "media_unavailable", "cast_source_unavailable")
        try:
            if preset.playlist_id:
                if preset.catalog_playlist_id:
                    if not self.controller.playlist_tracks:
                        raise fail(503, "catalog_unavailable")
                    catalog_started = time.monotonic()
                    try:
                        tracks = self.controller.playlist_tracks(preset.catalog_playlist_id)
                    except media.ServiceError as error:
                        if error.code not in ("catalog_busy", "catalog_unavailable") or time.monotonic() + 75 >= deadline:
                            raise
                        self.wait(1)
                        tracks = self.controller.playlist_tracks(preset.catalog_playlist_id)
                    timings["catalogMs"] = round((time.monotonic() - catalog_started) * 1000)
                    from cast_service import music_queue_items
                    songs = music_queue_items(_normalize_voice_tracks(tracks))
                    if not songs:
                        raise fail(422, "shared_playlist_empty")
                    playlist_track_title = songs[0]["title"]
                    descriptor = {"kind": "music", "id": preset.id.replace("-", ""), "profile": preset.profile,
                                  "title": songs[0]["title"], "video": songs[0]["video"], "queue": songs[1:]}
                else:
                    if not preset.entries:
                        raise fail(422, "shared_playlist_empty")
                    if all(entry.get("backendId") for entry in preset.entries):
                        descriptor = {"kind":"music-shared", "id":preset.entries[0]["id"], "playlistId":preset.playlist_id,
                                      "sharedRows":preset.entries}
                    else:
                        from cast_service import music_queue_items
                        tracks = [entry.get("track") or {} for entry in preset.entries]
                        songs = music_queue_items(_normalize_voice_tracks(
                            [track for track in tracks if isinstance(track, dict) and track.get("provider") == "youtube"],
                            id_key="id",
                        ))
                        if not songs:
                            raise fail(422, "shared_playlist_empty")
                        playlist_track_title=songs[0]["title"]
                        descriptor = {"kind":"music", "id":preset.id.replace("-", ""), "profile":preset.profile,
                                      "title":songs[0]["title"], "video":songs[0]["video"], "queue":songs[1:]}
                def prepare_source(owner, description, headers):
                    return self.source_for(owner, description, headers, voice=True, deadline=deadline)
            elif preset.retained_id:
                descriptor = {"kind": "music-retained", "id": preset.retained_id,
                              "retainedQueue": [{"id": preset.retained_id, "title": preset.title}]}
                prepare_source = self.source_for
            else:
                descriptor = {"kind": "music", "id": preset.id.replace("-", ""),
                              "profile": preset.profile, "video": preset.video}
                if preset.radio_seeds:
                    if not self.controller.radio_tracks:
                        raise fail(503, "radio_no_tracks")
                    catalog_started = time.monotonic()
                    try:
                        station_tracks = self.station_tracks(preset.radio_seeds)
                    except media.ServiceError as error:
                        if error.code not in ("catalog_busy", "catalog_unavailable") or time.monotonic()+75 >= deadline:
                            raise
                        self.wait(1)
                        station_tracks = self.station_tracks(preset.radio_seeds)
                    if not station_tracks:
                        raise fail(422, "radio_no_tracks")
                    timings["catalogMs"] = round((time.monotonic() - catalog_started) * 1000)
                def prepare_source(owner, description, headers):
                    source_deadline = min(deadline-70, time.monotonic()+65)
                    try:
                        return self.source_for(owner, description, headers, voice=True, deadline=source_deadline)
                    except media.ServiceError as error:
                        if station_tracks or error.code not in transient_source or time.monotonic()+5 >= source_deadline:
                            raise
                        self.wait(1)
                        return self.source_for(owner, description, headers, voice=True, deadline=source_deadline)
            prepare_started = time.monotonic()
            candidates = list(station_tracks or ())
            attempted = []
            attempts = 3 if station_tracks else 1
            for index in range(attempts):
                title = playlist_track_title or preset.title
                if station_tracks:
                    first = candidates.pop(0)
                    title = first.get("title") or preset.title
                    descriptor.update(video=first["video"], queue=[],
                                      radio={"title": preset.title[:120], "seedIds": list(preset.radio_seeds),
                                             "current": first, "recentIds": attempted.copy()})
                data = {"device": preset.device, "title": title, "source": descriptor}
                if preset.playlist_id:
                    data["persistentMusic"] = True
                    data["playlist"] = {
                        "kind": "youtube" if preset.catalog_playlist_id else "library",
                        "id": preset.catalog_playlist_id or preset.playlist_id,
                        "title": preset.title,
                    }
                try:
                    if preset.radio_seeds:
                        # Activating a station explicitly authorizes replacement on
                        # the receiver bound to this grant, including paused apps.
                        self.recheck(token, preset,job.alias)
                        data["takeover"] = True
                    prepared = self.controller.prepare(preset.owner, data, {}, source_for=prepare_source)
                    break
                except media.ServiceError as error:
                    if station_tracks and error.code in transient_source:
                        with self.lock:
                            self.radio_start_cache.pop(tuple(preset.radio_seeds), None)
                    if (not station_tracks or index+1 == attempts or error.code not in transient_source
                            or time.monotonic()+75 >= deadline):
                        raise
                    # If the first source is unavailable, fall back to the full
                    # mixed station recommendations, excluding failed tracks.
                    attempted.append(first["video"])
                    candidates = [track for track in candidates if track["video"] not in attempted]
                    if index == 0 and len(preset.radio_seeds) > 1:
                        try:
                            recommended = self.controller.radio_tracks(list(preset.radio_seeds), attempted)
                        except media.ServiceError:
                            recommended = []
                        if recommended:
                            alternate = [track for track in recommended if track["video"] not in attempted]
                            known = {track["video"] for track in alternate}
                            candidates = alternate + [track for track in candidates if track["video"] not in known]
                    if not candidates:
                        raise
            timings["prepareMs"] = round((time.monotonic() - prepare_started) * 1000)
            cast_started = time.monotonic()
            session = self.controller.owned(prepared["id"], preset.owner)
            session.voice_owned = True
            job.session = session.id
            self.recheck(token, preset,job.alias)
            prime = session.source.warm
            if preset.radio_seeds and prime and self.warm_slots.acquire(blocking=False):
                # Prepare the first remuxed fragment while Cast connects and
                # loads the queue. Playback still lazily retries if warming fails.
                def warm():
                    try:
                        if not session.closed:
                            prime()
                    except Exception:
                        pass
                    finally:
                        self.warm_slots.release()
                try:
                    threading.Thread(target=warm, daemon=True).start()
                except RuntimeError:
                    self.warm_slots.release()
            self.controller.start(session, 0, True)
            receiver_deadline = min(deadline, time.monotonic() + session.startup_seconds)
            seen_owned = False
            while time.monotonic() < receiver_deadline:
                receiver = session.cast.media_controller.status if session.cast else None
                seen_owned = seen_owned or bool(receiver and self.controller.owns_media(session, receiver.content_id))
                if receiver and seen_owned and receiver.idle_reason in ("CANCELLED", "INTERRUPTED"):
                    raise fail(409, "voice_cancelled")
                current = self.controller.status(session, touch=False)
                if current["state"] == "playing" and receiver and self.controller.owns_media(session, receiver.content_id):
                    self.recheck(token, preset,job.alias)
                    receiver = session.cast.media_controller.status if session.cast else None
                    if not receiver or receiver.player_state != "PLAYING" or not self.controller.owns_media(session, receiver.content_id):
                        raise fail(409, "voice_cancelled")
                    if job.alias is not None:
                        try:
                            self.authority.mark_verified(token,job.alias,preset.id)
                        except media.ServiceError as error:
                            # The recheck above already authorized this exact
                            # grant and the receiver confirmed owned playback.
                            # A temporary failure to record verification should
                            # leave the alias eligible for a later verification.
                            # An explicit denial/revocation still stops playback.
                            if error.status != 503:
                                raise
                            timings["verificationDeferred"] = True
                        receiver = session.cast.media_controller.status if session.cast else None
                        if not receiver or receiver.player_state != "PLAYING" or not self.controller.owns_media(session, receiver.content_id):
                            raise fail(409, "voice_cancelled")
                    succeeded = True
                    timings["castMs"] = round((time.monotonic() - cast_started) * 1000)
                    timings["totalMs"] = round((time.monotonic() - started) * 1000)
                    self.finish(job, "playing", timings=timings)
                    return
                if current["state"] in ("finished", "disconnected"):
                    raise fail(503, "cast_load_failed")
                self.wait(0.5)
            raise fail(504, "voice_deadline")
        except media.ServiceError as error:
            code = "cast_receiver_busy" if error.code in ("cast_receiver_preparing", "cast_capacity", "cast_source_busy") else error.code
            if code not in ERRORS:
                code = "voice_start_failed"
            timings["totalMs"] = round((time.monotonic() - started) * 1000)
            self.finish(job, "busy" if code == "cast_receiver_busy" else "failed", code, timings)
        except Exception:
            timings["totalMs"] = round((time.monotonic() - started) * 1000)
            self.finish(job, "failed", "voice_start_failed", timings)
        finally:
            try:
                if session and not session.closed and not succeeded and not session.disconnect_pending:
                    if session.started:
                        # Existing stop checks the exact receiver app and owned content.
                        self.controller.stop(session)
                    else:
                        self.controller.release(session, stop_receiver=False)
            except media.ServiceError:
                # Existing disconnectPending/janitor retains and retries exact ownership.
                pass
            finally:
                self.slots.release()
