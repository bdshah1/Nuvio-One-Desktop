"""Nuvio private LAN receiver controller (Google Cast and optional HA DLNA)."""
from dataclasses import dataclass, field
import ipaddress
import json
import math
import os
import re
import secrets
import threading
import time
from urllib.parse import urlsplit
from pathlib import Path

import media_service as media
from catalog import radio_options
from cast_range import CHUNK, LOOKAHEAD_BYTES, RangeSource, byte_range
from voice_service import Authority, Voice, ALIASES_PATH, JOB_PATH, START_PATH, VOICE_PREFIX
from ha_dlna import HomeAssistant, movie_playlist, shifted_movie_playlist, prime_airplay_movie

CONTROL = "/cast/web"
MEDIA = "/cast/media"
TOKEN = re.compile(r"[a-f0-9]{32}")
SECRET = re.compile(r"[a-f0-9]{64}")
UUID = re.compile(r"[a-f0-9-]{36}")
MEDIA_PATH = re.compile(MEDIA + r"/([a-f0-9]{32})/([a-f0-9]{64})/(file|[a-zA-Z0-9._/-]{1,150})")
SENDER_PATH = re.compile(CONTROL + r"/(next|chunk)/([a-f0-9]{32})(?:/([a-f0-9]{32}))?")
MAX_SESSIONS = 2
MAX_QUEUE = 500
MAX_PREPARE_BODY = 512 * 1024
FIRST_USE = 120
IDLE_SECONDS = 300
LOCAL_IDLE_SECONDS = 1800
PERSISTENT_FINISHED_IDLE_SECONDS = 900
RECEIVER_STARTUP_SECONDS = 25
NETWORK_STARTUP_SECONDS = 60
MAX_SECONDS = 8 * 3600
MAX_MUSIC_SECONDS = 48 * 3600
RADIO_REFILL_AT = 6
RADIO_WAIT_SECONDS = 120
RADIO_TRACK_LIMIT = 2000
CLIENT_EVENTS = frozenset(("system_enabled", "system_disabled", "system_audio_paused", "system_audio_playing",
    "system_pause_suppressed", "system_resume_suppressed", "system_action", "system_recovery_attempt", "system_recovery_failed",
    "foreground_restored", "status_retry"))


def fault(status, code):
    return media.ServiceError(status, code)


def music_queue_items(items, limit=MAX_QUEUE):
    if (not isinstance(items,list) or len(items)>limit or
            any(not isinstance(item,dict) or not isinstance(item.get("video"),str) or not media.VIDEO_ID.fullmatch(item["video"])
                or not isinstance(item.get("title"),str) or not 1<=len(item["title"])<=200
                or (item.get("artist") is not None and (not isinstance(item.get("artist"),str) or len(item["artist"])>200))
                or type(item.get("duration",0)) not in (int,float) or not math.isfinite(item.get("duration",0))
                or not 0<=item.get("duration",0)<=86400 for item in items)):
        raise fault(400,"invalid_cast_queue")
    normalized=[]
    for item in items:
        track={"video":item["video"],"title":item["title"],"artist":item.get("artist") or "","duration":item.get("duration",0)}
        if isinstance(item.get("album"),str) and item["album"].strip():
            track["album"]=item["album"].strip()[:200]
        if isinstance(item.get("year"),str) and re.fullmatch(r"[0-9]{4}",item["year"]):
            track["year"]=item["year"]
        normalized.append(track)
    return normalized


def music_playlist(value):
    if (not isinstance(value, dict) or value.get("kind") not in ("library", "youtube")
            or not isinstance(value.get("id"), str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,180}", value["id"])
            or not isinstance(value.get("title"), str) or not 1 <= len(value["title"]) <= 200):
        raise fault(400, "invalid_cast_source")
    return {key: value[key] for key in ("kind", "id", "title")}


def private_host(value):
    try:
        address = ipaddress.IPv4Address(value)
        return any(address in ipaddress.IPv4Network(net) for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
    except ValueError:
        return False


class Devices:
    """Use PyChromecast's existing unicast discovery, including group updates."""
    def __init__(self, hosts, allowed=None):
        import pychromecast
        from pychromecast.discovery import CastBrowser, SimpleCastListener
        self.library = pychromecast
        self.hosts = frozenset(hosts)
        self.allowed = frozenset(allowed) if allowed is not None else None
        self.connections = {}
        self.borrowed = {}
        self.retry_at = {}
        self.refresh_failures = {}
        self.device_locks = {}
        self.connection_lock = threading.Lock()
        self.prewarm_stop = threading.Event()
        self.browser = CastBrowser(SimpleCastListener(lambda *_: None), None, list(hosts))
        self.browser.start_discovery()
        self.prewarm_thread = threading.Thread(target=self.prewarm, name="cast-prewarm", daemon=True)
        self.prewarm_thread.start()

    def known(self):
        # Never return a device address or accept one from the browser.
        def authorized(info):
            return info.host in self.hosts and (self.allowed is None or str(info.uuid) in self.allowed)
        known = {str(info.uuid): info for info in list(self.browser.devices.values()) if authorized(info)}
        # An established Cast connection remains usable when a unicast discovery
        # round temporarily loses its host, including a group's coordinator.
        # Prefer a fresh coordinator whenever discovery supplies one.
        for device, (info, cast) in list(self.connections.items()):
            if device not in known and authorized(info) and self.running(cast) and cast.socket_client.is_connected:
                known[device] = info
        return known

    def list(self):
        return [{"id": key, "name": info.friendly_name, "kind": info.cast_type or "cast"}
                for key, info in sorted(self.known().items(), key=lambda item: item[1].friendly_name)]

    def device_lock(self, device):
        # Network waits on one receiver must never lock out another receiver.
        with self.connection_lock:
            return self.device_locks.setdefault(device, threading.Lock())

    def connect(self, device, lease):
        if not lease:
            raise ValueError("Persistent connection requires a session lease")
        info = self.known().get(device)
        if not info:
            raise fault(404, "cast_receiver_unavailable")
        with self.device_lock(device):
            if self.prewarm_stop.is_set():
                raise fault(503, "cast_receiver_unavailable")
            if device in self.borrowed:
                raise fault(409, "cast_receiver_busy")
            # Resolve again after waiting for prewarm, particularly for groups
            # whose coordinator and control port can move during discovery.
            info = self.known().get(device)
            if not info:
                raise fault(404, "cast_receiver_unavailable")
            try:
                cast = self.persistent_connection(device, info, refresh=True)
            except media.ServiceError:
                cached = self.connections.get(device)
                if self.prewarm_stop.is_set():
                    raise
                if cached and cached[1].socket_client.is_alive():
                    failures = self.refresh_failures.get(device,0)+1
                    self.refresh_failures[device]=failures
                    if failures<2:
                        raise
                    # A second explicit connection attempt may recover a
                    # wedged idle socket. No active receiver lease is borrowed
                    # here, and we never overlap transport threads.
                    cast=self.rebuild_connection(device,info)
                    self.refresh_failures.pop(device,None)
                    self.borrowed[device]=lease
                    return cast
                # Preserve the existing second attempt on a failed initial
                # connection, without replacing any still-running socket.
                time.sleep(0.25)
                info = self.known().get(device)
                if not info:
                    raise fault(404, "cast_receiver_unavailable") from None
                cast = self.persistent_connection(device, info, refresh=True)
            self.refresh_failures.pop(device,None)
            self.borrowed[device] = lease
            return cast

    @staticmethod
    def running(cast):
        client = cast.socket_client
        return client.is_alive() and not client.is_stopped

    @staticmethod
    def refresh(cast):
        # An already-connected receiver may continue accepting commands while
        # refusing new TCP sessions. Require a fresh platform acknowledgement,
        # but do not discard a live socket merely because this request times out.
        ready = threading.Event()
        responses = []

        def reply(ok, response):
            responses.append(response if ok else None)
            ready.set()

        try:
            deadline = time.monotonic() + 3
            while Devices.running(cast) and not cast.socket_client.is_connected and time.monotonic() < deadline:
                time.sleep(0.1)
            if not Devices.running(cast) or not cast.socket_client.is_connected:
                raise fault(503, "cast_receiver_unavailable")
            cast.socket_client.receiver_controller.update_status(callback_function=reply)
            if not ready.wait(5):
                raise fault(503, "cast_receiver_unavailable")
            response = responses[0]
            if not isinstance(response, dict) or response.get("type") != "RECEIVER_STATUS" or not isinstance(response.get("status"), dict):
                raise fault(503, "cast_receiver_unavailable")
        except media.ServiceError:
            raise
        except Exception:
            raise fault(503, "cast_receiver_unavailable") from None

    def persistent_connection(self, device, info, refresh=False):
        cached = self.connections.get(device)
        if cached:
            previous_info, cast = cached
            if self.running(cast) and (previous_info.host, previous_info.port) == (info.host, info.port):
                if refresh:
                    try:
                        self.refresh(cast)
                    except media.ServiceError:
                        print(json.dumps({"castConnection":"persistent_refresh_failed", "receiver":device[:8]}), flush=True)
                        raise
                    print(json.dumps({"castConnection":"persistent_reused", "receiver":device[:8]}), flush=True)
                return cast
            disconnect(cast, timeout=7)
            if cast.socket_client.is_alive():
                raise fault(503, "cast_receiver_unavailable")
            self.connections.pop(device)
        self.retry_at[device] = time.monotonic() + 60
        cast = None
        try:
            # Preserve PyChromecast's automatic reconnect during playback.
            # Its per-endpoint exponential backoff bounds retry traffic; a
            # short base interval also permits prompt shutdown.
            cast = self.library.get_chromecast_from_cast_info(info, None, timeout=5, tries=None, retry_wait=2)
            # Retain even a failed-initialization object until its thread has
            # stopped, so retries cannot create overlapping receiver sockets.
            self.connections[device] = (info, cast)
            cast.wait(timeout=6)
            print(json.dumps({"castConnection":"persistent_connected", "receiver":device[:8]}), flush=True)
            return cast
        except Exception:
            disconnect(cast, timeout=7)
            print(json.dumps({"castConnection":"persistent_connect_failed", "receiver":device[:8]}), flush=True)
            raise fault(503, "cast_receiver_unavailable") from None

    def prewarm(self):
        while not self.prewarm_stop.is_set():
            known = self.known()
            for device in known:
                if self.prewarm_stop.is_set():
                    break
                lock = self.device_lock(device)
                if not lock.acquire(blocking=False):
                    continue
                try:
                    if (self.prewarm_stop.is_set() or device in self.borrowed
                            or time.monotonic() < self.retry_at.get(device, 0)):
                        continue
                    info = self.known().get(device)
                    if not info:
                        continue
                    try:
                        self.persistent_connection(device, info)
                    except media.ServiceError:
                        pass
                    self.retry_at[device] = time.monotonic() + 60
                finally:
                    lock.release()
            self.prewarm_stop.wait(2)

    def rebuild_connection(self, device, info):
        cached=self.connections.get(device)
        if cached:
            disconnect(cached[1],timeout=7)
            if cached[1].socket_client.is_alive():
                raise fault(503,"cast_receiver_unavailable")
            self.connections.pop(device,None)
        return self.persistent_connection(device,info,refresh=True)

    def recover_stop(self, device, lease):
        """Recover the control channel only for the exact still-owned lease."""
        with self.device_lock(device):
            if self.borrowed.get(device)!=lease or self.prewarm_stop.is_set():
                raise fault(409,"cast_not_owned")
            cached=self.connections.get(device)
            if cached:
                try:
                    self.refresh(cached[1])
                    return cached[1]
                except media.ServiceError:
                    pass
            info=self.known().get(device)
            if info is None:
                # Cached discovery data remains admitted, but a failed socket
                # cannot authorize a new arbitrary destination.
                if not cached:
                    raise fault(404,"cast_receiver_unavailable")
                info=cached[0]
            return self.rebuild_connection(device,info)

    def release(self, device, cast, lease=None):
        with self.device_lock(device):
            if self.borrowed.get(device)==lease:
                self.borrowed.pop(device,None)
            cached=self.connections.get(device)
            if cached and cached[1] is cast:
                return
        disconnect(cast)

    def transfer(self, device, cast, old_lease, new_lease):
        """Move the exact borrowed socket to another authorized source grant."""
        with self.device_lock(device):
            cached = self.connections.get(device)
            if (not cached or cached[1] is not cast or self.borrowed.get(device) != old_lease
                    or not self.running(cast) or not cast.socket_client.is_connected):
                raise fault(409, "cast_not_owned")
            self.borrowed[device] = new_lease

    def close(self):
        self.prewarm_stop.set()
        if self.prewarm_thread:
            self.prewarm_thread.join(timeout=10)
        with self.connection_lock:
            locks = list(self.device_locks.items())
        for device, lock in locks:
            with lock:
                cached = self.connections.pop(device, None)
                if cached:
                    disconnect(cached[1], timeout=7)
                self.borrowed.pop(device, None)
        self.browser.stop_discovery()


def disconnect(cast, timeout=2):
    if cast:
        try:
            cast.disconnect(timeout=timeout)
        except Exception:
            pass


@dataclass
class Source:
    mime: str
    entry: str = "file"
    file: RangeSource | None = None
    prepared: object = None
    read: object = None
    external: str | None = None
    release: object = None
    renew: object = None
    live: bool = False
    info: dict = field(default_factory=dict)
    fallback: object = None
    next_music: object = None
    native_items: tuple = ()
    prepared_items: dict = field(default_factory=dict)
    file_entries: dict = field(default_factory=dict)
    online_queue: object = None
    warm: object = None
    available: object = None


@dataclass
class Radio:
    title: str
    seeds: list
    recent: list
    tracks: list
    options: dict = field(default_factory=dict)
    pending: bool = False
    retry_at: float = 0
    failures: int = 0
    ready: list = field(default_factory=list)
    waiting_since: float = 0
    skipped_through: int = -1
    append_failures: int = 0
    append_retry_at: float = 0
    advance_failures: int = 0
    advance_retry_at: float = 0
    consecutive_skips: int = 0


def radio_station(value, queue):
    if value is None:
        return None
    if not isinstance(value, dict):
        raise fault(400, "invalid_radio_request")
    title, seeds, recent = value.get("title"), value.get("seedIds"), value.get("recentIds", [])
    if (not isinstance(title,str) or not 1<=len(title)<=120 or not isinstance(seeds,list) or not 1<=len(seeds)<=3
            or not isinstance(recent,list) or len(recent)>100
            or any(not isinstance(video,str) or not media.VIDEO_ID.fullmatch(video) for video in [*seeds,*recent])):
        raise fault(400,"invalid_radio_request")
    first=music_queue_items([value.get("current")],1)
    return Radio(title,list(dict.fromkeys(seeds)),recent,[*first,*queue],options=radio_options(value))


@dataclass
class Session:
    owner: tuple
    device: str
    title: str
    source: Source
    id: str = field(default_factory=lambda: secrets.token_hex(16))
    receiver: str = field(default_factory=lambda: secrets.token_hex(32))
    sender: str = field(default_factory=lambda: secrets.token_hex(32))
    created: float = field(default_factory=time.monotonic)
    touched: float = field(default_factory=time.monotonic)
    cast: object = None
    url: str = ""
    started: bool = False
    loaded: bool = False
    started_at: float = 0
    last_position: float = 0
    last_duration: float = 0
    source_key: tuple | None = None
    queue: list = field(default_factory=list)
    queue_offset: int = 0
    playlist: dict | None = None
    music_video: str | None = None
    advancing: bool = False
    next_music: object = None
    closed: bool = False
    native_last_active: float = 0
    kind: str = "unknown"
    last_logged_state: tuple | None = None
    last_client_events: dict = field(default_factory=dict)
    external_requests: set = field(default_factory=set)
    relay_retry_at: float = 0
    relay_retries: int = 0
    relay_retry_grace: float = 0
    relay_last_motion: float = 0
    relay_sample_at: float = 0
    relay_progress: float = 0
    wants_playback: bool = True
    source_renewed_at: float = 0
    file_waiting: bool = False
    failed_file_bases: set = field(default_factory=set)
    native_window_start: int = 0
    preloaded_tracks: set = field(default_factory=set)
    uncertain_queue_length: int | None = None
    failed_queue_offset: int = -1
    receiver_app_session: str | None = None
    disconnect_pending: bool = False
    disconnect_retry_at: float = 0
    max_lifetime: float = MAX_SECONDS
    dlna: bool = False
    airplay_audio: bool = False
    dlna_movie_variant: str | None = None
    dlna_loaded_urls: set = field(default_factory=set)
    takeover: bool = False
    voice_owned: bool = False
    voice_paused_at: float = 0
    radio: Radio | None = None
    persistent_music: bool = False
    persistent_video: bool = False
    finished_since: float = 0
    replaces_id: str | None = None
    replaced_by: str | None = None
    lock: threading.RLock = field(default_factory=threading.RLock)

    @property
    def prefix(self):
        return f"{MEDIA}/{self.id}/{self.receiver}/"

    @property
    def persistent(self):
        return self.persistent_music or self.persistent_video

    def expired(self):
        now = time.monotonic()
        if self.persistent and self.finished_since:
            return self.closed or now - self.created > self.max_lifetime or now - self.finished_since >= PERSISTENT_FINISHED_IDLE_SECONDS
        idle = LOCAL_IDLE_SECONDS if self.source.file else IDLE_SECONDS
        return self.closed or now - self.created > self.max_lifetime or now - self.touched > (idle if self.started else FIRST_USE)

    @property
    def startup_seconds(self):
        # Relay video and online Music may need an upstream request or encoder
        # window before the receiver can fetch its first playable segment.
        return NETWORK_STARTUP_SECONDS if (not self.source.native_items or self.source.online_queue) and self.kind in ("relay", "relay-vod", "onetube", "music") else RECEIVER_STARTUP_SECONDS

    @property
    def relay_movie(self):
        return self.kind=="relay-vod" or (self.kind=="onetube" and bool(self.source.external and self.source.external.startswith("/iptv/cast/access/")))

    @property
    def detachable_video(self):
        # Only finite video whose relay session and source lifetime are
        # explicitly owned by this cast can survive detaching its Web player.
        return bool(self.persistent_video and self.relay_movie and not self.source.live and not self.source.file
                    and self.source.external and self.source.external.startswith("/iptv/cast/access/") and callable(self.source.release))


class Controller:
    def __init__(self, base, devices, owner_verifier, source_for, radio_tracks=None, dlna=None, playlist_tracks=None):
        parsed = urlsplit(base)
        if parsed.scheme != "http" or not private_host(parsed.hostname) or not parsed.port or parsed.path or parsed.query or parsed.fragment or parsed.username:
            raise ValueError("Cast media base must be a private LAN IP and port")
        self.base, self.devices, self.verify, self.source_for = base, devices, owner_verifier, source_for
        self.radio_tracks = radio_tracks
        self.dlna = dlna
        self.playlist_tracks = playlist_tracks
        self.sessions = {}
        self.reservations = {}
        self.reservation_owners = {}
        self.cancelled_reservations = set()
        self.disconnecting = set()
        self.disconnect_locks = {}
        self.lock = threading.RLock()
        self.stopped = threading.Event()
        self.janitor = threading.Thread(target=self.reap, daemon=True)
        self.janitor.start()

    @staticmethod
    def record(session, event, **fields):
        # Keep diagnostics correlated without account IDs, source IDs,
        # capability URLs, receiver addresses, or arbitrary client content.
        print(json.dumps({"cast": session.id[:8], "kind": session.kind, "event": event,
            "queueOffset": session.queue_offset, **fields}, separators=(",", ":")), flush=True)

    def client_event(self, session, event):
        if not isinstance(event, str) or event not in CLIENT_EVENTS:
            raise fault(400, "invalid_cast_event")
        with session.lock:
            now = time.monotonic()
            if now - session.last_client_events.get(event, 0) >= .1:
                session.last_client_events[event] = now
                self.record(session, event, origin="sender")

    def device_list(self):
        return self.devices.list() + (self.dlna.list() if self.dlna else [])

    def physical_id(self, device):
        return self.dlna.physical_id(device) if self.dlna else device

    def active(self, owner):
        with self.lock:
            sessions = [session for session in self.sessions.values() if session.owner == owner and not session.expired()
                        and not session.replaced_by and not (session.replaces_id and not session.started)]
        devices = {item["id"]: item for item in self.device_list()}
        if self.dlna:
            for item in self.dlna.renderers.values():
                devices.setdefault(item.id, {"id":item.id,"name":item.name,"kind":item.kind})
        result = []
        for session in sessions:
            try:
                status = self.status(session, touch=False)
                if (status["state"] in ("finished", "disconnected") and not session.receiver_app_session
                        and not session.disconnect_pending and not (session.persistent and status["state"] == "finished")):
                    continue
                item = {"id":session.id, "title":session.title,
                    "device": devices.get(session.device, {"id":session.device,"name":"Home receiver","kind":"cast"}),
                    "status":status, "localSource":bool(session.source.file)}
                if session.persistent_music:
                    item["persistentMusic"] = True
                    if session.playlist:
                        item["playlist"] = session.playlist
                if session.persistent_video:
                    item["persistentVideo"] = True
                    item["detachableVideo"] = session.detachable_video
                result.append(item)
            except media.ServiceError:
                pass
        return result

    def reap(self):
        while not self.stopped.wait(2):
            with self.lock:
                sessions = list(self.sessions.values())
            for session in sessions:
                if not session.lock.acquire(blocking=False):
                    continue
                try:
                    # The newer source owns the socket while both capability
                    # grants remain valid until its LOAD is observed.
                    if session.replaced_by:
                        continue
                    if session.started and not session.closed:
                        m = session.cast.media_controller.status if session.cast else None
                        if session.advancing or (m and m.content_id == session.url and m.player_state in ("PLAYING", "PAUSED")):
                            session.touched = time.monotonic()
                        if session.voice_owned:
                            if (session.loaded and not session.disconnect_pending and m
                                    and m.player_state == "IDLE" and m.idle_reason in ("CANCELLED", "INTERRUPTED")):
                                try:
                                    self.stop(session)
                                except media.ServiceError:
                                    pass
                                continue
                            if m and self.owns_media(session, m.content_id) and m.player_state == "PAUSED":
                                session.voice_paused_at = session.voice_paused_at or time.monotonic()
                                if not session.disconnect_pending and time.monotonic() - session.voice_paused_at >= 1800:
                                    try:
                                        self.stop(session)
                                    except media.ServiceError:
                                        pass
                                    continue
                            else:
                                session.voice_paused_at = 0
                    if session.expired():
                        self.release(session)
                    elif session.started:
                        try:
                            if session.disconnect_pending and time.monotonic()>=session.disconnect_retry_at:
                                self.stop(session)
                                continue
                            current=self.status(session, touch=False)
                            if session.radio and current["state"] in ("playing","paused","loading"):
                                self.schedule_radio(session)
                            finished_retained = session.persistent and current["state"] == "finished"
                            if current["state"] in ("finished", "disconnected") and not finished_retained and time.monotonic()-session.touched>=15 and not session.disconnect_pending:
                                self.stop(session)
                                continue
                            if (session.source.renew and current["state"] in ("playing","paused","loading")
                                    and time.monotonic()-session.source_renewed_at>=30):
                                session.source_renewed_at=time.monotonic()
                                threading.Thread(target=self.renew_source,args=(session,session.source.renew),daemon=True).start()
                        except media.ServiceError:
                            pass
                finally:
                    session.lock.release()

    def renew_source(self, session, renew):
        try:
            renew()
        except media.ServiceError as error:
            self.record(session,"relay_renew_failed",reason=error.code)

    def close(self):
        self.stopped.set()
        with self.lock:
            # Resolve newer grants before their retained rollback source.
            sessions = sorted(self.sessions.values(), key=lambda item: not item.replaces_id)
        for session in sessions:
            self.release(session)
        self.devices.close()
        if self.dlna:
            self.dlna.close()

    def lookup(self, key):
        if not isinstance(key, str) or not TOKEN.fullmatch(key):
            raise fault(410, "cast_ended")
        with self.lock:
            session = self.sessions.get(key)
        if not session or session.expired():
            raise fault(410, "cast_ended")
        return session

    def owned(self, key, owner):
        session = self.lookup(key)
        if session.owner != owner:
            raise fault(403, "profile_unverified")
        if session.replaced_by:
            raise fault(410, "cast_ended")
        return session

    def source_session(self, key, token):
        session = self.lookup(key)
        if not session.source.file or not token or not secrets.compare_digest(session.sender, token):
            raise fault(403, "cast_access_denied")
        return session

    def reconnect_sender(self, session):
        with session.lock:
            if not session.source.file or session.closed:
                raise fault(409,"cast_not_owned")
            session.sender=secrets.token_hex(32)
            session.touched=time.monotonic()
            self.record(session,"sender_reconnected")
            return {"sender":session.sender,"size":session.source.file.size}

    def receiver_session(self, key, token):
        session = self.lookup(key)
        if not secrets.compare_digest(session.receiver, token):
            raise fault(403, "cast_access_denied")
        return session

    def prepare(self, owner, data, headers, *, source_for=None):
        device, title, descriptor = data.get("device"), data.get("title"), data.get("source")
        takeover = data.get("takeover", False)
        persistent_music = data.get("persistentMusic", False)
        persistent_video = data.get("persistentVideo", False)
        replace_id = data.get("replaceId")
        if (type(takeover) is not bool or type(persistent_music) is not bool or type(persistent_video) is not bool
                or (persistent_music and persistent_video)
                or (replace_id is not None and (not isinstance(replace_id, str) or not TOKEN.fullmatch(replace_id) or takeover))):
            raise fault(400, "invalid_cast_request")
        if not isinstance(device, str) or not UUID.fullmatch(device) or not isinstance(title, str) or not title.strip() or len(title) > 200 or not isinstance(descriptor, dict):
            raise fault(400, "invalid_cast_request")
        selected = next((item for item in self.device_list() if item["id"] == device), None)
        if selected is None:
            raise fault(404, "cast_receiver_unavailable")
        dlna = selected.get("kind") in ("dlna", "airplay")
        queue = music_queue_items(descriptor.get("queue",[]))
        if queue and descriptor.get("kind")!="music":
            raise fault(400, "invalid_cast_queue")
        kind, identifier = descriptor.get("kind"), descriptor.get("id")
        if not isinstance(kind, str):
            raise fault(400, "invalid_cast_source")
        music = self.music_kind(kind, descriptor.get("mime"))
        video = self.video_kind(kind, descriptor.get("mime"))
        playlist = music_playlist(data["playlist"]) if persistent_music and data.get("playlist") is not None else None
        airplay_audio = selected.get("kind") == "airplay" and selected.get("audio") is True and music
        if (persistent_music and (not music or (dlna and not airplay_audio))) or (persistent_video and not video) or (replace_id and (not music and not video)):
            raise fault(400, "invalid_cast_source")
        if descriptor.get("subtitle") is not None and kind not in ("relay-vod","onetube"):
            raise fault(422,"cast_subtitle_unavailable")
        if dlna and not airplay_audio and (kind not in ("relay", "relay-vod", "onetube", "local") or (kind == "local" and descriptor.get("mime") != "video/mp4")):
            raise fault(422, "cast_dlna_video_only")
        radio=radio_station(descriptor.get("radio"),queue)
        if radio and (kind!="music" or not self.radio_tracks):
            raise fault(400,"invalid_radio_request")
        # A server-owned shared list creates independent receiver grants. The
        # same recording can safely start in multiple rooms simultaneously.
        source_key = (kind, identifier) if kind not in ("local", "music-shared") and isinstance(identifier, str) else None
        with self.lock:
            if self.stopped.is_set():
                raise fault(503, "cast_unavailable")
            if self.physical_id(device) in self.disconnecting:
                raise fault(409, "cast_receiver_preparing")
            if any(self.physical_id(d) == self.physical_id(device) for d in self.reservations):
                raise fault(409, "cast_receiver_preparing")
            same_receiver = [s for s in self.sessions.values() if self.physical_id(s.device) == self.physical_id(device)]
            if len(same_receiver) > 1:
                raise fault(409, "cast_receiver_preparing")
            previous = same_receiver[0] if same_receiver else None
            if replace_id:
                if (not previous or previous.id != replace_id or previous.owner != owner or previous.device != device
                        or previous.expired() or previous.dlna != dlna or not previous.started or previous.disconnect_pending):
                    raise fault(409, "cast_not_owned")
                previous_music = self.music_kind(previous.kind, previous.source.mime)
                previous_video = self.video_kind(previous.kind, previous.source.mime)
                if not ((music and previous_music) or (video and previous_video and persistent_video)
                        or (not dlna and ((persistent_music and previous.persistent_video and previous_video)
                                          or (persistent_video and previous.persistent_music and previous_music)))):
                    raise fault(409, "cast_not_owned")
                # These direct routes issue one rotating receiver ticket per
                # underlying playback ID. Opening another ticket for that
                # same ID would prematurely invalidate our rollback source.
                if source_key and source_key == previous.source_key and kind in ("relay", "onetube"):
                    raise fault(409, "cast_replacement_requires_fresh_source")
            if previous and not takeover and not replace_id:
                raise fault(409, "cast_receiver_busy")
            counted = sum(not s.replaces_id for s in self.sessions.values())
            if counted + len(self.reservations) - int(previous is not None) >= MAX_SESSIONS:
                raise fault(409, "cast_capacity")
            if source_key and (source_key in self.reservations.values() or any(s is not previous and s.source_key == source_key for s in self.sessions.values())):
                raise fault(409, "cast_source_busy")
            self.reservations[device] = source_key
            self.reservation_owners[device] = owner
        source = None
        inserted = False
        try:
            if previous and not replace_id:
                with previous.lock:
                    if not previous.closed:
                        self.record(previous, "takeover_requested")
                        try:
                            self.stop(previous)
                        except media.ServiceError:
                            raise fault(503, "cast_takeover_failed") from None
            if kind == "local":
                size, mime = descriptor.get("size"), descriptor.get("mime")
                if type(size) is not int or not 1 <= size <= 4 * 1024**3 or mime not in ("audio/mp4", "video/mp4"):
                    raise fault(400, "invalid_cast_file")
                source = Source(mime, file=RangeSource(size))
            elif kind == "local-music":
                items = descriptor.get("localQueue")
                if (not isinstance(items, list) or not 1<=len(items)<=MAX_QUEUE
                        or any(not isinstance(item, dict) or type(item.get("size")) is not int or not 1<=item["size"]<=4*1024**3
                               or not isinstance(item.get("title"), str) or not 1<=len(item["title"])<=200
                               or (item.get("artist") is not None and (not isinstance(item.get("artist"), str) or len(item["artist"])>200))
                               or type(item.get("duration")) not in (int,float) or not math.isfinite(item["duration"]) or not 0<item["duration"]<=86400 for item in items)):
                    raise fault(400,"invalid_cast_queue")
                entries = {}
                native_items = []
                offset = 0
                for index, item in enumerate(items):
                    entry = f"track{index+1:04}.m4a"
                    entries[entry] = (offset, item["size"])
                    native_items.append((entry, item["title"], item.get("artist") or "", item["duration"]))
                    offset += item["size"]
                if offset>32*1024**3:
                    raise fault(400,"invalid_cast_queue")
                file = RangeSource(offset, lookahead=LOOKAHEAD_BYTES)
                file.prefetch(0)
                source = Source("audio/mp4",entry=native_items[0][0],file=file,file_entries=entries,native_items=tuple(native_items))
            else:
                if kind == "music":
                    prepared_descriptor = {**descriptor, "title": title, "queue": queue}
                    if source_for is None:
                        prepared_descriptor["profile"] = data.get("profile")
                elif kind == "music-shared":
                    prepared_descriptor = {**descriptor, "profile": data.get("profile")}
                else:
                    prepared_descriptor = descriptor
                source = (source_for or self.source_for)(owner, prepared_descriptor, headers)
            session = Session(owner, device, title, source, source_key=source_key, kind=kind, radio=radio, dlna=dlna, airplay_audio=airplay_audio, takeover=takeover,
                              persistent_music=persistent_music, persistent_video=persistent_video, replaces_id=replace_id, playlist=playlist)
            if kind == "music" and isinstance(descriptor.get("video"), str) and media.VIDEO_ID.fullmatch(descriptor["video"]):
                session.music_video = descriptor["video"]
            if radio and not source.next_music:
                raise fault(422,"cast_source_unavailable")
            if radio or source.online_queue:
                session.max_lifetime=MAX_MUSIC_SECONDS
            elif source.native_items:
                session.max_lifetime=max(MAX_SECONDS,min(MAX_MUSIC_SECONDS,sum(item[3] for item in source.native_items)+3600))
            elif kind=="music" and queue:
                session.max_lifetime=MAX_MUSIC_SECONDS
            if source.next_music:
                session.queue = [(item["video"], item["title"]) for item in queue]
                session.next_music = source.next_music
            session.url = self.base + (source.external or session.prefix + source.entry)
            with self.lock:
                if device in self.cancelled_reservations:
                    raise fault(410, "cast_ended")
                if self.stopped.is_set():
                    raise fault(503, "cast_unavailable")
                if replace_id and (self.sessions.get(replace_id) is not previous or previous.closed or previous.replaced_by):
                    raise fault(409, "cast_not_owned")
                self.sessions[session.id] = session
                inserted = True
            self.record(session, "prepared")
            result = {"id": session.id, "sender": session.sender if source.file else None}
            if session.persistent_video:
                result["detachableVideo"] = session.detachable_video
            return result
        finally:
            with self.lock:
                self.reservations.pop(device, None)
                self.reservation_owners.pop(device, None)
                self.cancelled_reservations.discard(device)
            if source and not inserted:
                if source.file:
                    source.file.close()
                if source.release:
                    try:
                        source.release()
                    except Exception:
                        pass

    @staticmethod
    def music_kind(kind, mime):
        return kind in ("music", "music-file", "music-shared", "music-retained", "local-music") or (kind == "local" and mime == "audio/mp4")

    @staticmethod
    def video_kind(kind, mime):
        return kind in ("relay", "relay-vod", "onetube") or (kind == "local" and mime == "video/mp4")

    def start(self, session, position, autoplay):
        if type(position) not in (int, float) or not math.isfinite(position) or not 0 <= position <= 86400 or type(autoplay) is not bool:
            raise fault(400, "invalid_cast_position")
        with session.lock:
            if session.closed or session.started:
                raise fault(409, "cast_already_started")
            if session.replaces_id:
                self.start_replacement(session, position, autoplay)
                return
            try:
                takeover = session.takeover
                session.takeover = False
                if session.dlna:
                    cast = self.dlna.connect(session.device, takeover=True) if takeover else self.dlna.connect(session.device)
                else:
                    cast = self.devices.connect(session.device, session.id)
                session.cast = cast
                if not session.dlna and not cast.is_idle:
                    if takeover:
                        self.take_over_receiver(cast)
                        self.record(session, "takeover_confirmed")
                    else:
                        self.check_receiver_available(cast)
            except media.ServiceError as error:
                self.record(session, "start_failed", reason=error.code)
                self.release(session, stop_receiver=False)
                raise
            try:
                session.last_position = position
                if session.dlna and session.relay_movie:
                    session.dlna_movie_variant = movie_playlist(session.url)
                self.load(session, position, autoplay)
                self.record(session, "started", startupSeconds=session.startup_seconds)
            except Exception:
                self.record(session, "start_failed", reason="cast_load_failed")
                if session.started:
                    # A LOAD may have reached the receiver before the sender
                    # observed an exception. Retain pending ownership when
                    # the safe stop cannot yet be confirmed.
                    try:
                        self.stop(session)
                    except media.ServiceError:
                        pass
                else:
                    self.release(session)
                raise fault(503, "cast_load_failed") from None

    def replacement_previous(self, session):
        with self.lock:
            return self.sessions.get(session.replaces_id)

    def check_replacement_owner(self, previous):
        """Prove that a fresh receiver status still belongs to this sender."""
        cast = previous.cast
        if previous.dlna:
            cast.check_available()
            return None
        response = self.confirmed_response(cast.socket_client.receiver_controller.update_status, "RECEIVER_STATUS")
        applications = response.get("status", {}).get("applications", [])
        if not isinstance(applications, list) or any(not isinstance(app, dict) for app in applications):
            raise fault(409, "cast_not_owned")
        active = [app for app in applications if not app.get("isIdleScreen")]
        if not active:
            # A receiver can leave its media app when a finite queue ends.
            # An idle receiver is available without stopping another app.
            return None
        if len(active) != 1 or active[0].get("appId") != "CC1AD845":
            raise fault(409, "cast_not_owned")
        app_session = active[0].get("sessionId")
        if (not isinstance(app_session, str) or not app_session
                or (previous.receiver_app_session and previous.receiver_app_session != app_session)):
            raise fault(409, "cast_not_owned")
        media = self.confirmed_response(cast.media_controller.update_status, "MEDIA_STATUS")
        rows = media.get("status")
        if not isinstance(rows, list):
            raise fault(409, "cast_not_owned")
        owned = False
        for row in rows:
            if not isinstance(row, dict):
                raise fault(409, "cast_not_owned")
            current = row.get("media", {})
            pending = row.get("extendedStatus", {})
            if not isinstance(current, dict) or not isinstance(pending, dict) or not isinstance(pending.get("media", {}), dict):
                raise fault(409, "cast_not_owned")
            for content in (current.get("contentId"), pending.get("media", {}).get("contentId")):
                if content:
                    if not self.owns_media(previous, content):
                        raise fault(409, "cast_not_owned")
                    owned = True
            if not current.get("contentId") and not pending.get("media", {}).get("contentId") and (
                    row.get("playerState") != "IDLE" or pending.get("playerState") not in (None, "IDLE")):
                raise fault(409, "cast_not_owned")
        if not owned and (not previous.loaded or previous.receiver_app_session != app_session):
            raise fault(409, "cast_not_owned")
        previous.receiver_app_session = app_session
        return app_session

    def start_replacement(self, session, position, autoplay):
        previous = self.replacement_previous(session)
        if not previous:
            self.release(session, stop_receiver=False)
            raise fault(410, "cast_ended")
        with previous.lock:
            try:
                if (previous.closed or previous.expired() or previous.replaced_by or previous.disconnect_pending or not previous.cast
                        or previous.owner != session.owner or previous.device != session.device):
                    raise fault(409, "cast_not_owned")
                if session.dlna and session.relay_movie:
                    session.dlna_movie_variant = movie_playlist(session.url)
                app_session = self.check_replacement_owner(previous)
                cast = previous.cast
                if session.dlna:
                    cast = cast.replacement()
                else:
                    self.devices.transfer(session.device, cast, previous.id, session.id)
            except Exception as error:
                self.release(session, stop_receiver=False)
                if isinstance(error, media.ServiceError) and error.code != "cast_stop_failed":
                    raise
                raise fault(503, "cast_receiver_unavailable") from None
            # Each source has a distinct capability URL. Keep the old grant
            # alive until the receiver reports the new URL, including when
            # the playback command's acknowledgement was lost.
            session.cast = cast
            session.receiver_app_session = app_session
            previous.replaced_by = session.id
            previous.touched = time.monotonic()
            session.started = True
            session.started_at = session.touched = time.monotonic()
            session.last_position = position
            try:
                self.load(session, position, autoplay)
                self.record(session, "replacement_started")
            except Exception:
                self.record(session, "replacement_load_uncertain")

    def resolve_replacement(self, session):
        """Return True after the new capability is observed on the receiver."""
        previous = self.replacement_previous(session)
        if previous is None:
            session.replaces_id = None
            return True
        with previous.lock:
            current = session.cast.media_controller.status
            if current and self.owns_media(session, current.content_id):
                if session.cast.status and session.cast.status.app_id == "CC1AD845":
                    observed = getattr(session.cast.status, "session_id", None)
                    if isinstance(observed, str) and observed:
                        session.receiver_app_session = observed
                session.replaces_id = None
                self.release(previous, stop_receiver=False)
                self.record(session, "replacement_confirmed")
                return True
            if time.monotonic() - session.started_at < max(NETWORK_STARTUP_SECONDS, session.startup_seconds):
                previous.touched = time.monotonic()
                return False
            # At the bounded deadline, only restore the old connection after
            # a fresh app/media ownership check. Late LOADs remain scoped to
            # their own now-revoked media capability.
            try:
                self.check_replacement_owner(previous)
                if not session.dlna:
                    self.devices.transfer(session.device, session.cast, session.id, previous.id)
                previous.replaced_by = None
                previous.touched = time.monotonic()
                self.record(session, "replacement_reverted")
            except Exception:
                self.release(previous, stop_receiver=False)
                self.record(session, "replacement_ended")
            session.replaces_id = None
            self.release(session, stop_receiver=False)
            raise fault(410, "cast_ended")

    @staticmethod
    def check_receiver_available(cast):
        if not cast.status or cast.status.app_id != "CC1AD845":
            raise fault(409, "cast_receiver_busy")
        # An open Default Media Receiver can return an empty MEDIA_STATUS.
        # PyChromecast leaves its cached player state unchanged in that case.
        completed = threading.Event()
        replies = []

        def reply(ok, response):
            replies.append(response if ok else None)
            completed.set()

        try:
            cast.media_controller.update_status(callback_function=reply)
        except Exception:
            raise fault(503, "cast_receiver_unavailable") from None
        if not completed.wait(5):
            raise fault(503, "cast_receiver_unavailable")
        response = replies[0]
        if not isinstance(response, dict) or response.get("type") != "MEDIA_STATUS" or not isinstance(response.get("status"), list):
            raise fault(503, "cast_receiver_unavailable")
        if not cast.status or cast.status.app_id != "CC1AD845":
            raise fault(409, "cast_receiver_busy")
        for row in response["status"]:
            if not isinstance(row, dict) or row.get("playerState") != "IDLE":
                raise fault(409, "cast_receiver_busy")
            extended = row.get("extendedStatus", {})
            if not isinstance(extended, dict) or extended.get("playerState") not in (None, "IDLE"):
                raise fault(409, "cast_receiver_busy")

    def take_over_receiver(self, cast):
        receiver = cast.socket_client.receiver_controller
        try:
            status = self.confirmed_response(receiver.update_status, "RECEIVER_STATUS")
            applications = status.get("status", {}).get("applications", [])
            if not isinstance(applications, list):
                raise ValueError("Invalid receiver applications")
            active = [app for app in applications if not app.get("isIdleScreen")]
            if not active:
                return
            if len(active) != 1 or not isinstance(active[0].get("sessionId"), str) or not active[0]["sessionId"]:
                raise ValueError("Unconfirmed receiver application")
            app_session = active[0]["sessionId"]
            try:
                stopped = self.confirmed_response(lambda **kwargs: receiver.send_message({"type": "STOP", "sessionId": app_session}, **kwargs), "RECEIVER_STATUS")
            except Exception:
                stopped = self.confirmed_response(receiver.update_status, "RECEIVER_STATUS")
            remaining = stopped.get("status", {}).get("applications", [])
            if not isinstance(remaining, list) or any(not app.get("isIdleScreen") or app.get("sessionId") == app_session for app in remaining):
                raise ValueError("Receiver remains occupied")
        except Exception:
            raise fault(503, "cast_takeover_failed") from None

    def load(self, session, position, autoplay):
        if session.source.native_items:
            if session.airplay_audio:
                entry, session.title, _, _ = session.source.native_items[session.queue_offset]
                session.url = self.base + session.prefix + entry
            else:
                try:
                    self.load_native_queue(session, position, autoplay)
                    return
                except media.ServiceError:
                    if not session.source.online_queue or session.queue_offset!=0:raise
                    self.sequential_music(session)
        if session.dlna and session.dlna_movie_variant:
            cast = session.cast
            # HA's idle feature mask may omit SEEK even on a capable device.
            # Only use a trimmed playlist once the playing receiver's native
            # seek has failed, and retain that mode for subsequent recovery.
            if position and (cast.timeline_offset is not None or cast.seek_error):
                session.url, cast.timeline_offset = shifted_movie_playlist(session.dlna_movie_variant, position)
                position = 0
            else:
                session.url = session.dlna_movie_variant
                cast.timeline_offset = None
            session.dlna_loaded_urls.add(session.url)
            if cast.renderer.kind == "airplay":
                prime_airplay_movie(session.url, position)
        session.started = True
        session.started_at = time.monotonic()
        session.cast.media_controller.play_media(session.url, session.source.mime, title=session.title,
            current_time=None if session.source.live else position, autoplay=autoplay,
            stream_type="LIVE" if session.source.live else "BUFFERED", media_info=session.source.info)
        session.started = True
        session.started_at = session.touched = time.monotonic()
        session.relay_last_motion = session.relay_sample_at = session.started_at
        session.wants_playback = autoplay

    def step_airplay_queue(self, session, offset):
        previous = (session.queue_offset, session.url, session.title, session.loaded,
                    session.last_position, session.last_duration)
        session.queue_offset = offset
        session.loaded = False
        session.last_position = session.last_duration = 0
        try:
            self.load(session, 0, session.wants_playback)
        except Exception:
            (session.queue_offset, session.url, session.title, session.loaded,
             session.last_position, session.last_duration) = previous
            raise
        if session.radio:
            session.radio.waiting_since = 0

    def sequential_music(self,session):
        queue=session.source.online_queue
        session.queue=[(item["video"],item["title"]) for item in queue.tracks[1:]]
        session.source=queue.sequential_fallback()
        session.url=self.base+session.prefix+session.source.entry
        self.record(session,"receiver_queue_fallback")

    def load_native_queue(self, session, position, autoplay):
        # Prepared audio is independently readable for every queue item, even
        # when the phone is suspended. Keep each Cast message below 64 KiB.
        session.native_window_start=session.queue_offset
        items=self.native_queue_items(session,session.native_window_start)
        controller = session.cast.media_controller
        session.url=items[0]["media"]["contentId"]

        session.started = True
        session.started_at = session.touched = time.monotonic()
        # Start the first page paused until all of the remaining pages have
        # been acknowledged. A partially loaded large playlist never starts.
        batches = [[]]
        size = 0
        for item in items:
            item_size = len(json.dumps(item).encode("utf-8")) + 2
            if size + item_size > 48 * 1024:
                batches.append([])
                size = 0
            batches[-1].append(item)
            size += item_size
        first = batches[0]
        first[0]["autoplay"] = autoplay and len(batches) == 1
        self.send_queue_message(session,{"type": "QUEUE_LOAD", "items": first, "startIndex": 0,
            "repeatMode": "REPEAT_OFF", "currentTime": position, "autoplay": first[0]["autoplay"]})
        if len(batches) > 1:
            media_session = controller.status.media_session_id
            if media_session is None:
                raise fault(503, "cast_load_failed")
            for batch in batches[1:]:
                self.send_queue_message(session,{"type": "QUEUE_INSERT", "mediaSessionId": media_session, "items": batch})
            if autoplay:
                controller.play()

    def native_queue_items(self,session,start):
        items=[]
        for entry,title,artist,duration in session.source.native_items[start:]:
            media_info={"contentId":self.base+session.prefix+entry,"contentType":session.source.mime,"streamType":"BUFFERED",
                        "metadata":{"metadataType":3,"title":title,"artist":artist},**session.source.info}
            if duration>0:media_info["duration"]=duration
            items.append({"media":media_info,"autoplay":True,"startTime":0,"preloadTime":30 if session.source.online_queue else 4})
        return items

    def send_queue_message(self,session,message):
        completed=threading.Event();accepted=[]
        def reply(ok,response):
            accepted.append((ok,response));completed.set()
        session.cast.media_controller.send_message(message,inc_session_id=True,callback_function=reply)
        if not completed.wait(8):raise fault(504,"cast_queue_ack_timeout")
        if not accepted[0][0]:raise fault(503,"cast_load_failed")
        return accepted[0][1]

    def append_music(self,session,data,station=False):
        tracks=music_queue_items(data.get("queue"),40)
        expected=data.get("expectedLength")
        if not tracks or type(expected) is not int:raise fault(400,"invalid_cast_queue")
        with session.lock:
            queue=session.source.online_queue
            if not queue or session.closed or session.replaced_by or not session.loaded or (session.radio and not station):
                raise fault(409,"cast_not_owned")
            count=len(queue.tracks)
            if 1<=expected<count and expected+len(tracks)==count and queue.tracks[expected:]==tracks:
                return {"queueLength":count}
            if expected!=count or count+len(tracks)>MAX_QUEUE+1:raise fault(409,"invalid_cast_queue")
            status=self.update_native_queue(session)
            if session.airplay_audio:
                if session.disconnect_pending or not status or status.content_id != session.url:
                    raise fault(409, "cast_not_owned")
                queue.append(tracks)
                session.source.native_items = queue.items()
                return {"queueLength": len(queue.tracks)}
            if (not status or status.content_id!=session.url or getattr(status,"media_session_id",None) is None
                    or (station and status.player_state not in ("PLAYING","PAUSED","BUFFERING"))):
                raise fault(409,"cast_not_owned")
            queue.append(tracks);session.source.native_items=queue.items()
            try:
                message={"type":"QUEUE_INSERT","mediaSessionId":status.media_session_id,"items":self.native_queue_items(session,count)}
                if len(json.dumps(message).encode())>48*1024:raise fault(400,"invalid_cast_queue")
                self.send_queue_message(session,message)
            except media.ServiceError as error:
                if error.code=="cast_queue_ack_timeout":
                    # An unacknowledged insert may already be on the receiver.
                    # Keep its URLs valid and do not send duplicate entries.
                    session.uncertain_queue_length=count
                    return {"queueLength":len(queue.tracks)}
                queue.truncate(count);session.source.native_items=queue.items();raise
            except Exception:
                queue.truncate(count);session.source.native_items=queue.items();raise
            return {"queueLength":len(queue.tracks)}

    def schedule_radio(self,session):
        station=session.radio
        if not station or not session.loaded or session.closed or session.replaced_by or session.disconnect_pending or station.pending:
            return
        if station.ready:
            if session.source.online_queue and station.append_failures<3 and time.monotonic()>=station.append_retry_at:
                station.pending=True
                def retry_append():
                    with session.lock:
                        station.pending=False
                        if not session.closed and not session.replaced_by and not session.disconnect_pending and station.ready:
                            self.publish_radio_tracks(session,station.ready)
                threading.Thread(target=retry_append,daemon=True).start()
            return
        if (len(station.tracks)-max(session.queue_offset,station.skipped_through)-1>RADIO_REFILL_AT
                or len(station.tracks)>=RADIO_TRACK_LIMIT or time.monotonic()<station.retry_at or station.consecutive_skips>=5):
            return
        station.pending=True
        history=[*station.recent,*(track["video"] for track in station.tracks)]
        # Recommendation pools can be finite. Keep the original station seeds,
        # then vary one seed and relax older repeats if a pool is exhausted.
        failures=station.failures
        seeds=station.seeds if failures<1 else list(dict.fromkeys([*station.seeds[:2],history[-1]]))
        exclude=list(dict.fromkeys(history[-(60 if failures<2 else 20):]))
        existing={*exclude,*(track["video"] for track in station.tracks[session.queue_offset:])}
        def generate():
            tracks=[]
            try:
                candidates=self.radio_tracks(seeds,exclude,**station.options)
                for track in music_queue_items(candidates,40):
                    if track["video"] not in existing:
                        existing.add(track["video"]);tracks.append(track)
            except Exception:
                pass
            with session.lock:
                station.pending=False
                if session.closed or session.replaced_by or session.disconnect_pending:
                    return
                if not tracks:
                    station.failures+=1
                    station.retry_at=time.monotonic()+min(30,2**min(station.failures,5))
                    self.record(session,"radio_refill_retry",attempt=station.failures)
                    return
                tracks=tracks[:RADIO_TRACK_LIMIT-len(station.tracks)]
                station.failures=0
                self.publish_radio_tracks(session,tracks)
        threading.Thread(target=generate,daemon=True).start()

    def publish_radio_tracks(self,session,tracks):
        station=session.radio
        if session.source.online_queue:
            try:
                self.append_music(session,{"queue":tracks,"expectedLength":len(session.source.online_queue.tracks)},station=True)
            except Exception:
                # A temporary receiver transition is retried. A receiver that
                # rejects repeated inserts retains a sequential continuation.
                station.ready=tracks
                station.append_failures+=1
                station.append_retry_at=time.monotonic()+3
                self.record(session,"radio_queue_append_deferred",tracks=len(tracks),attempt=station.append_failures)
                return
        else:
            session.queue.extend((track["video"],track["title"]) for track in tracks)
        station.tracks.extend(tracks)
        station.ready=[]
        station.append_failures=0
        self.record(session,"radio_refilled",tracks=len(tracks))

    def continue_radio(self,session,status):
        station=session.radio
        if not station or session.disconnect_pending or not session.wants_playback:
            return False
        # Natural queue exhaustion and media errors may be recovered only
        # while the same receiver application and media remain ours.
        if (not status or status.player_state!="IDLE" or status.idle_reason not in ("FINISHED","ERROR")
                or (status.content_id and not self.owns_media(session,status.content_id))
                or (not session.airplay_audio and (not session.receiver_app_session
                    or getattr(session.cast.status,"session_id",None)!=session.receiver_app_session))):
            return False
        if station.ready:
            station.tracks.extend(station.ready);station.ready=[]
        if session.advancing:
            return True
        now=time.monotonic()
        if not station.waiting_since:
            station.waiting_since=now
        if now-station.waiting_since>=RADIO_WAIT_SECONDS or station.consecutive_skips>=5:
            return False
        if now<station.advance_retry_at:
            return True
        start=max(session.queue_offset,station.skipped_through)+1
        if start<len(station.tracks):
            session.queue=[(track["video"],track["title"]) for track in station.tracks[start:]]
            return self.advance(session)
        if len(station.tracks)>=RADIO_TRACK_LIMIT:
            return False
        self.schedule_radio(session)
        return True

    def update_native_queue(self, session):
        status = session.cast.media_controller.status if session.cast else None
        prefix = self.base + session.prefix
        if status and isinstance(status.content_id, str) and status.content_id.startswith(prefix):
            entry = status.content_id.removeprefix(prefix)
            for index, item in enumerate(session.source.native_items):
                if item[0] != entry:
                    continue
                changed_track = session.queue_offset != index
                session.queue_offset = index
                if session.uncertain_queue_length is not None and index>=session.uncertain_queue_length:
                    session.uncertain_queue_length=None
                session.title = item[1]
                session.url = status.content_id
                duration = status.duration or item[3]
                position = status.adjusted_current_time or 0
                if type(duration) in (float, int) and math.isfinite(duration) and duration>0:
                    session.last_duration = duration
                # A receiver can reset its position to zero when a failed
                # request makes it idle. Keep the last observed playhead.
                if (changed_track or status.player_state != "IDLE") and type(position) in (float, int) and math.isfinite(position) and position>=0:
                    session.last_position = position
                if status.player_state in ("PLAYING", "PAUSED", "BUFFERING"):
                    session.loaded = session.loaded or status.player_state in ("PLAYING", "PAUSED")
                    session.native_last_active = session.touched = time.monotonic()
                    if session.source.online_queue and session.source.online_queue.activate(index,session.last_duration-session.last_position):
                        self.record(session,"music_queue_preload",nextOffset=index+1)
                break
        return status

    def retry_format(self, session, m):
        # A browser-compatible rendition may still fail on an older receiver.
        # Retry only the same authorized source, before playback was confirmed.
        fallback = session.source.fallback
        if (session.dlna or session.loaded or not fallback or not session.cast.status or session.cast.status.app_id != "CC1AD845"
                or (m and (m.content_id not in (None, "", session.url) or m.player_state in ("PLAYING", "PAUSED") or m.idle_reason not in (None, "ERROR")))):
            return False
        session.source.fallback = None
        try:
            source = fallback()
            prior, previous_url = session.source, session.url
            session.source = source
            session.url = self.base + (source.external or session.prefix + source.entry)
            try:
                self.load(session, session.last_position, True)
            except Exception:
                session.source, session.url = prior, previous_url
                raise
            self.record(session,"audio_format_fallback")
            return True
        except Exception:
            return False

    def retry_relay_movie(self, session, status):
        if (not session.relay_movie or not session.started or not session.wants_playback or not session.cast
                or (not session.dlna and (not session.cast.status or session.cast.status.app_id != "CC1AD845"))
                or (status and (status.content_id not in (None,"",session.url) or status.idle_reason in ("CANCELLED","INTERRUPTED","FINISHED")))):
            return False
        now = time.monotonic()
        if now < session.relay_retry_grace:
            return True
        if not session.relay_retry_at:
            if session.relay_retries >= 3:
                return False
            delay = (1,4,10)[session.relay_retries]
            session.relay_retries += 1
            session.relay_retry_at = now + delay
            self.record(session,"relay_retry_scheduled",attempt=session.relay_retries,delay=delay,position=round(session.last_position,1))
            return True
        if now < session.relay_retry_at:
            return True
        session.relay_retry_at = 0
        session.relay_progress = 0
        session.loaded = False
        try:
            self.load(session,session.last_position,True)
            session.relay_retry_grace = time.monotonic()+2
            self.record(session,"relay_retry_started",attempt=session.relay_retries)
            return True
        except Exception:
            return self.retry_relay_movie(session,status)

    def advance(self, session, manual=False, target=None):
        if session.replaced_by or session.advancing or not session.queue:
            return session.advancing
        video, title = session.queue.pop(0)
        next_offset=target if target is not None else max(session.queue_offset,session.radio.skipped_through if session.radio else -1)+1
        session.advancing = True

        def open_next():
            source = None
            prior = None
            try:
                source = session.next_music(video)
                with session.lock:
                    if session.closed or session.replaced_by:
                        return
                    m = session.cast.media_controller.status
                    if (m.content_id not in (None, "", session.url) or (not manual and m.player_state in ("PLAYING", "PAUSED"))
                            or (session.radio and (session.disconnect_pending or (not session.airplay_audio
                                and getattr(session.cast.status,"session_id",None)!=session.receiver_app_session)))):
                        session.queue.clear()
                        return
                    old = (session.source, session.receiver, session.url, session.title,
                           session.last_position, session.last_duration, session.loaded)
                    session.source = source
                    session.receiver = secrets.token_hex(32)
                    session.url = self.base + (source.external or session.prefix + source.entry)
                    session.title = title
                    session.last_position = session.last_duration = 0
                    session.loaded = False
                    try:
                        self.load(session, 0, True)
                    except Exception:
                        (session.source, session.receiver, session.url, session.title,
                         session.last_position, session.last_duration, session.loaded) = old
                        raise
                    prior, source = old[0], None
                    session.queue_offset=next_offset
                    session.music_video = video
                    if session.radio:
                        session.radio.waiting_since=0
                        session.radio.advance_failures=0
                        session.radio.advance_retry_at=0
                        session.radio.consecutive_skips=0
                        if manual:session.radio.skipped_through=-1
            except Exception as error:
                with session.lock:
                    if session.radio:
                        station=session.radio
                        station.advance_failures+=1
                        station.waiting_since=station.waiting_since or time.monotonic()
                        transient=not isinstance(error,media.ServiceError) or error.status in (429,503,504)
                        if transient and station.advance_failures<=3:
                            station.advance_retry_at=time.monotonic()+min(15,2**station.advance_failures)
                            self.record(session,"radio_source_retry",attempt=station.advance_failures)
                        else:
                            station.skipped_through=next_offset
                            station.advance_failures=0
                            station.consecutive_skips+=1
                            station.advance_retry_at=time.monotonic()+2
                            self.record(session,"radio_skipped_unavailable",skippedOffset=next_offset)
                    else:
                        session.queue.clear()
            finally:
                with session.lock:
                    session.advancing = False
                for abandoned in (source, prior):
                    if abandoned and abandoned.release:
                        try:
                            abandoned.release()
                        except Exception:
                            pass

        threading.Thread(target=open_next, daemon=True).start()
        return True

    def music_queue(self, session):
        with session.lock:
            if session.closed or session.replaced_by or not session.persistent_music:
                raise fault(410, "cast_ended")
            if session.source.native_items:
                self.update_native_queue(session)
            current = session.queue_offset
            offset = 0
            if session.radio:
                offset = max(0, current - 20)
                tracks = session.radio.tracks[offset:current + 61]
                length = len(session.radio.tracks)
            elif session.source.online_queue:
                tracks = session.source.online_queue.tracks[:]
                length = len(tracks)
            elif session.source.native_items:
                tracks = [{"title": title, "artist": artist, "duration": duration}
                          for _, title, artist, duration in session.source.native_items]
                length = len(tracks)
            else:
                offset = current
                tracks = [{"title": session.title, "video": session.music_video, "duration": session.last_duration},
                          *({"title": title, "video": video} for video, title in session.queue)]
                length = offset + len(tracks)
            return {"tracks": tracks, "offset": offset, "current": current, "length": length, "playlist": session.playlist}

    def snapshot(self, session, state, position):
        if session.persistent:
            if state == "finished":
                session.finished_since = session.finished_since or time.monotonic()
            elif state != "disconnected":
                session.finished_since = 0
        waiting=bool(session.file_waiting and session.source.file and state=="paused")
        current = (state, session.queue_offset, waiting)
        if session.last_logged_state != current:
            session.last_logged_state = current
            media_status = session.cast.media_controller.status if session.cast else None
            player_state = getattr(media_status, "player_state", None)
            idle_reason = getattr(media_status, "idle_reason", None)
            self.record(session, "receiver_state", state=state, position=round(position, 1), waitingForDevice=waiting,
                        receiverPlayerState=player_state if player_state in ("IDLE", "PLAYING", "PAUSED", "BUFFERING") else None,
                        idleReason=idle_reason if idle_reason in ("ERROR", "FINISHED", "CANCELLED", "INTERRUPTED") else None,
                        ownedMedia=bool(media_status and media_status.content_id == session.url),
                        startupElapsed=round(time.monotonic()-session.started_at, 1) if session.started and not session.loaded else None)
        result = {"state": state, "position": position, "duration": session.last_duration,
                  "queueOffset": session.queue_offset}
        if session.source.native_items:
            result["queueLength"] = len(session.source.native_items)
            if session.source.online_queue:
                upcoming=[index for index in session.preloaded_tracks if index>session.queue_offset]
                if upcoming:result["preloadedOffset"]=min(upcoming)
        if session.radio:
            station=session.radio
            offset=max(0,session.queue_offset-20)
            result["radioQueue"]={"title":station.title,"seedIds":station.seeds,"offset":offset,**station.options,
                                  "tracks":station.tracks[offset:session.queue_offset+41]}
            result["queueLength"]=len(station.tracks)
        if waiting:
            result["waitingForDevice"]=True
        if session.dlna and session.cast:
            result["seekable"] = session.cast.can_seek and not session.source.live
        volume = getattr(session.cast.status, "volume_level", None) if session.cast else None
        if type(volume) in (int, float) and math.isfinite(volume) and 0 <= volume <= 1:
            result["volume"] = volume
        muted = getattr(session.cast.status, "volume_muted", None) if session.cast else None
        if type(muted) is bool:
            result["muted"] = muted
        return result

    def status(self, session, touch=True):
        with session.lock:
            if session.closed or session.replaced_by:
                raise fault(410, "cast_ended")
            if touch:
                session.touched = time.monotonic()
            self.remember_receiver_app(session)
            if session.disconnect_pending:
                result = self.snapshot(session, "paused", session.last_position)
                result["disconnectPending"] = True
                return result
            if session.replaces_id and session.started and not self.resolve_replacement(session):
                return self.snapshot(session, "loading", session.last_position)
            if session.source.native_items:
                m = self.update_native_queue(session)
                if (session.airplay_audio and session.loaded and m and m.content_id == session.url
                        and m.player_state == "IDLE" and m.idle_reason == "FINISHED"):
                    if session.wants_playback and session.queue_offset + 1 < len(session.source.native_items):
                        self.step_airplay_queue(session, session.queue_offset + 1)
                        return self.snapshot(session, "loading", 0)
                    if session.wants_playback and session.radio and session.source.online_queue:
                        station = session.radio
                        station.waiting_since = station.waiting_since or time.monotonic()
                        if time.monotonic() - station.waiting_since < RADIO_WAIT_SECONDS and len(station.tracks) < RADIO_TRACK_LIMIT:
                            return self.snapshot(session, "loading", session.last_position)
                    return self.snapshot(session, "finished", session.last_duration)
                if m and m.content_id == session.url:
                    state = {"PLAYING": "playing", "PAUSED": "paused", "BUFFERING": "loading"}.get(m.player_state)
                    if state:
                        if state=="loading" and session.file_waiting:return self.snapshot(session,"paused",session.last_position)
                        return self.snapshot(session, state, session.last_position)
                if not session.airplay_audio and m and m.player_state == "IDLE" and m.idle_reason == "FINISHED" and session.queue_offset == len(session.source.native_items)-1:
                    if self.continue_radio(session,m):return self.snapshot(session,"loading",session.last_position)
                    return self.snapshot(session, "finished", session.last_duration)
                if (m and m.player_state=="IDLE" and m.idle_reason=="FINISHED" and session.uncertain_queue_length is not None
                        and session.queue_offset+1>=session.uncertain_queue_length and time.monotonic()-session.native_last_active>=8):
                    if self.continue_radio(session,m):return self.snapshot(session,"loading",session.last_position)
                    return self.snapshot(session,"finished",session.last_duration)
                if self.can_resume_file(session,m):
                    return self.snapshot(session,"paused",session.last_position)
                if (not session.airplay_audio and session.source.online_queue and session.queue_offset==0 and not session.loaded and m and m.idle_reason=="ERROR"
                        and self.owns_media(session,m.content_id)):
                    self.sequential_music(session);self.load(session,session.last_position,True)
                    return self.snapshot(session,"loading",session.last_position)
                if (not session.airplay_audio and session.source.online_queue and m and m.player_state=="IDLE" and m.idle_reason=="ERROR"
                        and m.content_id==session.url and session.queue_offset<len(session.source.native_items)-1
                        and session.failed_queue_offset!=session.queue_offset):
                    # A catalog entry can become unavailable even after its
                    # metadata was returned. Keep the station moving.
                    session.failed_queue_offset=session.queue_offset
                    session.native_last_active=time.monotonic()
                    session.cast.media_controller.queue_next()
                    self.record(session,"music_queue_skipped_unavailable")
                    return self.snapshot(session,"loading",session.last_position)
                if (session.radio and m and m.player_state=="IDLE" and m.idle_reason in ("ERROR","FINISHED")
                        and (session.queue_offset==len(session.source.native_items)-1 or time.monotonic()-session.native_last_active>=8)
                        and self.continue_radio(session,m)):
                    return self.snapshot(session,"loading",session.last_position)
                recent = time.monotonic() - max(session.native_last_active, session.started_at) < session.startup_seconds
                state = "loading" if recent and (not m or not m.content_id or m.content_id == session.url) else "disconnected"
                return self.snapshot(session, state, session.last_position)
            if session.advancing:
                return self.snapshot(session, "loading", session.last_position)
            startup_pending = not session.loaded and time.monotonic() - session.started_at < session.startup_seconds
            m = session.cast.media_controller.status if session.cast else None
            if session.dlna and session.cast and session.cast.seek_error:
                if session.dlna_movie_variant and session.cast.timeline_offset is None and m and m.content_id == session.url:
                    # A receiver can advertise SEEK before loading a format
                    # that cannot seek. Reopen at the relay offset in the
                    # same owned grant instead of terminating playback.
                    try:
                        self.load(session, session.last_position, session.wants_playback)
                        self.record(session, "dlna_resume_shifted", offset=session.cast.timeline_offset)
                        return self.snapshot(session, "loading", session.last_position)
                    except Exception:
                        pass
                result = self.snapshot(session, "disconnected", session.last_position)
                result["error"] = "cast_seek_unsupported"
                return result
            if not m or m.content_id != session.url:
                if self.can_resume_file(session,m):return self.snapshot(session,"paused",session.last_position)
                state = "loading" if not session.started or startup_pending else "disconnected"
                # HA can keep reporting the previous exact DLNA URL while a
                # same-grant resume LOAD settles. Allow its bounded startup
                # period without confirming or stopping that previous load.
                previous_dlna_load = bool(session.dlna and m and m.content_id in session.dlna_loaded_urls)
                if (session.relay_movie and session.started and m and m.content_id and m.player_state in ("PLAYING","PAUSED")
                        and time.monotonic()-session.started_at>=2 and not (startup_pending and previous_dlna_load)):
                    state="disconnected"
                if session.loaded and m and not m.content_id and m.player_state == "IDLE" and m.idle_reason == "FINISHED":
                    state = "finished"
                if state == "finished" and (self.continue_radio(session,m) if session.radio else self.advance(session)):
                    state = "loading"
                if state == "disconnected" and self.retry_format(session, m):
                    state = "loading"
                if (state == "disconnected" or session.relay_retry_at) and self.retry_relay_movie(session,m):
                    state = "loading"
                return self.snapshot(session, state, session.last_duration if state == "finished" else session.last_position)
            position = m.adjusted_current_time or 0
            duration = m.duration or 0
            state = {"PLAYING": "playing", "BUFFERING": "loading", "PAUSED": "paused", "IDLE": "finished" if m.idle_reason == "FINISHED" else "disconnected"}.get(m.player_state, "loading")
            # An assigned URL can stay IDLE without a reason while the receiver
            # waits for its first HTTP response and the relay prepares media.
            if m.player_state == "IDLE" and not m.idle_reason and startup_pending:
                state = "loading"
            if state == "loading" and not session.loaded and session.startup_seconds == NETWORK_STARTUP_SECONDS and not startup_pending:
                state = "disconnected"
            if session.relay_movie:
                now=time.monotonic()
                if state=="playing":
                    session.relay_retry_at=0
                    movement=position-session.last_position
                    if movement>0.05:
                        session.relay_last_motion=now
                        session.relay_progress+=min(movement,max(0,now-session.relay_sample_at))
                        if session.relay_progress>=10:session.relay_retries=0
                    session.relay_sample_at=now
                elif state=="paused":
                    session.relay_retry_at=0
                    session.relay_last_motion=now
                    session.relay_sample_at=now
                elif state=="disconnected" or session.relay_retry_at or (state=="loading" and session.loaded and now-session.relay_last_motion>=45):
                    if self.retry_relay_movie(session,m):
                        return self.snapshot(session,"loading",session.last_position)
            if state == "disconnected" and self.retry_format(session, m):
                return self.snapshot(session, "loading", session.last_position)
            if state in ("loading","disconnected") and self.can_resume_file(session,m):
                return self.snapshot(session,"paused",session.last_position)
            if state in ("playing", "paused"):
                session.loaded = True
            if math.isfinite(position) and (not session.relay_movie or state in ("playing","paused")):
                session.last_position = position
            if math.isfinite(duration) and duration > 0:
                session.last_duration = duration
            if session.radio and (state=="finished" or (state=="disconnected" and m.idle_reason=="ERROR")):
                if self.continue_radio(session,m):state="loading"
            elif state == "finished" and self.advance(session):
                state = "loading"
            return self.snapshot(session, state, session.last_duration if state == "finished" else session.last_position)

    def can_resume_file(self, session, status):
        if not session.source.file or not session.cast or not status:
            return False
        # An interrupted byte source can be retried only on the released or
        # still-owned receiver application. Never replace another user's app.
        if status.content_id not in (None,"",session.url):
            return False
        if status.idle_reason in ("CANCELLED","INTERRUPTED"):
            return False
        if not (session.dlna or session.cast.is_idle or getattr(session.cast.status,"app_id",None)=="CC1AD845"):
            return False
        # The receiver can abandon a range before the sender's HTTP timeout
        # runs, or report ERROR after a retry clears the failed-range flag.
        # Retain a recoverable device playlist when its own receiver fails.
        if (session.source.native_items and session.loaded and status.player_state == "IDLE"
                and (status.idle_reason == "ERROR" or (status.content_id == session.url
                     and not status.idle_reason and time.monotonic() - max(session.native_last_active, session.started_at) >= 25))):
            session.file_waiting = True
        return session.file_waiting

    def resume_file(self, session):
        with session.lock:
            if session.closed or not session.started:raise fault(409,"cast_not_owned")
            if session.source.native_items:
                status=self.update_native_queue(session)
            else:
                status=session.cast.media_controller.status if session.cast else None
            if not self.can_resume_file(session,status):raise fault(409,"cast_not_owned")
            if (session.source.native_items and status and status.player_state=="IDLE" and status.idle_reason=="FINISHED"
                    and session.queue_offset<len(session.source.native_items)-1):
                session.queue_offset+=1
                session.last_position=0
            try:
                self.load(session,session.last_position,True)
                session.file_waiting=False
                session.failed_file_bases.clear()
                self.record(session,"device_source_resumed")
            except Exception:
                raise fault(503,"cast_source_waiting") from None

    def command(self, session, action, value):
        with session.lock:
            if session.replaced_by:
                raise fault(410, "cast_ended")
            if session.disconnect_pending:
                raise fault(409, "cast_stop_failed")
            if session.source.native_items:
                self.update_native_queue(session)
            if (action == "play" and session.cast and session.cast.media_controller.status.player_state != "PLAYING"
                    and self.can_resume_file(session, session.cast.media_controller.status)):
                self.resume_file(session)
                return
            if not session.cast or session.closed or session.cast.media_controller.status.content_id != session.url:
                raise fault(409, "cast_not_owned")
            m = session.cast.media_controller
            if action == "play":
                session.wants_playback=True
                session.relay_last_motion=time.monotonic()
                m.play()
            elif action == "pause":
                session.wants_playback=False
                session.relay_retry_at=0
                m.pause()
            elif action == "seek" and not session.source.live and type(value) in (int, float) and math.isfinite(value) and 0 <= value <= 86400:
                if session.dlna and not session.cast.can_seek:
                    raise fault(409, "cast_action_unsupported")
                if session.relay_movie:
                    session.last_position=value
                    session.relay_last_motion=session.relay_sample_at=time.monotonic()
                    session.relay_progress=0
                m.seek(value)
            elif action in ("next", "previous") and session.airplay_audio and session.source.native_items:
                target = session.queue_offset + (1 if action == "next" else -1)
                if not 0 <= target < len(session.source.native_items):
                    raise fault(409, "cast_action_unsupported")
                self.step_airplay_queue(session, target)
            elif action == "next" and session.source.native_items and session.queue_offset < len(session.source.native_items)-1: m.queue_next()
            elif action == "previous" and session.source.native_items and session.queue_offset > 0:
                if session.queue_offset==session.native_window_start:
                    session.queue_offset-=1
                    self.load_native_queue(session,0,m.status.player_state=="PLAYING")
                else:m.queue_prev()
            elif action in ("next","previous") and session.radio:
                station=session.radio
                target=session.queue_offset+(-1 if action=="previous" else 1)
                if action=="next" and target>=len(station.tracks) and station.ready:
                    station.tracks.extend(station.ready);station.ready=[]
                if not 0<=target<len(station.tracks):
                    self.schedule_radio(session)
                    raise fault(409,"radio_waiting")
                session.queue=[(track["video"],track["title"]) for track in station.tracks[target:]]
                self.advance(session,manual=True,target=target)
            elif action == "volume" and type(value) in (int, float) and math.isfinite(value) and 0 <= value <= 1:
                session.cast.set_volume(value)
                if value > 0 and getattr(session.cast.status, "volume_muted", False) is True:
                    session.cast.set_volume_muted(False)
            elif action == "mute" and type(value) is bool:
                session.cast.set_volume_muted(value)
            else: raise fault(400, "invalid_cast_action")
            session.touched = time.monotonic()
            self.record(session, "receiver_command", action=action)

    @staticmethod
    def owns_media(session, content_id):
        if not isinstance(content_id, str) or not content_id:
            return False
        if content_id==session.url:return True
        if not session.source.native_items:return False
        base,sep,_=session.url.partition(session.prefix)
        return bool(sep) and any(content_id==base+session.prefix+item[0] for item in session.source.native_items)

    def remember_receiver_app(self, session):
        cast = session.cast
        if not cast or not cast.status or cast.status.app_id != "CC1AD845":
            return
        app_session = getattr(cast.status, "session_id", None)
        current = cast.media_controller.status
        if not session.receiver_app_session and isinstance(app_session, str) and app_session and current and self.owns_media(session, current.content_id):
            session.receiver_app_session = app_session

    @staticmethod
    def confirmed_response(send, response_type, timeout=5):
        done = threading.Event()
        responses = []
        def reply(ok, response):
            responses.append(response if ok else None)
            done.set()
        send(callback_function=reply)
        if not done.wait(timeout) or not isinstance(responses[0], dict) or responses[0].get("type") != response_type:
            raise fault(503, "cast_stop_failed")
        return responses[0]

    def disconnect_receiver(self, session, alternate=None):
        cast = session.cast
        if not cast or not session.started:
            return
        if session.dlna:
            urls = {session.url, *session.dlna_loaded_urls}
            if alternate is not None:
                urls.update({alternate.url, *alternate.dlna_loaded_urls})
            cast.stop_owned(*urls)
            return
        def owns(content):
            return self.owns_media(session, content) or (alternate is not None and self.owns_media(alternate, content))
        app_sessions = {session.receiver_app_session}
        if alternate is not None:
            app_sessions.add(alternate.receiver_app_session)
        receiver = cast.socket_client.receiver_controller
        try:
            response = self.confirmed_response(receiver.update_status, "RECEIVER_STATUS")
        except Exception:
            self.record(session, "disconnect_status_failed", channel="receiver")
            raise
        applications = response.get("status", {}).get("applications", [])
        if not isinstance(applications, list):
            raise fault(503, "cast_stop_failed")
        app = next((item for item in applications if item.get("appId") == "CC1AD845"), None)
        if not app:
            return
        app_session = app.get("sessionId")
        if not isinstance(app_session, str) or not app_session:
            raise fault(503, "cast_stop_failed")
        try:
            media_response = self.confirmed_response(cast.media_controller.update_status, "MEDIA_STATUS", timeout=3)
            rows = media_response.get("status")
        except Exception:
            # A wedged Default Media Receiver can keep answering platform
            # status while ignoring all media-channel requests. If the exact
            # application session is still ours and the last media observation
            # identifies our content, stopping that app is still possible.
            cached = cast.media_controller.status
            cached_content = getattr(cached, "content_id", None)
            if app_session not in app_sessions or not owns(cached_content):
                self.record(session, "disconnect_status_failed", channel="media")
                raise
            rows = [{"media":{"contentId":cached_content}, "playerState":getattr(cached,"player_state",None)}]
            self.record(session, "disconnect_media_channel_fallback")
        if not isinstance(rows, list):
            raise fault(503, "cast_stop_failed")
        owned = False
        for row in rows:
            content = (row.get("media") or {}).get("contentId")
            extended = row.get("extendedStatus") or {}
            pending_content = (extended.get("media") or {}).get("contentId")
            if pending_content:
                if not owns(pending_content):
                    return
                owned = True
            if owns(content):
                owned = True
            elif content or (row.get("playerState") != "IDLE" and not pending_content):
                # The app may have been reused by a different sender. Never
                # terminate that sender's media, even on the same receiver.
                return
        if not owned and app_session not in app_sessions:
            return
        session.receiver_app_session = app_session
        # Address the exact observed app session; using quit_app() alone
        # could target a newly launched app if the receiver changes meanwhile.
        try:
            stopped = self.confirmed_response(lambda **kwargs: receiver.send_message({"type": "STOP", "sessionId": app_session}, **kwargs), "RECEIVER_STATUS")
        except Exception:
            self.record(session, "disconnect_status_failed", channel="app_stop")
            # The command may have succeeded despite a lost acknowledgement.
            stopped = self.confirmed_response(receiver.update_status, "RECEIVER_STATUS")
        remaining = stopped.get("status", {}).get("applications", [])
        deadline = time.monotonic() + 4
        while isinstance(remaining, list) and any(item.get("sessionId") == app_session for item in remaining) and time.monotonic()<deadline:
            # STOP acknowledgement can precede the receiver's actual app
            # teardown. Wait for a fresh status before declaring failure.
            time.sleep(.25)
            stopped=self.confirmed_response(receiver.update_status,"RECEIVER_STATUS",timeout=2)
            remaining=stopped.get("status",{}).get("applications",[])
        if not isinstance(remaining,list) or any(item.get("sessionId")==app_session for item in remaining):
            raise fault(503,"cast_stop_failed")

    def stop(self, session):
        with session.lock:
            if session.closed or session.replaced_by:
                raise fault(410, "cast_ended")
            if session.source.native_items:
                self.update_native_queue(session)
            try:
                # If replacement LOAD was uncertain, stop either exact
                # capability on the shared receiver, preserving foreign apps.
                previous = self.replacement_previous(session) if session.started and session.replaces_id else None
                if session.disconnect_pending and session.cast and not session.dlna:
                    session.cast=self.devices.recover_stop(session.device,session.id)
                if previous:
                    with previous.lock:
                        if not session.dlna:
                            previous.cast=session.cast
                        self.disconnect_receiver(session, previous)
                else:
                    self.disconnect_receiver(session)
            except Exception:
                session.disconnect_pending = True
                session.disconnect_retry_at = time.monotonic() + 15
                session.touched = time.monotonic()
                self.record(session, "stop_failed")
                raise fault(503, "cast_stop_failed") from None
            self.record(session, "stop_confirmed")
            self.release(session, stop_receiver=False)

    def disconnect_device(self, owner, device):
        """End this profile's current playback on one physical receiver.

        A sender may still display the old media ID during a queue replacement.
        Cancel its pending preparation and stop the current owned lease under
        one receiver fence, without stopping another profile or foreign app.
        """
        if not isinstance(device, str) or not UUID.fullmatch(device):
            raise fault(400, "invalid_cast_request")
        physical = self.physical_id(device)
        with self.lock:
            if not (any(item.owner==owner and self.physical_id(item.device)==physical for item in self.sessions.values())
                    or any(reserved_owner==owner and self.physical_id(reserved)==physical for reserved,reserved_owner in self.reservation_owners.items())):
                return
            lock = self.disconnect_locks.setdefault(physical, threading.Lock())
        with lock:
            with self.lock:
                self.disconnecting.add(physical)
                for reserved, reserved_owner in self.reservation_owners.items():
                    if reserved_owner == owner and self.physical_id(reserved) == physical:
                        self.cancelled_reservations.add(reserved)
                sessions = [item for item in self.sessions.values()
                            if item.owner == owner and self.physical_id(item.device) == physical]
            try:
                # A provisional replacement owns the socket and can stop both
                # its new source and its preceding source. If not yet started,
                # cancel that preparation first and then stop the preceding one.
                for session in sorted(sessions, key=lambda item: not bool(item.replaces_id)):
                    try:
                        self.stop(session)
                    except media.ServiceError as error:
                        if error.code != "cast_ended":
                            raise
                with self.lock:
                    remaining = [item for item in self.sessions.values()
                                 if item.owner == owner and not item.closed and self.physical_id(item.device) == physical]
                if remaining:
                    raise fault(503, "cast_stop_failed")
            finally:
                with self.lock:
                    self.disconnecting.discard(physical)

    def release(self, session, stop_receiver=True):
        with session.lock:
            if session.closed:
                return
            if session.source.native_items:
                self.update_native_queue(session)
            session.closed = True
            self.record(session, "released")
            if session.source.file:
                session.source.file.close()
            previous = self.replacement_previous(session) if session.started and session.replaces_id else None
            if previous:
                with previous.lock:
                    if stop_receiver:
                        try:
                            self.disconnect_receiver(session, previous)
                        except Exception:
                            self.record(session, "disconnect_cleanup_failed")
                    self.release(previous, stop_receiver=False)
            elif stop_receiver and session.cast and not session.replaced_by:
                try:
                    self.disconnect_receiver(session)
                except Exception:
                    # Bounded expiry and service shutdown still release local
                    # resources. Explicit Stop retains ownership for retries.
                    self.record(session, "disconnect_cleanup_failed")
            if not session.dlna:
                self.devices.release(session.device, session.cast, session.id)
            if session.source.release:
                try:session.source.release()
                except Exception:pass
        with self.lock:
            self.sessions.pop(session.id, None)

    def authorize_external(self, path):
        # This is called only from the LAN media listener's internal forward-auth.
        # It cannot grant arbitrary upstream paths, even to a Home user.
        if not isinstance(path, str) or len(path) > 300 or not re.fullmatch(r"/[a-zA-Z0-9/._-]+", path) or any(part in ("", ".", "..") for part in path[1:].split("/")):
            raise fault(403, "cast_access_denied")
        with self.lock:
            for session in self.sessions.values():
                if not session.expired() and session.source.external and path.startswith(session.source.external.rsplit("/", 1)[0] + "/"):
                    session.touched = time.monotonic()
                    resource = "manifest" if path == session.source.external else "playlist" if path.endswith(".m3u8") else "media"
                    if resource not in session.external_requests:
                        session.external_requests.add(resource)
                        self.record(session, "external_grant_authorized", resource=resource)
                    return
        raise fault(403, "cast_access_denied")


class Handler(media.Handler):
    def local_control(self):
        # The trusted LAN path is enforced at ingress before IPVS SNAT.
        # Public and media listeners never route control requests to this handler.
        if not self.server.ingress_key or not secrets.compare_digest(self.headers.get("X-Nuvio-Cast-LAN", ""), self.server.ingress_key):
            raise fault(403, "cast_lan_required")

    def post(self):
        self.local_control()
        controller = self.server.service
        if self.path.startswith(VOICE_PREFIX):
            voice = self.server.voice
            if not voice or self.path != START_PATH:
                raise fault(404, "not_found")
            if self.headers.get("Sec-Fetch-Site") == "cross-site":
                raise fault(403, "cross_site_request")
            authorizations = self.headers.get_all("Authorization", [])
            result = voice.submit(authorizations[0] if len(authorizations) == 1 else None, self.json_body(512))
            self.reply_json(202, result)
            return
        if self.path.startswith(CONTROL + "/chunk/"):
            match = SENDER_PATH.fullmatch(self.path)
            if not match or not match.group(3):
                raise fault(404, "not_found")
            session = controller.source_session(match.group(2), self.headers.get("X-Nuvio-Cast-Sender"))
            lengths = self.headers.get_all("Content-Length", [])
            if len(lengths) != 1 or not re.fullmatch(r"\d{1,7}", lengths[0]) or not 1 <= int(lengths[0]) <= CHUNK or self.headers.get("Transfer-Encoding") or self.headers.get_content_type() != "application/octet-stream":
                raise fault(400, "invalid_cast_chunk")
            data = self.rfile.read(int(lengths[0]))
            session.source.file.submit(match.group(3), data)
            self.reply_json(200, {"ok": True})
            return
        if self.headers.get("Sec-Fetch-Site") == "cross-site":
            raise fault(403, "cross_site_request")
        action = self.path.removeprefix(CONTROL + "/")
        # Loaded Music catalogs and likes can contain up to 500 items. The
        # complete validated metadata queue is sent before playback begins.
        data = self.json_body(MAX_PREPARE_BODY if action in ("prepare","append") else 4096)
        profile = data.get("profile")
        if type(profile) is not int or not 1 <= profile <= 6:
            raise fault(403, "profile_unverified")
        owner = controller.verify(self.headers.get("Authorization"), self.headers.get("apikey"), profile, media.canonical_uuid(data.get("profileUuid")))
        if action == "devices":
            self.reply_json(200, {"devices": controller.device_list()})
            return
        if action == "active":
            self.reply_json(200, {"sessions":controller.active(owner)})
            return
        if action == "prepare":
            self.reply_json(200, controller.prepare(owner, data, self.headers))
            return
        if action == "disconnect":
            controller.disconnect_device(owner, data.get("device"))
            self.reply_json(200, {"ok": True})
            return
        session = controller.owned(data.get("id"), owner)
        if action=="append":self.reply_json(200,controller.append_music(session,data));return
        if action == "queue":
            self.reply_json(200, controller.music_queue(session))
            return
        if action == "reconnect":
            self.reply_json(200,controller.reconnect_sender(session));return
        if action == "start": controller.start(session, data.get("position", 0), data.get("autoplay", True))
        elif action == "stop": controller.stop(session)
        elif action == "status":
            self.reply_json(200, controller.status(session));return
        elif action == "event": controller.client_event(session, data.get("event"))
        elif action in ("play", "pause", "seek", "volume", "mute", "next", "previous"): controller.command(session, action, data.get("value"))
        else: raise fault(404, "not_found")
        self.reply_json(200, {"ok": True})

    def cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Range, Content-Type")
        self.send_header("Access-Control-Expose-Headers", "Content-Range, Accept-Ranges, Content-Length")
        self.send_header("Access-Control-Allow-Methods", "GET, HEAD, OPTIONS")
        self.send_header("Cache-Control", "private, no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")

    def do_HEAD(self):
        self.dispatch(self.get_media)

    def do_OPTIONS(self):
        self.dispatch(self.get_media)

    def get_media(self):
        controller = self.server.service
        if self.path.startswith(VOICE_PREFIX):
            match = JOB_PATH.fullmatch(self.path)
            if not self.server.voice or (not match and self.path!=ALIASES_PATH) or self.command != "GET":
                raise fault(404, "not_found")
            self.local_control()
            authorizations = self.headers.get_all("Authorization", [])
            authorization=authorizations[0] if len(authorizations)==1 else None
            if self.path==ALIASES_PATH:
                self.reply_json(200,self.server.voice.aliases(authorization))
            else:
                self.reply_json(200,self.server.voice.status(authorization,match.group(1)))
            return
        if self.path.startswith(CONTROL + "/next/"):
            self.local_control()
            match = SENDER_PATH.fullmatch(self.path)
            if not match or match.group(3): raise fault(404, "not_found")
            session = controller.source_session(match.group(2), self.headers.get("X-Nuvio-Cast-Sender"))
            self.reply_json(200, {"request": session.source.file.next()})
            return
        if self.path == "/cast/internal/authorize":
            controller.authorize_external(self.headers.get("X-Forwarded-Uri", ""))
            if self.command == "OPTIONS":
                self.send_response(204)
                self.send_header("Content-Length", "0")
                self.end_headers()
            else:
                self.reply_json(200, {"ok": True})
            return
        match = MEDIA_PATH.fullmatch(self.path)
        if not match: raise fault(404, "not_found")
        session = controller.receiver_session(match.group(1), match.group(2))
        if self.command == "OPTIONS":
            self.send_response(204);self.cors();self.send_header("Content-Length", "0");self.end_headers();return
        source = session.source
        session.touched = time.monotonic()
        if source.file:
            if source.file_entries:
                location=source.file_entries.get(match.group(3))
                if location is None:raise fault(404,"not_found")
                self.local_file(session,*location)
            else:
                if match.group(3) != "file": raise fault(404, "not_found")
                self.local_file(session)
        elif source.prepared_items:
            prepared = source.prepared_items.get(match.group(3))
            if prepared is None: raise fault(404, "not_found")
            self.prepared_file(session, prepared)
        elif source.prepared:
            if match.group(3) != "file": raise fault(404, "not_found")
            self.prepared_file(session)
        else:
            response = source.read(match.group(3), self.headers.get("Range"), session.prefix)
            if source.online_queue and response.status in (200,206) and not match.group(3).endswith(".m3u8"):
                track=re.match(r"track(\d{4})/",match.group(3))
                if track:
                    index=int(track.group(1))
                    with session.lock:
                        if index>session.queue_offset and index not in session.preloaded_tracks:
                            session.preloaded_tracks.add(index)
                            controller.record(session,"music_receiver_preloaded",nextOffset=index)
            self.send_response(response.status);self.cors();self.send_header("Content-Type", response.content_type)
            self.send_header("Content-Length", str(len(response.body)))
            if response.content_range:
                self.send_header("Content-Range", response.content_range)
            self.end_headers()
            if self.command != "HEAD": self.wfile.write(response.body)

    def prepared_file(self, session, prepared=None):
        reader = prepared or session.source.prepared
        job, file, start, end, partial, done = reader(self.headers.get("Range"))
        try:
            size = end - start + 1
            self.send_response(206 if partial else 200);self.cors();self.send_header("Content-Type", session.source.mime)
            self.send_header("Accept-Ranges", "bytes");self.send_header("Content-Length", str(size))
            if partial:self.send_header("Content-Range", f"bytes {start}-{end}/{job.bytes}")
            self.end_headers()
            if self.command == "HEAD":return
            while size and not session.closed and not job.cancelled.is_set():
                chunk = file.read(min(size, 65536))
                if not chunk:break
                self.wfile.write(chunk);size -= len(chunk);session.touched = time.monotonic()
        except OSError:
            self.close_connection = True
        finally:
            file.close();done(job)

    def local_file(self, session, base=0, size=None):
        source = session.source.file
        size=source.size if size is None else size
        try: start, end, partial = byte_range(self.headers.get("Range"), size)
        except media.ServiceError:
            self.send_response(416);self.cors();self.send_header("Content-Range", f"bytes */{size}");self.send_header("Content-Length", "0");self.end_headers();return
        # Request the first chunk before committing response headers, so that a
        # sleeping sender yields a retryable failure instead of invalid bytes.
        cursor = start
        try:
            first = None if self.command == "HEAD" else source.read(base+cursor, min(end-cursor+1, CHUNK-(base+cursor)%CHUNK))
            if first is not None:
                session.failed_file_bases.discard(base)
                session.file_waiting=bool(session.failed_file_bases)
        except media.ServiceError as error:
            if error.code in ("cast_source_waiting","cast_source_busy"):
                if base not in session.failed_file_bases:
                    self.server.service.record(session, "device_range_wait", reason=error.code)
                session.failed_file_bases.add(base)
                session.file_waiting=True
            raise
        self.send_response(206 if partial else 200);self.cors();self.send_header("Content-Type", session.source.mime);self.send_header("Accept-Ranges", "bytes");self.send_header("Content-Length", str(end-start+1))
        if partial: self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        if self.command == "HEAD":return
        try:
            while cursor <= end and not session.closed:
                value = first if first is not None else source.read(base+cursor, min(end-cursor+1, CHUNK-(base+cursor)%CHUNK))
                first = None
                self.wfile.write(value);cursor += len(value);session.touched = time.monotonic()
                source.prefetch(base+cursor)
        except media.ServiceError as error:
            if error.code in ("cast_source_waiting","cast_source_busy"):
                if base not in session.failed_file_bases:
                    self.server.service.record(session, "device_range_wait", reason=error.code)
                session.failed_file_bases.add(base)
                session.file_waiting=True
            self.close_connection = True
        except OSError:
            # The response has already started. Close instead of appending an
            # error JSON body to the file; the receiver can retry its range.
            self.close_connection = True


def serve(controller, bind, port, ingress_key, voice=None):
    server = media.BoundedServer((bind, port), controller)
    server.RequestHandlerClass = Handler
    server.ingress_key = ingress_key
    server.voice = voice
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def configured(owner_verifier, source_for, radio_tracks=None, playlist_tracks=None):
    base = os.environ.get("MUSIC_CAST_LAN_BASE", "")
    hosts = [host.strip() for host in os.environ.get("MUSIC_CAST_HOSTS", "").split(",") if host.strip()]
    secret_file = os.environ.get("MUSIC_CAST_INGRESS_KEY_FILE", "")
    allowed = {value.strip() for value in os.environ.get("MUSIC_CAST_DEVICES", "").split(",") if value.strip()}
    accounts = {value.strip() for value in os.environ.get("MUSIC_CAST_ACCOUNTS", "").split(",") if value.strip()}
    if not base and not hosts and not secret_file and not allowed and not accounts:
        return None
    ingress_key = Path(secret_file).read_text(encoding="ascii").strip() if secret_file else ""
    if (not base or not hosts or len(hosts) > 64 or any(not private_host(host) for host in hosts)
            or not SECRET.fullmatch(ingress_key) or not accounts or not allowed or len(allowed) > 64):
        raise ValueError("Incomplete LAN Cast configuration")
    if any(media.canonical_uuid(value) != value for value in accounts | allowed):
        raise ValueError("Invalid Cast account or device configuration")

    def verify(*args):
        owner = owner_verifier(*args)
        if owner[0] not in accounts:
            raise fault(403, "cast_account_denied")
        return owner

    dlna = None
    try:
        dlna = HomeAssistant.configured(os.environ)
    except (KeyError, OSError, ValueError):
        print("HA DLNA initialization failed", flush=True)
    controller = Controller(base, Devices(hosts, allowed), verify, source_for, radio_tracks, dlna=dlna, playlist_tracks=playlist_tracks)
    voice = None
    if os.environ.get("MUSIC_VOICE_ENABLED") == "1":
        try:
            key_file = os.environ["MUSIC_VOICE_API_KEY_FILE"]
            authority = Authority(Path(key_file).read_text(encoding="ascii").strip())
            voice = Voice(controller, authority, accounts, source_for)
        except (KeyError, OSError, ValueError):
            print("LAN voice initialization failed", flush=True)
    return serve(controller, os.environ.get("MUSIC_BIND", "127.0.0.1"), int(os.environ.get("MUSIC_CAST_PORT", "8103")), ingress_key, voice)
