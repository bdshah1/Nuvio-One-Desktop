"""Nuvio's private LAN Cast controller. No Home Assistant or browser Cast SDK."""
from dataclasses import dataclass, field
import ipaddress
import math
import os
import re
import secrets
import threading
import time
from urllib.parse import urlsplit
from pathlib import Path

import media_service as media
from cast_range import CHUNK, RangeSource, byte_range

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
MAX_SECONDS = 8 * 3600


def fault(status, code):
    return media.ServiceError(status, code)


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
        self.browser = CastBrowser(SimpleCastListener(lambda *_: None), None, list(hosts))
        self.browser.start_discovery()

    def known(self):
        # Never return a device address or accept one from the browser.
        return {str(info.uuid): info for info in list(self.browser.devices.values())
                if info.host in self.hosts and (self.allowed is None or str(info.uuid) in self.allowed)}

    def list(self):
        return [{"id": key, "name": info.friendly_name, "kind": info.cast_type or "cast"}
                for key, info in sorted(self.known().items(), key=lambda item: item[1].friendly_name)]

    def connect(self, device):
        info = self.known().get(device)
        if not info:
            raise fault(404, "cast_receiver_unavailable")
        # Known hosts were discovered by the OSS host browser, which resolves
        # the current group coordinator and control port rather than pinning it.
        for attempt in range(2):
            cast = None
            try:
                cast = self.library.get_chromecast_from_cast_info(info, None, timeout=5)
                cast.wait(timeout=6)
                return cast
            except Exception:
                disconnect(cast)
                if attempt == 0:
                    time.sleep(0.25)
        raise fault(503, "cast_receiver_unavailable")

    def close(self):
        self.browser.stop_discovery()


def disconnect(cast):
    if cast:
        try:
            cast.disconnect(timeout=2)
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
    live: bool = False
    info: dict = field(default_factory=dict)
    fallback: object = None
    next_music: object = None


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
    advancing: bool = False
    next_music: object = None
    closed: bool = False
    lock: threading.RLock = field(default_factory=threading.RLock)

    @property
    def prefix(self):
        return f"{MEDIA}/{self.id}/{self.receiver}/"

    def expired(self):
        now = time.monotonic()
        return self.closed or now - self.created > MAX_SECONDS or now - self.touched > (IDLE_SECONDS if self.started else FIRST_USE)


class Controller:
    def __init__(self, base, devices, owner_verifier, source_for):
        parsed = urlsplit(base)
        if parsed.scheme != "http" or not private_host(parsed.hostname) or not parsed.port or parsed.path or parsed.query or parsed.fragment or parsed.username:
            raise ValueError("Cast media base must be a private LAN IP and port")
        self.base, self.devices, self.verify, self.source_for = base, devices, owner_verifier, source_for
        self.sessions = {}
        self.reservations = {}
        self.lock = threading.RLock()
        self.stopped = threading.Event()
        self.janitor = threading.Thread(target=self.reap, daemon=True)
        self.janitor.start()

    def reap(self):
        while not self.stopped.wait(2):
            with self.lock:
                sessions = list(self.sessions.values())
            for session in sessions:
                if not session.lock.acquire(blocking=False):
                    continue
                try:
                    if session.started and not session.closed:
                        m = session.cast.media_controller.status if session.cast else None
                        if session.advancing or (m and m.content_id == session.url and m.player_state in ("PLAYING", "PAUSED")):
                            session.touched = time.monotonic()
                    if session.expired():
                        self.release(session)
                    elif session.started and (session.queue or session.source.fallback):
                        try:
                            self.status(session, touch=False)
                        except media.ServiceError:
                            pass
                finally:
                    session.lock.release()

    def close(self):
        self.stopped.set()
        with self.lock:
            sessions = list(self.sessions.values())
        for session in sessions:
            self.release(session)
        self.devices.close()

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
        return session

    def source_session(self, key, token):
        session = self.lookup(key)
        if not session.source.file or not token or not secrets.compare_digest(session.sender, token):
            raise fault(403, "cast_access_denied")
        return session

    def receiver_session(self, key, token):
        session = self.lookup(key)
        if not secrets.compare_digest(session.receiver, token):
            raise fault(403, "cast_access_denied")
        return session

    def prepare(self, owner, data, headers):
        device, title, descriptor = data.get("device"), data.get("title"), data.get("source")
        if not isinstance(device, str) or not UUID.fullmatch(device) or not isinstance(title, str) or not title.strip() or len(title) > 200 or not isinstance(descriptor, dict):
            raise fault(400, "invalid_cast_request")
        if device not in {item["id"] for item in self.devices.list()}:
            raise fault(404, "cast_receiver_unavailable")
        queue = descriptor.get("queue", [])
        if (not isinstance(queue, list) or len(queue) > MAX_QUEUE or (queue and descriptor.get("kind") != "music")
                or any(not isinstance(item, dict) or not isinstance(item.get("video"), str) or not media.VIDEO_ID.fullmatch(item["video"])
                       or not isinstance(item.get("title"), str) or not 1 <= len(item["title"]) <= 200 for item in queue)):
            raise fault(400, "invalid_cast_queue")
        kind, identifier = descriptor.get("kind"), descriptor.get("id")
        if not isinstance(kind, str):
            raise fault(400, "invalid_cast_source")
        source_key = (kind, identifier) if kind != "local" and isinstance(identifier, str) else None
        with self.lock:
            if (self.stopped.is_set() or len(self.sessions) + len(self.reservations) >= MAX_SESSIONS
                    or device in self.reservations or any(s.device == device for s in self.sessions.values())
                    or (source_key and (source_key in self.reservations.values() or any(s.source_key == source_key for s in self.sessions.values())))):
                raise fault(409, "cast_receiver_busy")
            self.reservations[device] = source_key
        source = None
        inserted = False
        try:
            if kind == "local":
                size, mime = descriptor.get("size"), descriptor.get("mime")
                if type(size) is not int or not 1 <= size <= 4 * 1024**3 or mime not in ("audio/mp4", "video/mp4"):
                    raise fault(400, "invalid_cast_file")
                source = Source(mime, file=RangeSource(size))
            else:
                source = self.source_for(owner, descriptor, headers)
            session = Session(owner, device, title, source, source_key=source_key)
            if source.next_music:
                session.queue = [(item["video"], item["title"]) for item in queue]
                session.next_music = source.next_music
            session.url = self.base + (source.external or session.prefix + source.entry)
            with self.lock:
                if self.stopped.is_set():
                    raise fault(503, "cast_unavailable")
                self.sessions[session.id] = session
                inserted = True
            return {"id": session.id, "sender": session.sender if source.file else None}
        finally:
            with self.lock:
                self.reservations.pop(device, None)
            if source and not inserted:
                if source.file:
                    source.file.close()
                if source.release:
                    try:
                        source.release()
                    except Exception:
                        pass

    def start(self, session, position, autoplay):
        if type(position) not in (int, float) or not math.isfinite(position) or not 0 <= position <= 86400 or type(autoplay) is not bool:
            raise fault(400, "invalid_cast_position")
        with session.lock:
            if session.closed or session.started:
                raise fault(409, "cast_already_started")
            cast = self.devices.connect(session.device)
            session.cast = cast
            if not cast.is_idle:
                # A default receiver can be idle even though its app is open.
                cast.media_controller.update_status()
                time.sleep(0.3)
                state = cast.media_controller.status.player_state
                if state != "IDLE" or not cast.status or cast.status.app_id != "CC1AD845":
                    self.release(session)
                    raise fault(409, "cast_receiver_busy")
            try:
                session.last_position = position
                self.load(session, position, autoplay)
            except Exception:
                self.release(session)
                raise fault(503, "cast_load_failed") from None

    def load(self, session, position, autoplay):
        session.cast.media_controller.play_media(session.url, session.source.mime, title=session.title,
            current_time=None if session.source.live else position, autoplay=autoplay,
            stream_type="LIVE" if session.source.live else "BUFFERED", media_info=session.source.info)
        session.started = True
        session.started_at = session.touched = time.monotonic()

    def retry_format(self, session, m):
        # A browser-compatible rendition may still fail on an older receiver.
        # Retry only the same authorized source, before playback was confirmed.
        fallback = session.source.fallback
        if (session.loaded or not fallback or not session.cast.status or session.cast.status.app_id != "CC1AD845"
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
            return True
        except Exception:
            return False

    def advance(self, session):
        if session.advancing or not session.queue:
            return session.advancing
        video, title = session.queue.pop(0)
        session.advancing = True

        def open_next():
            source = None
            prior = None
            try:
                source = session.next_music(video)
                with session.lock:
                    if session.closed:
                        return
                    m = session.cast.media_controller.status
                    if m.content_id not in (None, "", session.url) or m.player_state in ("PLAYING", "PAUSED"):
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
                    session.queue_offset += 1
            except Exception:
                with session.lock:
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

    def snapshot(self, session, state, position):
        result = {"state": state, "position": position, "duration": session.last_duration,
                  "queueOffset": session.queue_offset}
        volume = getattr(session.cast.status, "volume_level", None) if session.cast else None
        if type(volume) in (int, float) and math.isfinite(volume) and 0 <= volume <= 1:
            result["volume"] = volume
        muted = getattr(session.cast.status, "volume_muted", None) if session.cast else None
        if type(muted) is bool:
            result["muted"] = muted
        return result

    def status(self, session, touch=True):
        with session.lock:
            if session.closed:
                raise fault(410, "cast_ended")
            if touch:
                session.touched = time.monotonic()
            if session.advancing:
                return self.snapshot(session, "loading", session.last_position)
            m = session.cast.media_controller.status if session.cast else None
            if not m or m.content_id != session.url:
                state = "loading" if not session.started or (not session.loaded and time.monotonic() - session.started_at < 25) else "disconnected"
                if session.loaded and m and not m.content_id and m.player_state == "IDLE" and m.idle_reason == "FINISHED":
                    state = "finished"
                if state == "finished" and self.advance(session):
                    state = "loading"
                if state == "disconnected" and self.retry_format(session, m):
                    state = "loading"
                return self.snapshot(session, state, session.last_duration if state == "finished" else session.last_position)
            position = m.adjusted_current_time or 0
            duration = m.duration or 0
            state = {"PLAYING": "playing", "BUFFERING": "loading", "PAUSED": "paused", "IDLE": "finished" if m.idle_reason == "FINISHED" else "disconnected"}.get(m.player_state, "loading")
            # The default receiver briefly reports the newly assigned URL as
            # IDLE without a reason before its first HTTP request.
            if m.player_state == "IDLE" and not session.loaded and not m.idle_reason and time.monotonic() - session.started_at < 25:
                state = "loading"
            if state == "disconnected" and self.retry_format(session, m):
                return self.snapshot(session, "loading", session.last_position)
            if state in ("playing", "paused"):
                session.loaded = True
            if math.isfinite(position):
                session.last_position = position
            if math.isfinite(duration) and duration > 0:
                session.last_duration = duration
            if state == "finished" and self.advance(session):
                state = "loading"
            return self.snapshot(session, state, session.last_duration if state == "finished" else session.last_position)

    def command(self, session, action, value):
        with session.lock:
            if not session.cast or session.closed or session.cast.media_controller.status.content_id != session.url:
                raise fault(409, "cast_not_owned")
            m = session.cast.media_controller
            if action == "play": m.play()
            elif action == "pause": m.pause()
            elif action == "seek" and not session.source.live and type(value) in (int, float) and math.isfinite(value) and 0 <= value <= 86400: m.seek(value)
            elif action == "volume" and type(value) in (int, float) and math.isfinite(value) and 0 <= value <= 1:
                session.cast.set_volume(value)
                if value > 0 and getattr(session.cast.status, "volume_muted", False) is True:
                    session.cast.set_volume_muted(False)
            elif action == "mute" and type(value) is bool:
                session.cast.set_volume_muted(value)
            else: raise fault(400, "invalid_cast_action")
            session.touched = time.monotonic()

    def release(self, session):
        with session.lock:
            if session.closed:
                return
            session.closed = True
            if session.source.file:
                session.source.file.close()
            if session.cast and session.cast.media_controller.status.content_id == session.url:
                try: session.cast.media_controller.stop()
                except Exception: pass
            disconnect(session.cast)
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
        data = self.json_body(MAX_PREPARE_BODY if action == "prepare" else 4096)
        profile = data.get("profile")
        if type(profile) is not int or not 1 <= profile <= 6:
            raise fault(403, "profile_unverified")
        owner = controller.verify(self.headers.get("Authorization"), self.headers.get("apikey"), profile, media.canonical_uuid(data.get("profileUuid")))
        if action == "devices":
            self.reply_json(200, {"devices": controller.devices.list()})
            return
        if action == "prepare":
            self.reply_json(200, controller.prepare(owner, data, self.headers))
            return
        session = controller.owned(data.get("id"), owner)
        if action == "start": controller.start(session, data.get("position", 0), data.get("autoplay", True))
        elif action == "stop": controller.release(session)
        elif action == "status":
            self.reply_json(200, controller.status(session));return
        elif action in ("play", "pause", "seek", "volume", "mute"): controller.command(session, action, data.get("value"))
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
            if match.group(3) != "file": raise fault(404, "not_found")
            self.local_file(session)
        elif source.prepared:
            if match.group(3) != "file": raise fault(404, "not_found")
            self.prepared_file(session)
        else:
            response = source.read(match.group(3), self.headers.get("Range"), session.prefix)
            self.send_response(response.status);self.cors();self.send_header("Content-Type", response.content_type)
            self.send_header("Content-Length", str(len(response.body)))
            if response.content_range:
                self.send_header("Content-Range", response.content_range)
            self.end_headers()
            if self.command != "HEAD": self.wfile.write(response.body)

    def prepared_file(self, session):
        job, file, start, end, partial, done = session.source.prepared(self.headers.get("Range"))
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

    def local_file(self, session):
        source = session.source.file
        try: start, end, partial = byte_range(self.headers.get("Range"), source.size)
        except media.ServiceError:
            self.send_response(416);self.cors();self.send_header("Content-Range", f"bytes */{source.size}");self.send_header("Content-Length", "0");self.end_headers();return
        # Request the first chunk before committing response headers, so that a
        # sleeping sender yields a retryable failure instead of invalid bytes.
        cursor = start
        first = None if self.command == "HEAD" else source.read(cursor, min(end-cursor+1, CHUNK-cursor%CHUNK))
        self.send_response(206 if partial else 200);self.cors();self.send_header("Content-Type", session.source.mime);self.send_header("Accept-Ranges", "bytes");self.send_header("Content-Length", str(end-start+1))
        if partial: self.send_header("Content-Range", f"bytes {start}-{end}/{source.size}")
        self.end_headers()
        if self.command == "HEAD":return
        try:
            while cursor <= end and not session.closed:
                value = first if first is not None else source.read(cursor, min(end-cursor+1, CHUNK-cursor%CHUNK))
                first = None
                self.wfile.write(value);cursor += len(value);session.touched = time.monotonic()
        except (OSError, media.ServiceError):
            # The response has already started. Close instead of appending an
            # error JSON body to the file; the receiver can retry its range.
            self.close_connection = True


def serve(controller, bind, port, ingress_key):
    server = media.BoundedServer((bind, port), controller)
    server.RequestHandlerClass = Handler
    server.ingress_key = ingress_key
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def configured(owner_verifier, source_for):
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

    controller = Controller(base, Devices(hosts, allowed), verify, source_for)
    return serve(controller, os.environ.get("MUSIC_BIND", "127.0.0.1"), int(os.environ.get("MUSIC_CAST_PORT", "8103")), ingress_key)
