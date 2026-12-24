"""HA DLNA transport for explicitly admitted LAN media renderers.

Nuvio retains media and session ownership. HA receives only the existing
owner-scoped LAN media URL and commands for the two configured entities.
"""
from dataclasses import dataclass
from datetime import datetime
import ipaddress
import json
import math
import plistlib
import re
import threading
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit, urljoin

import requests
import media_service as media


ENTITY = re.compile(r"media_player\.[a-z0-9_]+")
AVAILABLE = frozenset(("idle", "off", "on", "playing", "paused", "buffering", "standby"))
ACTIVE = frozenset(("playing", "paused", "buffering"))
PAUSE, SEEK, VOLUME, MUTE, STOP, PLAY = 1, 2, 4, 8, 4096, 16384


def fault(code, status=503):
    return media.ServiceError(status, code)


def number(value, fallback=0):
    return value if type(value) in (int, float) and math.isfinite(value) and value >= 0 else fallback


def timestamp(value):
    try:
        return datetime.fromisoformat(value).timestamp()
    except (TypeError, ValueError, OverflowError):
        return 0


def select_movie_playlist(master_url, manifest):
    lines = [line.strip() for line in manifest.splitlines() if line.strip()]
    if not lines or lines[0] != "#EXTM3U":
        raise fault("cast_source_unavailable")
    variants = [lines[index+1] for index,line in enumerate(lines[:-1]) if line.startswith("#EXT-X-STREAM-INF:")]
    if not variants and any(line.startswith("#EXTINF:") for line in lines):
        return master_url
    if len(variants) != 1:
        raise fault("cast_source_unavailable")
    candidate = urljoin(master_url, variants[0])
    base, selected = urlsplit(master_url), urlsplit(candidate)
    prefix = base.path.rsplit("/",1)[0]+"/"
    if (selected.scheme != base.scheme or selected.netloc != base.netloc or selected.query or selected.fragment
            or not selected.path.startswith(prefix)
            or not re.fullmatch(r"a\d{1,2}-v\d{3,4}\.m3u8",selected.path.removeprefix(prefix))):
        raise fault("cast_source_unavailable")
    return candidate


def movie_playlist(master_url):
    # The Cast relay advertises one muxed rendition. Send its media playlist
    # directly for DLNA renderers that reject an HLS master at transport load.
    try:
        with requests.Session() as client:
            client.trust_env = False
            with client.get(master_url, timeout=(3, 8), allow_redirects=False, stream=True) as response:
                if response.status_code != 200:
                    raise fault("cast_source_unavailable")
                body = response.raw.read(65537)
                if len(body) > 65536:
                    raise fault("cast_source_unavailable")
        return select_movie_playlist(master_url,body.decode("utf-8"))
    except (requests.RequestException, UnicodeError, OSError):
        raise fault("cast_source_unavailable") from None


def shifted_movie_playlist(variant_url, position):
    # Relay movie segments start on two-second boundaries. Load a playlist
    # whose first segment covers the desired position, so a DLNA renderer
    # with no native seek capability can still resume the movie.
    if type(position) not in (int, float) or not math.isfinite(position) or not 0 <= position <= 86400:
        raise fault("cast_source_unavailable")
    offset = int(position // 2) * 2
    if not offset:
        return variant_url, 0
    path = urlsplit(variant_url)
    match = re.fullmatch(r"(a\d{1,2}-v\d{3,4})\.m3u8", path.path.rsplit("/", 1)[-1])
    if not match or not path.path.startswith("/iptv/cast/access/") or path.query or path.fragment:
        raise fault("cast_source_unavailable")
    rendition = match.group(1)
    url = variant_url.removesuffix(".m3u8") + f"-start{offset}.m3u8"
    # Fail before issuing LOAD if the relay does not support this resource or
    # the requested position exceeds the movie. The playlist can be large,
    # but only its header and first segment are needed for this validation.
    try:
        with requests.Session() as client:
            client.trust_env = False
            with client.get(url, timeout=(3, 8), allow_redirects=False, stream=True) as response:
                if response.status_code != 200:
                    raise fault("cast_source_unavailable")
                lines = response.raw.read(1024).decode("utf-8").splitlines()
        media_lines = [line for line in lines if line and not line.startswith("#")]
        if not lines or lines[0] != "#EXTM3U" or not media_lines or media_lines[0] != f"{rendition}-{offset}.ts":
            raise fault("cast_source_unavailable")
    except (requests.RequestException, UnicodeError, OSError):
        raise fault("cast_source_unavailable") from None
    return url, offset


def prime_airplay_movie(variant_url, position):
    """Fill the initial relay window before pyatv's short startup poll."""
    path = urlsplit(variant_url)
    match = re.fullmatch(r"(a\d{1,2}-v\d{3,4})(?:-start(\d{1,5}))?\.m3u8", path.path.rsplit("/", 1)[-1])
    if not match or not path.path.startswith("/iptv/cast/access/") or path.query or path.fragment:
        raise fault("cast_source_unavailable")
    rendition, shifted = match.groups()
    start = int(shifted or 0)
    target = int(position // 2) * 2 if not shifted else start
    deadline = time.monotonic() + 50
    try:
        with requests.Session() as client:
            client.trust_env = False
            for second in dict.fromkeys((start, target)):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise fault("cast_source_unavailable")
                segment = urljoin(variant_url, f"{rendition}-{second}.ts")
                with client.get(segment, timeout=(3, remaining), allow_redirects=False, stream=True) as response:
                    if response.status_code != 200 or not response.raw.read(1):
                        raise fault("cast_source_unavailable")
    except (requests.RequestException, ValueError, OSError):
        raise fault("cast_source_unavailable") from None


@dataclass(frozen=True)
class Renderer:
    id: str
    entity: str
    name: str
    cast_id: str
    peer: str
    kind: str = "dlna"
    address: str | None = None
    other_peer: str | None = None
    audio: bool = False


@dataclass(frozen=True)
class State:
    state: str
    url: str
    position: float
    duration: float
    position_updated: float
    features: int
    volume: float | None
    muted: bool | None

    @classmethod
    def read(cls, value):
        attrs = value.get("attributes", {})
        if not isinstance(attrs, dict):
            attrs = {}
        return cls(
            value.get("state", "unavailable"),
            attrs.get("media_content_id") if isinstance(attrs.get("media_content_id"), str) else "",
            number(attrs.get("media_position")),
            number(attrs.get("media_duration")),
            timestamp(attrs.get("media_position_updated_at")),
            int(number(attrs.get("supported_features"))),
            number(attrs.get("volume_level"), None),
            attrs.get("is_volume_muted") if type(attrs.get("is_volume_muted")) is bool else None,
        )


class HomeAssistant:
    def __init__(self, base, token, config):
        parsed = urlsplit(base)
        try:
            address = ipaddress.IPv4Address(parsed.hostname or "")
        except ValueError:
            raise ValueError("HA media control requires a fixed private address") from None
        if parsed.scheme not in ("http", "https") or not address.is_private or not parsed.port or parsed.path or parsed.query or parsed.fragment or parsed.username or not token:
            raise ValueError("Incomplete HA media control configuration")
        if not isinstance(config, list) or not 1 <= len(config) <= 12:
            raise ValueError("Invalid HA DLNA allowlist")
        self.base = base
        self.token = token
        self.renderers = {}
        self.entities = set()
        self.cache = {}
        self.lock = threading.Lock()
        self.stopped = threading.Event()
        for row in config:
            entity, name, cast_id, peer = (row.get(key) for key in ("entity", "name", "castId", "peer")) if isinstance(row, dict) else (None, None, None, None)
            if not isinstance(entity, str) or not ENTITY.fullmatch(entity) or not isinstance(peer, str) or not ENTITY.fullmatch(peer) or not isinstance(name, str) or not 1 <= len(name) <= 100:
                raise ValueError("Invalid HA renderer")
            if not isinstance(cast_id, str) or str(uuid.UUID(cast_id)) != cast_id or entity in self.entities:
                raise ValueError("Invalid duplicate HA renderer")
            kind = row.get("kind", "dlna")
            address = row.get("address")
            other_peer = row.get("otherPeer")
            audio = row.get("audio", False)
            if kind not in ("dlna", "airplay") or (other_peer is not None and (not isinstance(other_peer, str) or not ENTITY.fullmatch(other_peer))):
                raise ValueError("Invalid HA renderer transport")
            if type(audio) is not bool or (audio and kind != "airplay"):
                raise ValueError("Invalid HA renderer audio capability")
            if kind == "airplay":
                if not isinstance(address, str) or not ipaddress.IPv4Address(address).is_private:
                    raise ValueError("AirPlay requires a fixed private address")
            elif address is not None or other_peer is not None:
                raise ValueError("Invalid DLNA renderer fields")
            identifier = str(uuid.uuid5(uuid.NAMESPACE_URL, "nuvio-ha-dlna:" + entity))
            self.renderers[identifier] = Renderer(identifier, entity, name, cast_id, peer, kind, address, other_peer, audio)
            self.entities.update((entity, peer))
            if other_peer:
                self.entities.add(other_peer)
        self.thread = threading.Thread(target=self.poll, name="ha-dlna-discovery", daemon=True)
        self.thread.start()

    @classmethod
    def configured(cls, environ):
        base = environ.get("MUSIC_HA_DLNA_BASE")
        if not base:
            return None
        return cls(base, Path(environ["MUSIC_HA_DLNA_TOKEN_FILE"]).read_text(encoding="ascii").strip(),
                   json.loads(environ["MUSIC_HA_DLNA_DEVICES"]))

    def request(self, path, payload=None, read_timeout=None):
        # Never follow a redirect that could forward the credential outside HA.
        # Avoid ambient HTTP proxies on the worker's VPN network.
        try:
            with requests.Session() as client:
                client.trust_env = False
                reply = client.request("POST" if payload is not None else "GET", self.base + path,
                                       json=payload, headers={"Authorization": "Bearer " + self.token},
                                       timeout=(2, read_timeout if read_timeout is not None else 8 if payload is not None else 3), allow_redirects=False)
                if reply.status_code != 200:
                    print(json.dumps({"haDlna":"request_failed","method":"POST" if payload is not None else "GET","status":reply.status_code}),flush=True)
                    raise fault("cast_receiver_unavailable")
                return reply.json()
        except (requests.RequestException, ValueError):
            raise fault("cast_receiver_unavailable") from None

    def state(self, entity):
        if entity not in self.entities:
            raise fault("cast_receiver_unavailable", 404)
        body = self.request("/api/states/" + entity)
        if not isinstance(body, dict) or body.get("entity_id") != entity:
            raise fault("cast_receiver_unavailable")
        return State.read(body)

    def service(self, renderer, action, **data):
        if self.renderers.get(renderer.id) != renderer or action not in (
            "play_media", "media_play", "media_pause", "media_stop", "media_seek", "volume_set", "volume_mute"
        ):
            raise fault("invalid_cast_action", 400)
        self.request("/api/services/media_player/" + action, {"entity_id": renderer.entity, **data})

    def airplay_load(self, renderer, url, title):
        if self.renderers.get(renderer.id) != renderer or renderer.kind != "airplay":
            raise fault("invalid_cast_action", 400)
        # HA's Apple TV integration keeps this service call open for the
        # complete AirPlay URL playback. Stop is a separate service call.
        self.request("/api/services/media_player/play_media", {
            "entity_id": renderer.entity, "media_content_id": url,
            "media_content_type": "video", "extra": {"title": title},
        }, read_timeout=86400)

    def airplay_request(self, renderer, action="info", value=None):
        if self.renderers.get(renderer.id) != renderer or renderer.kind != "airplay":
            raise fault("invalid_cast_action", 400)
        if action == "info":
            method, path = "GET", "/playback-info"
        elif action == "rate" and value in (0, 1):
            method, path = "POST", f"/rate?value={value:.1f}"
        elif action == "seek" and type(value) in (int, float) and math.isfinite(value) and 0 <= value <= 86400:
            method, path = "POST", f"/scrub?position={value:.3f}"
        else:
            raise fault("invalid_cast_action", 400)
        try:
            with requests.Session() as client:
                client.trust_env = False
                with client.request(method, f"http://{renderer.address}:7000{path}", timeout=(2, 4),
                                    allow_redirects=False, stream=True) as reply:
                    if reply.status_code != 200:
                        raise fault("cast_receiver_unavailable")
                    if action != "info":
                        return None
                    body = reply.raw.read(65537)
            if len(body) > 65536:
                raise fault("cast_receiver_unavailable")
            data = plistlib.loads(body) if body else {}
            if not isinstance(data, dict):
                raise fault("cast_receiver_unavailable")
            return data
        except (requests.RequestException, ValueError, OSError, plistlib.InvalidFileException):
            raise fault("cast_receiver_unavailable") from None

    def poll(self):
        while not self.stopped.is_set():
            for renderer in self.renderers.values():
                if self.stopped.is_set():
                    return
                try:
                    state = self.state(renderer.entity)
                    if renderer.kind == "airplay":
                        self.airplay_request(renderer)
                except media.ServiceError:
                    state = None
                with self.lock:
                    self.cache[renderer.id] = (state, time.monotonic())
            self.stopped.wait(4)

    def list(self):
        with self.lock:
            now = time.monotonic()
            return [{"id": renderer.id, "name": renderer.name, "kind": renderer.kind, "castId": renderer.cast_id,
                     **({"audio": True} if renderer.audio else {})}
                    for renderer in self.renderers.values()
                    if renderer.id in self.cache and self.cache[renderer.id][0] is not None
                    and self.cache[renderer.id][0].state in AVAILABLE and now - self.cache[renderer.id][1] <= 15]

    def physical_id(self, device):
        renderer = self.renderers.get(device)
        return renderer.cast_id if renderer else device

    def stop_peer(self, renderer):
        if self.renderers.get(renderer.id) != renderer:
            raise fault("invalid_cast_action", 400)
        self.request("/api/services/media_player/media_stop", {"entity_id": renderer.peer})

    def connect(self, device, takeover=False):
        renderer = self.renderers.get(device)
        if renderer is None:
            raise fault("cast_receiver_unavailable", 404)
        receiver = AirPlayReceiver(self, renderer) if renderer.kind == "airplay" else DlnaReceiver(self, renderer)
        if takeover:
            receiver.take_over()
        receiver.check_available()
        return receiver

    def close(self):
        self.stopped.set()
        self.thread.join(timeout=1)


class DlnaReceiver:
    """Normalize HA status into the shared playback state machine.

    No Cast application/session identity is fabricated. Ownership and stop
    verification use HA's exact current media URL, with a fresh state read.
    """
    def __init__(self, api, renderer):
        self.api, self.renderer = api, renderer
        self.media_controller = DlnaMedia(self)
        self.expected_url = ""
        self.cached = None
        self.cached_at = 0
        self.started_at = 0
        self.started_wall = 0
        self.last_playing = None
        self.pending_seek = None
        self.pending_pause = False
        self.seek_error = False
        # None is the original movie timeline. A trimmed playlist reports
        # relative time and cannot seek to the earlier, omitted part.
        self.timeline_offset = None

    def refresh(self, fresh=False):
        now = time.monotonic()
        if not fresh and now - self.cached_at < .6:
            return self.cached
        try:
            self.cached = self.api.state(self.renderer.entity)
        except media.ServiceError:
            self.cached = None
        self.cached_at = time.monotonic()
        return self.cached

    def required(self):
        state = self.refresh(True)
        if state is None or state.state not in AVAILABLE:
            raise fault("cast_receiver_unavailable")
        return state

    def check_available(self):
        state = self.required()
        if state.state in ACTIVE and (not self.expected_url or state.url != self.expected_url):
            raise fault("cast_receiver_busy", 409)
        # The two integrations describe the same physical device. An active
        # foreign Cast app may not be reflected in its DLNA transport state.
        peer = self.api.state(self.renderer.peer)
        if peer.state in ACTIVE:
            raise fault("cast_receiver_busy", 409)
        for renderer in self.api.renderers.values():
            if renderer.kind == "airplay" and renderer.cast_id == self.renderer.cast_id:
                try:
                    playing = self.api.airplay_request(renderer)
                except media.ServiceError:
                    continue
                if playing:
                    raise fault("cast_receiver_busy", 409)

    def replacement(self):
        # The HA renderer uses a new transport URL for each grant. Keep the
        # previous adapter's seek/pause and ownership observations available
        # until acceptance, then drive the same renderer through a new adapter.
        self.check_available()
        receiver = DlnaReceiver(self.api, self.renderer)
        receiver.expected_url = self.expected_url
        return receiver

    def take_over(self):
        # Both integrations can refer to the same physical playback. Refresh
        # each after stopping the other, and never send a power-off command.
        try:
            state = self.required()
            peer = self.api.state(self.renderer.peer)
            if peer.state in ACTIVE:
                if not peer.features & STOP:
                    raise fault("cast_takeover_failed")
                self.api.stop_peer(self.renderer)
                deadline = time.monotonic() + 5
                while self.api.state(self.renderer.peer).state in ACTIVE:
                    if time.monotonic() >= deadline:
                        raise fault("cast_takeover_failed")
                    time.sleep(.25)
                state = self.required()
            if state.state in ACTIVE:
                if not state.features & STOP:
                    raise fault("cast_takeover_failed")
                self.api.service(self.renderer, "media_stop")
                deadline = time.monotonic() + 5
                while self.required().state in ACTIVE:
                    if time.monotonic() >= deadline:
                        raise fault("cast_takeover_failed")
                    time.sleep(.25)
            self.check_available()
        except media.ServiceError:
            raise fault("cast_takeover_failed") from None

    @property
    def status(self):
        state = self.refresh()
        return SimpleNamespace(volume_level=state.volume if state and state.features & VOLUME else None,
                               volume_muted=state.muted if state and state.features & MUTE else None,
                               app_id=None, session_id=None)

    @property
    def is_idle(self):
        state = self.refresh()
        return bool(state and state.state in AVAILABLE and state.state not in ACTIVE)

    @property
    def can_seek(self):
        state = self.refresh()
        return bool(not self.timeline_offset and state and state.features & SEEK)

    def owns(self, url):
        state = self.refresh(True)
        return bool(state and state.url == url)

    def stop_owned(self, *urls):
        owned_urls = {url for url in urls if url}
        state = self.required()
        if state.url and state.url not in owned_urls:
            return
        if state.state not in ACTIVE:
            return
        if state.url not in owned_urls or not state.features & STOP:
            raise fault("cast_stop_failed")
        self.api.service(self.renderer, "media_stop")
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            state = self.required()
            if state.state not in ACTIVE or (state.url and state.url not in owned_urls):
                return
            time.sleep(.25)
        raise fault("cast_stop_failed")

    def action(self, action, feature, **data):
        state = self.required()
        if not self.expected_url or state.url != self.expected_url:
            raise fault("cast_not_owned", 409)
        if not state.features & feature:
            raise fault("cast_action_unsupported", 409)
        self.api.service(self.renderer, action, **data)
        self.cached_at = 0

    def set_volume(self, value):
        self.action("volume_set", VOLUME, volume_level=value)

    def set_volume_muted(self, value):
        self.action("volume_mute", MUTE, is_volume_muted=value)


class DlnaMedia:
    def __init__(self, receiver):
        self.receiver = receiver

    def play_media(self, url, mime, *, title, current_time, autoplay, stream_type, media_info):
        receiver = self.receiver
        receiver.check_available()
        receiver.expected_url = url
        receiver.started_at = time.monotonic()
        receiver.started_wall = time.time()
        receiver.last_playing = None
        receiver.pending_seek = number(current_time) if current_time else None
        receiver.pending_pause = not autoplay
        receiver.seek_error = False
        receiver.api.service(receiver.renderer, "play_media", media_content_id=url,
                             media_content_type="video/m3u8" if "mpegurl" in mime.lower() else mime,
                             extra={"title":title,"autoplay":autoplay})
        receiver.cached_at = 0

    @property
    def status(self):
        receiver = self.receiver
        state = receiver.refresh()
        if state is None or state.state not in AVAILABLE:
            return SimpleNamespace(content_id=None, player_state="UNKNOWN", idle_reason=None,
                                   adjusted_current_time=0, duration=0)
        own = bool(receiver.expected_url and state.url == receiver.expected_url)
        reason = None
        player_state = {"playing":"PLAYING", "paused":"PAUSED", "buffering":"BUFFERING"}.get(state.state, "IDLE")
        if own and state.state in ("playing", "paused"):
            if state.position_updated >= receiver.started_wall - 1 and (state.duration or state.position or state.state == "playing"):
                receiver.last_playing = state
                # Wait until the renderer actually has the item before seeking.
                if receiver.pending_seek is not None:
                    if state.features & SEEK:
                        try:
                            receiver.action("media_seek", SEEK, seek_position=receiver.pending_seek)
                        except media.ServiceError:
                            receiver.seek_error = True
                        receiver.pending_seek = None
                    elif time.monotonic() - receiver.started_at > 8:
                        receiver.seek_error = True
                        receiver.pending_seek = None
                if receiver.pending_pause and state.features & PAUSE:
                    try: receiver.action("media_pause", PAUSE)
                    except media.ServiceError: pass
                    receiver.pending_pause = False
            # HA can optimistically report playing before a DLNA decoder loads.
            if not receiver.last_playing or receiver.pending_seek is not None:
                player_state = "BUFFERING"
        elif own and state.state not in ACTIVE and receiver.last_playing:
            last = receiver.last_playing
            if last.duration and max(last.position, state.position) >= max(0, last.duration - 8):
                reason = "FINISHED"
            else:
                reason = "CANCELLED"
        offset = (receiver.timeline_offset or 0) if own else 0
        return SimpleNamespace(content_id=state.url or None, player_state=player_state, idle_reason=reason,
                               adjusted_current_time=state.position + offset, duration=state.duration + offset if state.duration else 0)

    def play(self):
        self.receiver.action("media_play", PLAY)

    def pause(self):
        self.receiver.action("media_pause", PAUSE)

    def seek(self, value):
        if not self.receiver.can_seek:
            raise fault("cast_action_unsupported", 409)
        self.receiver.action("media_seek", SEEK, seek_position=value)


class AirPlayReceiver:
    """HA-owned AirPlay URL playback with the renderer's session telemetry.

    HA's Apple TV integration does not surface video positions on an
    AirPlay-only receiver. Keep its own long-running LOAD request and verify
    the UUID from the admitted receiver before giving it playback commands.
    """
    def __init__(self, api, renderer):
        self.api, self.renderer = api, renderer
        self.media_controller = AirPlayMedia(self)
        self.expected_url = ""
        self.session_uuid = None
        self.finished = threading.Event()
        self.finished.set()
        self.cancelled = threading.Event()
        self.failed = False
        self.cached = None
        self.cached_at = 0
        self.started_at = 0
        self.last_position = self.last_duration = 0
        self.timeline_offset = None
        self.seek_error = False
        self.pending_seek = None
        self.seek_sent = 0
        self.pending_pause = False

    def info(self, fresh=False):
        if fresh or self.cached is None or time.monotonic() - self.cached_at >= .6:
            self.cached = self.api.airplay_request(self.renderer)
            self.cached_at = time.monotonic()
        return self.cached

    @staticmethod
    def identifier(info):
        value = info.get("uuid")
        return value if isinstance(value, str) and 1 <= len(value) <= 100 else None

    def check_available(self):
        state = self.api.state(self.renderer.entity)
        if state.state not in AVAILABLE:
            raise fault("cast_receiver_unavailable")
        current = self.info(True)
        if current and (not self.session_uuid or self.identifier(current) != self.session_uuid):
            raise fault("cast_receiver_busy", 409)
        for peer in (self.renderer.peer, self.renderer.other_peer):
            if peer and self.api.state(peer).state in ACTIVE:
                raise fault("cast_receiver_busy", 409)

    def take_over(self):
        # A foreign AirPlay connection cannot be stopped by HA's own stream
        # controller. The user can disconnect it from the original sender.
        try:
            self.check_available()
        except media.ServiceError:
            raise fault("cast_takeover_failed") from None

    def replacement(self):
        self.check_available()
        self.stop_owned(self.expected_url)
        return AirPlayReceiver(self.api, self.renderer)

    @property
    def status(self):
        return SimpleNamespace(volume_level=None, volume_muted=None, app_id=None, session_id=None)

    @property
    def is_idle(self):
        try:
            return not self.info(True) and self.finished.is_set()
        except media.ServiceError:
            return False

    @property
    def can_seek(self):
        if self.timeline_offset is not None:
            return False
        try:
            info = self.info()
            return bool(self.session_uuid and self.identifier(info) == self.session_uuid and info.get("seekableTimeRanges"))
        except media.ServiceError:
            return False

    def control(self, action, value):
        info = self.info(True)
        if not self.session_uuid or self.identifier(info) != self.session_uuid or self.finished.is_set():
            raise fault("cast_not_owned", 409)
        self.api.airplay_request(self.renderer, action, value)
        self.cached_at = 0

    def stop_owned(self, *urls):
        if self.expected_url not in urls or not self.expected_url:
            return
        self.cancelled.set()
        info = self.info(True)
        identity = self.identifier(info)
        if self.session_uuid and identity and identity != self.session_uuid:
            return
        if self.finished.is_set() and not info:
            return
        # Only HA's own ongoing LOAD is eligible for STOP. During initial
        # loading it may not have published a UUID yet.
        if (self.finished.is_set() and not self.session_uuid) or (info and not identity):
            raise fault("cast_stop_failed")
        self.api.service(self.renderer, "media_stop")
        deadline = time.monotonic() + 8
        last_stop = time.monotonic()
        while time.monotonic() < deadline:
            current = self.info(True)
            if self.finished.is_set() and (not current or self.session_uuid and self.identifier(current) != self.session_uuid):
                return
            if current and not self.session_uuid and not self.finished.is_set():
                self.session_uuid = self.identifier(current)
            # A disconnected pending LOAD may only have just entered HA.
            # Retry STOP while the request is outstanding and the exact
            # receiver session is still ours.
            if time.monotonic() - last_stop >= 1.5 and (not current or self.identifier(current) == self.session_uuid):
                self.api.service(self.renderer, "media_stop")
                last_stop = time.monotonic()
            time.sleep(.25)
        raise fault("cast_stop_failed")

    def set_volume(self, value):
        raise fault("cast_action_unsupported", 409)

    def set_volume_muted(self, value):
        raise fault("cast_action_unsupported", 409)


class AirPlayMedia:
    def __init__(self, receiver):
        self.receiver = receiver

    def play_media(self, url, mime, *, title, current_time, autoplay, stream_type, media_info):
        receiver = self.receiver
        if not receiver.finished.is_set():
            receiver.stop_owned(receiver.expected_url)
        receiver.check_available()
        receiver.expected_url = url
        receiver.session_uuid = None
        receiver.started_at = time.monotonic()
        receiver.last_position = receiver.last_duration = 0
        receiver.pending_seek = number(current_time) if current_time else None
        receiver.seek_sent = 0
        receiver.seek_error = receiver.failed = False
        receiver.pending_pause = not autoplay
        receiver.cached_at = 0
        receiver.cancelled.clear()
        receiver.finished.clear()

        def load():
            try:
                if not receiver.cancelled.is_set():
                    receiver.api.airplay_load(receiver.renderer, url, title)
            except Exception:
                receiver.failed = True
            finally:
                receiver.finished.set()

        threading.Thread(target=load, name="ha-airplay-load", daemon=True).start()

    @property
    def status(self):
        receiver = self.receiver
        try:
            info = receiver.info()
        except media.ServiceError:
            return SimpleNamespace(content_id=None, player_state="UNKNOWN", idle_reason=None, adjusted_current_time=0, duration=0)
        identity = receiver.identifier(info)
        if identity and not receiver.session_uuid and not receiver.finished.is_set() and receiver.expected_url:
            receiver.session_uuid = identity
        own = bool(identity and identity == receiver.session_uuid)
        if own and not receiver.finished.is_set():
            position = number(info.get("position"))
            duration = number(info.get("duration"))
            offset = receiver.timeline_offset or 0
            ready = info.get("readyToPlay") is True
            if ready and receiver.pending_seek is not None:
                if not receiver.seek_sent:
                    try:
                        receiver.control("seek", receiver.pending_seek)
                        receiver.seek_sent = time.monotonic()
                    except media.ServiceError:
                        receiver.seek_error = True
                        receiver.pending_seek = None
                elif abs(position - receiver.pending_seek) < 4 or position >= receiver.pending_seek:
                    receiver.pending_seek = None
                elif time.monotonic() - receiver.seek_sent > 8:
                    receiver.seek_error = True
                    receiver.pending_seek = None
            if ready and receiver.pending_pause and receiver.pending_seek is None:
                try:
                    receiver.control("rate", 0)
                except media.ServiceError:
                    pass
                receiver.pending_pause = False
                return SimpleNamespace(content_id=receiver.expected_url, player_state="BUFFERING", idle_reason=None,
                                       adjusted_current_time=position + offset, duration=duration + offset)
            receiver.last_position = position + offset
            receiver.last_duration = duration + offset if duration else 0
            state = "BUFFERING" if not ready or receiver.pending_seek is not None else "PAUSED" if info.get("rate") == 0 else "PLAYING"
            return SimpleNamespace(content_id=receiver.expected_url, player_state=state, idle_reason=None,
                                   adjusted_current_time=receiver.last_position, duration=receiver.last_duration)
        reason = "ERROR" if receiver.failed or (receiver.finished.is_set() and receiver.expected_url and not receiver.last_duration) else "FINISHED" if receiver.last_duration and receiver.last_position >= receiver.last_duration - 3 else "CANCELLED" if receiver.session_uuid else None
        return SimpleNamespace(content_id=receiver.expected_url if not info and receiver.finished.is_set() else None,
                               player_state="IDLE" if receiver.finished.is_set() else "BUFFERING", idle_reason=reason,
                               adjusted_current_time=receiver.last_position, duration=receiver.last_duration)

    def play(self):
        self.receiver.control("rate", 1)

    def pause(self):
        self.receiver.control("rate", 0)

    def seek(self, value):
        if not self.receiver.can_seek:
            raise fault("cast_action_unsupported", 409)
        self.receiver.control("seek", value)
