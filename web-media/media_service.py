"""Loopback public OneTube HLS resolver and SponsorBlock adapter."""

from collections import OrderedDict, deque
from dataclasses import dataclass
import hashlib
import hmac
import http.client
import http.server
import io
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import secrets
import socket
import ssl
import subprocess
import sys
import threading
import time
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit
import uuid
import zlib
from chapters import validated_chapters
from storyboard import checked_descriptor


PREFIX = "/onetube/web/media"
HISTORY_PROOF_PATH = "/internal/onetube/history-proof"
HISTORY_PROOF_HEADER = "X-OneTube-Internal-Key"
HISTORY_PROOF_FRESH_SECONDS = 120
INTERNAL_KEY_PATTERN = re.compile(r"[\x21-\x7e]{32,128}")
VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
GUEST_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
VISIBLE_ASCII_URL = re.compile(r"[\x21-\x7e]{1,8192}")
SESSION_PATH = re.compile(
    PREFIX + r"/session/([a-f0-9]{32})/(master\.m3u8|[a-f0-9]{32}\.[a-z0-9]{1,5})"
)
COMPACT_SEGMENT_PATH = re.compile(
    PREFIX + r"/session/([a-f0-9]{32})/segment/([a-f0-9]{32})/(\d{1,5})-([a-f0-9]{24})\.([a-z0-9]{1,5})"
)
SPRITE_PATH = re.compile(PREFIX + r"/session/([a-f0-9]{32})/sprite/(0|[1-9][0-9]{0,3})\.jpg")
RECEIVER_PATH = re.compile(PREFIX + r"/receiver/([a-f0-9]{32})/([a-f0-9]{64})/(.+)")
BYTE_RANGE = re.compile(r"bytes=(\d{1,18})?-(\d{1,18})?")
CONTENT_RANGE = re.compile(r"bytes (\d{1,19})-(\d{1,19})/(\d{1,19}|\*)")
JSON_LIMIT = 1024 * 1024
MASTER_MANIFEST_LIMIT = 1024 * 1024
MEDIA_MANIFEST_LIMIT = 8 * 1024 * 1024
LONG_VOD_MANIFEST_LIMIT = 48 * 1024 * 1024
MASTER_LINE_LIMIT = 2048
MEDIA_LINE_LIMIT = 65536
LONG_VOD_LINE_LIMIT = 150000
COMPACT_THRESHOLD_BYTES = 4 * 1024 * 1024
COMPACT_THRESHOLD_SEGMENTS = 4096
COMPACT_URL_LIMIT = 65536
COMPACT_BLOCK_SIZE = 128
COMPACT_BYTES_LIMIT = 24 * 1024 * 1024
PLAYLIST_SECONDS = 40
LONG_VOD_HINT_MS = 6 * 60 * 60 * 1000
MEDIA_LIMIT = 24 * 1024 * 1024
SESSION_TTL = 7200
SESSION_IDLE = 300
SESSION_LIMIT = 32
PROFILE_SESSION_LIMIT = 8
TARGET_LIMIT = 65536
SESSION_TARGET_BYTES = 96 * 1024 * 1024
GLOBAL_TARGET_BYTES = 256 * 1024 * 1024
TARGET_OVERHEAD = 512
OPEN_SECONDS = 65
USER_AGENT = "Mozilla/5.0"
MIME_HLS = "application/vnd.apple.mpegurl"
MEDIA_TYPES = frozenset({
    "application/octet-stream", "binary/octet-stream", "video/mp2t",
    "video/mp4", "audio/mp4", "audio/mpeg", "audio/aac",
    "audio/mp2t", "audio/webm", "video/webm", "text/vtt",
})
MEDIA_SUFFIXES = {
    "ts": "video/mp2t", "m4s": "video/mp4", "mp4": "video/mp4",
    "aac": "audio/aac", "m4a": "audio/mp4", "mp3": "audio/mpeg",
    "vtt": "text/vtt", "webm": "video/webm",
}
SPONSOR_CATEGORIES = frozenset({
    "sponsor", "selfpromo", "interaction", "intro", "outro",
    "preview", "music_offtopic", "filler",
})
TLS = ssl.create_default_context()
HOME_ACCOUNT_URL_ENV = "NUVIO_HOME_ACCOUNT_URL"
COOKIE_NAME = "onetube_media"


class ServiceError(Exception):
    def __init__(self, status, code):
        super().__init__(code)
        self.status = status
        self.code = code


def upstream_error(code="media_unavailable"):
    return ServiceError(502, code)


def media_cookie(headers):
    """Read only our cookie, ignoring malformed unrelated cookie fields."""
    values = []
    for header in headers:
        for field in header.split(";"):
            name, separator, value = field.strip().partition("=")
            if name.strip() == COOKIE_NAME:
                values.append(value.strip() if separator else "")
    if len(values) == 1 and re.fullmatch(r"[a-f0-9]{64}", values[0]):
        return values[0]
    return None


def checked_url(url, sponsor=False, sprite=False):
    if (
        not isinstance(url, str) or not VISIBLE_ASCII_URL.fullmatch(url)
        or "\\" in url
    ):
        raise upstream_error("unapproved_destination")
    try:
        parsed = urlsplit(url)
        host = parsed.hostname or ""
        valid_host = host == "i.ytimg.com" if sprite else host == "sponsor.ajay.app" if sponsor else (
            host == "googlevideo.com" or host.endswith(".googlevideo.com")
        )
        if (
            not valid_host or not re.fullmatch(r"[a-z0-9.-]+", host)
            or ".." in host or parsed.scheme != "https" or parsed.port not in (None, 443)
            or parsed.username is not None or parsed.password is not None or parsed.fragment
            or parsed.netloc.lower() not in (host, host + ":443")
            or not parsed.path.startswith("/")
            or (sprite and not re.fullmatch(r"/sb/[A-Za-z0-9_-]{11}/storyboard[0-9]+_L[0-9]+/M(?:0|[1-9][0-9]{0,3})\.jpg", parsed.path))
        ):
            raise ValueError()
    except ValueError:
        raise upstream_error("unapproved_destination") from None
    return parsed


def canonical_uuid(value):
    try:
        if not isinstance(value, str) or str(uuid.UUID(value)) != value:
            raise ValueError()
        return value
    except (ValueError, TypeError, AttributeError):
        raise ServiceError(403, "profile_unverified") from None


def home_account_connection(timeout):
    account = urlsplit(os.environ.get(HOME_ACCOUNT_URL_ENV, "").strip())
    if (
        account.scheme != "https" or not account.hostname
        or account.username is not None or account.password is not None
        or account.path not in ("", "/") or account.query or account.fragment
    ):
        raise ValueError("Expected a Home account HTTPS origin")
    return http.client.HTTPSConnection(account.hostname, port=account.port, timeout=timeout, context=TLS)


def home_json(path, bearer, key, post=False, deadline=None):
    # Exact trusted home endpoint. Do not follow redirects, use proxies, or
    # send the session headers to any of the media or extractor hosts.
    deadline = min(time.monotonic() + 20, deadline if deadline is not None else math.inf)
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise upstream_error("profile_service_unavailable")
    try:
        conn = home_account_connection(min(12, remaining))
    except ValueError:
        raise upstream_error("profile_service_unavailable") from None
    headers = {"Authorization": bearer, "apikey": key, "Accept": "application/json"}
    if post:
        headers["Content-Type"] = "application/json"
    try:
        conn.request("POST" if post else "GET", path, "{}" if post else None, headers)
        with conn.getresponse() as response:
            if response.status in (401, 403):
                raise ServiceError(401, "sign_in_required")
            if response.status != 200:
                raise upstream_error("profile_service_unavailable")
            body = bytearray()
            while True:
                if time.monotonic() > deadline:
                    raise upstream_error("profile_service_unavailable")
                chunk = response.read1(min(65536, JSON_LIMIT + 1 - len(body)))
                if not chunk:
                    break
                body.extend(chunk)
                if len(body) > JSON_LIMIT:
                    raise upstream_error("profile_service_unavailable")
            if time.monotonic() > deadline:
                raise upstream_error("profile_service_unavailable")
            return json.loads(body)
    except ServiceError:
        raise
    except (OSError, ValueError, http.client.HTTPException):
        raise upstream_error("profile_service_unavailable") from None
    finally:
        conn.close()


def matching_aliases(row, aliases, expected):
    values = [row[name] for name in aliases if name in row]
    return bool(values) and all(type(value) is type(expected) and value == expected for value in values)


def validate_profile(user_row, profiles, profile, profile_uuid):
    if not isinstance(user_row, dict) or not isinstance(profiles, list):
        raise upstream_error("profile_service_unavailable")
    try:
        account_owner = canonical_uuid(user_row.get("id"))
    except ServiceError:
        raise ServiceError(401, "sign_in_required") from None
    if not 1 <= profile <= 6:
        raise ServiceError(403, "profile_unverified")
    matches = [
        row for row in profiles if isinstance(row, dict)
        and matching_aliases(row, ("profile_index", "profileIndex"), profile)
    ]
    if len(matches) != 1:
        raise ServiceError(403, "profile_unverified")
    row = matches[0]
    if (
        canonical_uuid(row.get("id")) != profile_uuid
        or not matching_aliases(row, ("user_id", "userId"), account_owner)
        or not matching_aliases(row, ("pin_enabled", "pinEnabled"), False)
    ):
        raise ServiceError(403, "profile_unverified")
    return account_owner, profile_uuid


def verify_home_owner(bearer, api_key, profile, profile_uuid):
    if not (
        isinstance(bearer, str) and bearer.startswith("Bearer ") and 7 < len(bearer) <= 8192
        and isinstance(api_key, str) and 0 < len(api_key) <= 8192
        and all(32 <= ord(char) < 127 for char in bearer)
        and all(33 <= ord(char) < 127 for char in api_key)
    ):
        raise ServiceError(401, "sign_in_required")
    deadline = time.monotonic() + 20
    return validate_profile(
        home_json("/auth/v1/user", bearer, api_key, deadline=deadline),
        home_json("/rest/v1/rpc/sync_pull_profiles", bearer, api_key, post=True, deadline=deadline),
        profile, profile_uuid,
    )


def public_address(address):
    ip = ipaddress.ip_address(address)
    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None:
        ip = mapped
    return ip.is_global and not ip.is_multicast and not ip.is_reserved


def resolve_public(host):
    records = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    if not records or any(not public_address(record[4][0]) for record in records):
        raise upstream_error("unapproved_address")
    # Connect to exactly one of the addresses we validated, never re-resolve it.
    return list(dict.fromkeys(record[4][0] for record in records))


class PinnedHttps(http.client.HTTPSConnection):
    def connect(self):
        addresses = resolve_public(self.host)
        last_error = None
        deadline = time.monotonic() + self.timeout
        for address in addresses:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                sock = socket.create_connection((address, 443), min(remaining, 5))
            except OSError as error:
                last_error = error
                continue
            try:
                sock.settimeout(max(0.1, deadline - time.monotonic()))
                self.sock = TLS.wrap_socket(sock, server_hostname=self.host)
                self.sock.settimeout(self.timeout)
                return
            except (OSError, ssl.SSLError) as error:
                sock.close()
                last_error = error
        raise OSError("upstream_connect_failed") from last_error


@dataclass(frozen=True)
class Upstream:
    status: int
    content_type: str
    body: bytes
    content_range: str | None = None
    history_delivery: bool = False


def jpeg_dimensions(data):
    """Read bounded baseline/progressive JPEG dimensions before browser decoding."""
    if not isinstance(data, bytes) or len(data) > 2 * 1024 * 1024 or len(data) < 12 or not data.startswith(b"\xff\xd8") or not data.endswith(b"\xff\xd9"):
        return None
    pos, dimensions = 2, None
    while pos + 4 <= len(data):
        if data[pos] != 0xff:
            return None
        while pos < len(data) and data[pos] == 0xff:
            pos += 1
        if pos >= len(data):
            return None
        marker = data[pos]
        pos += 1
        if marker == 0xda:
            return dimensions
        if marker in (0xd8, 0xd9, 0x00) or pos + 2 > len(data):
            return None
        length = int.from_bytes(data[pos:pos + 2], "big")
        if length < 2 or pos + length > len(data):
            return None
        if marker in (0xc0, 0xc2):
            if dimensions is not None or length < 8 or data[pos + 2] != 8:
                return None
            height = int.from_bytes(data[pos + 3:pos + 5], "big")
            width = int.from_bytes(data[pos + 5:pos + 7], "big")
            if not width or not height or width * height > 16_000_000:
                return None
            dimensions = width, height
        elif 0xc0 <= marker <= 0xcf and marker not in (0xc4, 0xc8, 0xcc):
            return None
        pos += length
    return None


def webp_dimensions(data):
    # Only a single, non-animated lossy VP8 image is admitted.
    if (not isinstance(data, bytes) or len(data) < 30 or len(data) > 2 * 1024 * 1024 or
            data[:4] != b"RIFF" or data[8:16] != b"WEBPVP8 " or
            int.from_bytes(data[4:8], "little") + 8 != len(data)):
        return None
    size = int.from_bytes(data[16:20], "little")
    if 20 + size + (size & 1) != len(data) or size < 10 or data[20] & 1 or data[23:26] != b"\x9d\x01\x2a":
        return None
    width = int.from_bytes(data[26:28], "little") & 0x3fff
    height = int.from_bytes(data[28:30], "little") & 0x3fff
    return (width, height) if width and height and width * height <= 16_000_000 else None


def validate_range(value):
    if value is None:
        return None
    match = BYTE_RANGE.fullmatch(value)
    if not match or not any(match.groups()):
        raise ServiceError(416, "invalid_range")
    first, last = (int(part) if part else None for part in match.groups())
    if first is None and (last == 0 or last > MEDIA_LIMIT):
        raise ServiceError(416, "invalid_range")
    if first is not None and last is not None:
        if last < first or last - first + 1 > MEDIA_LIMIT:
            raise ServiceError(416, "invalid_range")
    return value


def validate_content_range(value, size, requested=None):
    match = CONTENT_RANGE.fullmatch(value or "")
    if not match:
        raise upstream_error("invalid_upstream_range")
    first, last = map(int, match.groups()[:2])
    total = match.group(3)
    if last < first or last - first + 1 != size or (total != "*" and int(total) <= last):
        raise upstream_error("invalid_upstream_range")
    if requested:
        requested_first, requested_last = BYTE_RANGE.fullmatch(requested).groups()
        if requested_first is not None and (
            int(requested_first) != first
            or (requested_last is not None and last > int(requested_last))
        ):
            raise upstream_error("invalid_upstream_range")
        if requested_first is None and (
            size > int(requested_last)
            or (total != "*" and (last != int(total) - 1 or first != max(0, int(total) - int(requested_last))))
        ):
            raise upstream_error("invalid_upstream_range")
    return value


def fetch(url, limit, *, byte_range=None, sponsor=False, sprite=False, deadline=None, media_redirects=0):
    """Bounded pinned HTTPS fetch. Only media segments may follow CDN redirects."""
    parsed = checked_url(url, sponsor, sprite)
    deadline = min(time.monotonic() + 25, deadline if deadline is not None else math.inf)
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise upstream_error("upstream_timeout")
    conn = PinnedHttps(parsed.hostname, timeout=min(12, remaining))
    headers = {"User-Agent": USER_AGENT, "Accept-Encoding": "identity"}
    if byte_range:
        headers["Range"] = byte_range
    if sponsor:
        headers["User-Agent"] = "Nuvio-OneTube-Web/0.1"
        headers["Accept"] = "application/json"
    redirect = None
    try:
        target = parsed.path + ("?" + parsed.query if parsed.query else "")
        conn.request("GET", target, headers=headers)
        with conn.getresponse() as response:
            if not sponsor and not sprite and media_redirects > 0 and response.status in (301, 302, 303, 307, 308):
                locations = response.headers.get_all("Location", [])
                if len(locations) != 1 or not VISIBLE_ASCII_URL.fullmatch(locations[0]) or "\\" in locations[0]:
                    raise upstream_error("unapproved_destination")
                redirect = urljoin(url, locations[0])
                # Every CDN hop must independently meet the media allowlist,
                # public IP and TLS hostname checks under the original deadline.
                checked_url(redirect)
                if redirect == url:
                    raise upstream_error("media_unavailable")
            else:
                if sponsor and response.status == 404:
                    return Upstream(404, "", b"")
                if response.status == 416 and byte_range:
                    raise ServiceError(416, "range_unavailable")
                if response.status not in (200, 206):
                    raise upstream_error("sponsorblock_unavailable" if sponsor else "media_unavailable")
                if response.status == 206 and not byte_range:
                    raise upstream_error("unexpected_upstream_range")
                length = response.getheader("Content-Length")
                if length is not None and (
                    not length.isdecimal() or len(length) > 12 or int(length) > limit
                ):
                    raise upstream_error("response_too_large")
                if response.getheader("Content-Encoding", "identity").lower() != "identity":
                    raise upstream_error("unsupported_encoding")
                chunks = bytearray()
                while True:
                    if time.monotonic() > deadline:
                        raise upstream_error("upstream_timeout")
                    chunk = response.read1(min(65536, limit + 1 - len(chunks)))
                    if not chunk:
                        break
                    chunks.extend(chunk)
                    if len(chunks) > limit:
                        raise upstream_error("response_too_large")
                if time.monotonic() > deadline:
                    raise upstream_error("upstream_timeout")
                if length is not None and len(chunks) != int(length):
                    raise upstream_error("incomplete_upstream_response")
                content_range = None
                if response.status == 206:
                    content_range = validate_content_range(
                        response.getheader("Content-Range"), len(chunks), byte_range
                    )
                mime = response.getheader("Content-Type", "application/octet-stream").split(";")[0].lower().strip()
                return Upstream(response.status, mime, bytes(chunks), content_range)
    except ServiceError:
        raise
    except (OSError, ValueError, http.client.HTTPException):
        raise upstream_error("sponsorblock_unavailable" if sponsor else "media_unavailable") from None
    finally:
        conn.close()
    return fetch(redirect, limit, byte_range=byte_range, deadline=deadline, media_redirects=media_redirects-1)


def signed_expiry(url):
    return parsed_expiry(checked_url(url))


def parsed_expiry(parsed):
    values = parse_qs(parsed.query).get("expire", [])
    path_match = re.search(r"/expire/(\d{1,12})(?:/|$)", parsed.path)
    if path_match:
        values.append(path_match.group(1))
    expiries = [int(value) for value in values if re.fullmatch(r"\d{1,12}", value)]
    return min(expiries) if expiries else None


# Attribute lists can contain commas inside quoted CODECS and NAME values.
ATTR = re.compile(r'(?:^|,)([A-Z0-9-]+)=("[^"\r\n]*"|[^,\r\n]*)')
URI_ATTR = re.compile(r'(?<=[:,])URI="([^"\r\n]+)"')


def attributes(line):
    return {key: value.strip('"') for key, value in ATTR.findall(line.partition(":")[2])}


def manifest_lines(body, limit, line_limit):
    if len(body) > limit or body.count(b"\n") > line_limit:
        raise upstream_error("manifest_too_large")
    try:
        lines = body.decode("utf-8").splitlines()
    except UnicodeDecodeError:
        raise upstream_error("invalid_manifest") from None
    if not lines or lines[0] != "#EXTM3U":
        raise upstream_error("invalid_manifest")
    if len(lines) > line_limit or any(len(line) > 16384 for line in lines):
        raise upstream_error("manifest_too_large")
    return lines


def long_manifest_lines(body, deadline=None):
    """Iterate a large VOD manifest without decoding/copying every URL at once."""
    if len(body) > LONG_VOD_MANIFEST_LIMIT or body.count(b"\n") > LONG_VOD_LINE_LIMIT:
        raise upstream_error("manifest_too_large")
    try:
        for index, raw in enumerate(io.BytesIO(body)):
            if index % 256 == 0 and deadline is not None and time.monotonic() >= deadline:
                raise ServiceError(504, "playlist_timeout")
            if len(raw) > 16386 or index >= LONG_VOD_LINE_LIMIT:
                raise upstream_error("manifest_too_large")
            line = raw.rstrip(b"\r\n").decode("utf-8")
            if index == 0 and line != "#EXTM3U":
                raise upstream_error("invalid_manifest")
            yield line
    except UnicodeDecodeError:
        raise upstream_error("invalid_manifest") from None


def media_suffix(parsed):
    suffix = parsed.path.rsplit(".", 1)[-1].lower()
    return suffix if suffix in MEDIA_SUFFIXES else "bin"


def compact_eligible(body):
    if len(body) <= COMPACT_THRESHOLD_BYTES and body.count(b"#EXTINF:") < COMPACT_THRESHOLD_SEGMENTS:
        return False
    return re.search(rb"(?m)^#EXT-X-ENDLIST\r?$", body) is not None


@dataclass(frozen=True)
class Target:
    url: str
    playlist: bool
    history_delivery: bool = False


class TargetBudget:
    """Aggregate limit on retained upstream URLs and handle overhead."""

    def __init__(self, limit=GLOBAL_TARGET_BYTES):
        self.limit = limit
        self.used = 0
        self.lock = threading.Lock()

    def reserve(self, cost):
        with self.lock:
            if self.used + cost > self.limit:
                raise ServiceError(429, "media_target_budget")
            self.used += cost

    def release(self, cost):
        with self.lock:
            self.used -= cost


@dataclass(frozen=True)
class CompactPlaylist:
    body: bytes
    blocks: tuple[bytes, ...]
    count: int
    accounted_bytes: int
    expires_at: float
    auxiliary_targets: tuple[tuple[str, Target], ...]

    def lookup(self, index):
        if not 0 <= index < self.count:
            raise ServiceError(404, "unknown_media")
        block, offset = divmod(index, COMPACT_BLOCK_SIZE)
        try:
            raw = zlib.decompress(self.blocks[block])
            if len(raw) > COMPACT_BLOCK_SIZE * 8193:
                raise ValueError()
            return raw.split(b"\n")[offset].decode("ascii")
        except (IndexError, ValueError, UnicodeDecodeError, zlib.error):
            raise upstream_error("invalid_segment_table") from None


class CompactBuilder:
    """Keep exact validated upstream URLs in small compressed seekable blocks."""

    def __init__(self, session, playlist):
        self.session = session
        self.playlist = playlist
        self.blocks = []
        self.pending = []
        self.count = 0
        self.compressed_bytes = 0
        self.expires_at = math.inf
        self.previous_url = None
        self.previous_handle = None
        self.auxiliary_targets = {}
        self.auxiliary_bytes = 0

    def add(self, base, uri):
        if not uri or "{$" in uri:
            raise upstream_error("invalid_manifest_uri")
        url = uri if uri.startswith("https://") else urljoin(base, uri)
        if url == self.previous_url:
            # HLS implicit byte-range offsets require consecutive uses of the
            # same resource to retain the identical URI.
            return self.previous_handle
        if self.count >= COMPACT_URL_LIMIT:
            raise upstream_error("too_many_media_targets")
        parsed = checked_url(url)
        expiry = parsed_expiry(parsed)
        if expiry is not None:
            self.expires_at = min(self.expires_at, expiry)
        suffix = media_suffix(parsed)
        index = self.count
        self.pending.append(url.encode("ascii"))
        self.count += 1
        if len(self.pending) >= COMPACT_BLOCK_SIZE:
            self.flush()
        # Relative to the original same-origin playlist, with a session HMAC
        # binding the rendition, index and extension. No signed URL leaves RAM.
        stem = self.playlist.removesuffix(".m3u8")
        tag = self.session.segment_tag(stem, index, suffix)
        self.previous_url = url
        self.previous_handle = f"segment/{stem}/{index}-{tag}.{suffix}"
        return self.previous_handle

    def flush(self):
        if not self.pending:
            return
        block = zlib.compress(b"\n".join(self.pending), level=6)
        self.compressed_bytes += len(block) + 128
        if self.compressed_bytes > COMPACT_BYTES_LIMIT:
            raise upstream_error("media_target_budget")
        self.blocks.append(block)
        self.pending.clear()

    def handle(self, base, uri, playlist):
        # URI-bearing attributes, such as EXT-X-MAP, need ordinary handles.
        # Stage them so a rejected compact manifest cannot retain mappings.
        child, target, expiry = self.session.target_for(base, uri, playlist)
        if expiry is not None:
            self.expires_at = min(self.expires_at, expiry)
        if child not in self.auxiliary_targets:
            cost = len(target.url) + TARGET_OVERHEAD
            if len(self.auxiliary_targets) >= TARGET_LIMIT or self.auxiliary_bytes + cost > SESSION_TARGET_BYTES:
                raise upstream_error("media_target_budget")
            self.auxiliary_targets[child] = target
            self.auxiliary_bytes += cost
        return f"{PREFIX}/session/{self.session.key}/{child}"

    def finish(self, body):
        self.flush()
        cost = self.compressed_bytes + len(body) + 512
        if cost > COMPACT_BYTES_LIMIT:
            raise upstream_error("media_target_budget")
        return CompactPlaylist(
            body, tuple(self.blocks), self.count, cost, self.expires_at,
            tuple(self.auxiliary_targets.items()),
        )


class Session:
    def __init__(self, video_id, owner, root, now, budget=None, duration_ms=None, is_live=None, profile=None):
        self.key = secrets.token_hex(16)
        self.cookie = secrets.token_hex(32)
        self.receiver_secret = ""
        self.receiver_deadline = 0
        self.receiver_idle = 0
        self.receiver_master = b""
        self.detached = False
        self.storyboard = None
        self.handle_key = secrets.token_bytes(32)
        self.video_id = video_id
        self.owner = owner
        self.profile = profile
        self.duration_ms = duration_ms if type(duration_ms) is int and duration_ms > 0 else None
        self.expires_at = min(now + SESSION_TTL, signed_expiry(root) or math.inf)
        self.last_used = now
        self.last_media_delivery_at = None
        self.is_live = is_live if type(is_live) is bool else None
        self.long_vod_hint = not is_live and type(duration_ms) is int and duration_ms >= LONG_VOD_HINT_MS
        self.targets = {}
        self.compact_playlists = {}
        self.playlist_locks = {}
        self.budget = budget if budget is not None else TargetBudget()
        self.target_bytes = 0
        self.closed = False
        self.master = b""
        self.lock = threading.Lock()

    @property
    def root_url(self):
        return f"{PREFIX}/session/{self.key}/master.m3u8"

    def target_for(self, base, uri, playlist, history_delivery=False):
        if not uri or "{$" in uri:
            raise upstream_error("invalid_manifest_uri")
        url = urljoin(base, uri)
        checked_url(url)
        expiry = signed_expiry(url)
        target = Target(url, playlist, history_delivery and not playlist)
        suffix = "m3u8" if playlist else media_suffix(urlsplit(url))
        # Stable within a session without maintaining a second reverse map of
        # every signed URL. The per-session key also isolates distinct sessions.
        kind = "playlist:" if playlist else "segment:" if target.history_delivery else "media:"
        digest = hmac.new(self.handle_key, (kind + url).encode(), hashlib.sha256).hexdigest()[:32]
        child = f"{digest}.{suffix}"
        return child, target, expiry

    def handle(self, base, uri, playlist, history_delivery=False):
        child, target, expiry = self.target_for(base, uri, playlist, history_delivery)
        with self.lock:
            if self.closed:
                raise ServiceError(410, "session_expired")
            if expiry is not None:
                self.expires_at = min(self.expires_at, expiry)
            known = self.targets.get(child)
            if known is None:
                if len(self.targets) >= TARGET_LIMIT:
                    raise upstream_error("too_many_media_targets")
                cost = len(target.url) + TARGET_OVERHEAD
                if self.target_bytes + cost > SESSION_TARGET_BYTES:
                    raise upstream_error("media_target_budget")
                self.budget.reserve(cost)
                self.targets[child] = target
                if playlist:
                    self.playlist_locks[child] = threading.Lock()
                self.target_bytes += cost
            elif known != target:
                raise upstream_error("media_target_collision")
        return f"{PREFIX}/session/{self.key}/{child}"

    def get(self, child):
        with self.lock:
            return self.targets.get(child)

    def get_master(self):
        with self.lock:
            if self.closed:
                raise ServiceError(410, "session_expired")
            return self.master

    def record_delivery(self, now):
        with self.lock:
            if not self.closed and self.expires_at > now:
                self.last_media_delivery_at = now
                self.last_used = now

    def history_proof(self, owner, profile, video_id, now):
        with self.lock:
            delivered = self.last_media_delivery_at
            if (
                self.closed or self.detached or self.expires_at <= now or self.last_used + SESSION_IDLE <= now
                or self.owner != owner or self.profile != profile or self.video_id != video_id
                or self.duration_ms is None or self.is_live is None
                or delivered is None or delivered > now or delivered + HISTORY_PROOF_FRESH_SECONDS <= now
            ):
                raise ServiceError(404, "proof_unavailable")
            return {
                "userId": owner[0], "profile": profile, "profileUuid": owner[1],
                "mediaSessionId": self.key, "videoId": self.video_id,
                "durationMs": self.duration_ms, "expiresAt": int(self.expires_at * 1000),
                "lastMediaDeliveryAt": int(delivered * 1000), "active": True, "live": self.is_live,
            }

    def segment_tag(self, stem, index, suffix):
        payload = f"segment:{stem}:{index}:{suffix}".encode("ascii")
        return hmac.new(self.handle_key, payload, hashlib.sha256).hexdigest()[:24]

    def playlist_lock(self, child):
        with self.lock:
            if self.closed:
                raise ServiceError(410, "session_expired")
            return self.playlist_locks.get(child)

    def compact(self, child):
        with self.lock:
            if self.closed:
                raise ServiceError(410, "session_expired")
            return self.compact_playlists.get(child)

    def install_compact(self, child, table):
        with self.lock:
            if self.closed:
                raise ServiceError(410, "session_expired")
            existing = self.compact_playlists.get(child)
            if existing is not None:
                return existing
            new_targets = []
            cost = table.accounted_bytes
            for target_key, target in table.auxiliary_targets:
                known = self.targets.get(target_key)
                if known is None:
                    new_targets.append((target_key, target))
                    cost += len(target.url) + TARGET_OVERHEAD
                elif known != target:
                    raise upstream_error("media_target_collision")
            if len(self.targets) + len(new_targets) > TARGET_LIMIT or self.target_bytes + cost > SESSION_TARGET_BYTES:
                raise upstream_error("media_target_budget")
            self.budget.reserve(cost)
            self.target_bytes += cost
            for target_key, target in new_targets:
                self.targets[target_key] = target
                if target.playlist:
                    self.playlist_locks[target_key] = threading.Lock()
            self.expires_at = min(self.expires_at, table.expires_at)
            self.compact_playlists[child] = table
            return table

    def close(self):
        with self.lock:
            self.closed = True
            self.targets.clear()
            self.compact_playlists.clear()
            self.playlist_locks.clear()
            self.master = b""
            self.receiver_master = b""
            self.budget.release(self.target_bytes)
            self.target_bytes = 0


def rewrite_uri_tag(line, base, session, playlist):
    uri_attributes = re.findall(r"(?:^|[:,])([A-Z0-9-]*URI)=", line)
    if len(URI_ATTR.findall(line)) != 1 or uri_attributes != ["URI"] or "URI" not in attributes(line):
        raise upstream_error("invalid_manifest_uri")
    result = URI_ATTR.sub(
        lambda match: 'URI="' + session.handle(base, match.group(1), playlist) + '"', line
    )
    ensure_no_external_links(result)
    return result


def ensure_no_external_links(line):
    if re.search(r"(?:https?://|//[^/\s]|\{\$)", line, re.IGNORECASE):
        raise upstream_error("unsupported_manifest_link")


def validate_no_uri_attribute(line):
    if "URI=" in line.upper():
        raise upstream_error("unsupported_manifest_link")
    ensure_no_external_links(line)


def allowed_manifest_uri(base, uri):
    try:
        checked_url(urljoin(base, uri))
        return bool(uri) and "{$" not in uri
    except (ServiceError, ValueError, TypeError):
        return False


def remove_attribute(line, name):
    prefix, _, values = line.partition(":")
    kept = [f"{key}={value}" for key, value in ATTR.findall(values) if key != name]
    return prefix + ":" + ",".join(kept)


def build_master(body, source, session):
    lines = manifest_lines(body, MASTER_MANIFEST_LIMIT, MASTER_LINE_LIMIT)
    if any(line.startswith(("#EXT-X-DEFINE", "#EXT-X-SESSION-KEY")) for line in lines):
        raise upstream_error("unsupported_manifest")
    media = []
    variants = []
    header = ["#EXTM3U"]
    for index, line in enumerate(lines):
        if line.startswith(("#EXT-X-VERSION:", "#EXT-X-INDEPENDENT-SEGMENTS")):
            validate_no_uri_attribute(line)
            header.append(line)
        elif line.startswith("#EXT-X-MEDIA:"):
            attrs = attributes(line)
            if "URI" not in attrs or allowed_manifest_uri(source, attrs["URI"]):
                media.append((line, attrs))
        elif line.startswith("#EXT-X-STREAM-INF:"):
            if index + 1 == len(lines) or lines[index + 1].startswith("#"):
                raise upstream_error("invalid_manifest")
            attrs = attributes(line)
            codecs = attrs.get("CODECS", "")
            resolution = re.fullmatch(r"\d+x(\d+)", attrs.get("RESOLUTION", ""))
            if ("avc1" in codecs or "avc3" in codecs) and resolution:
                # Keep the ordinary browser-compatible variants, with an AAC
                # rendition or a combined audio/video stream.
                if "mp4a" in codecs or "AUDIO" in attrs:
                    variants.append((line, lines[index + 1], attrs))
    if not variants or len(variants) > 32:
        raise upstream_error("no_browser_hls")
    supported_groups = {
        (attrs.get("TYPE"), attrs.get("GROUP-ID"))
        for _, attrs in media if attrs.get("URI")
    }
    selected = []
    used_groups = set()
    for line, uri, attrs in variants:
        if not allowed_manifest_uri(source, uri.strip()):
            continue
        audio = attrs.get("AUDIO")
        if audio and ("AUDIO", audio) not in supported_groups:
            # An in-band group has no URI, and the video includes AAC.
            if not any(
                entry.get("TYPE") == "AUDIO" and entry.get("GROUP-ID") == audio
                and "URI" not in entry for _, entry in media
            ) or "mp4a" not in attrs.get("CODECS", ""):
                continue
        subtitle = attrs.get("SUBTITLES")
        if subtitle and ("SUBTITLES", subtitle) not in supported_groups:
            # A caption service outside the media allowlist cannot be proxied,
            # but its absence must not prevent compatible video and audio.
            line = remove_attribute(line, "SUBTITLES")
            subtitle = None
        if audio:
            used_groups.add(("AUDIO", audio))
        if subtitle:
            used_groups.add(("SUBTITLES", subtitle))
        closed_captions = attrs.get("CLOSED-CAPTIONS")
        if closed_captions and closed_captions != "NONE":
            used_groups.add(("CLOSED-CAPTIONS", closed_captions))
        validate_no_uri_attribute(line)
        selected.append((line, session.handle(source, uri.strip(), True)))
    if not selected:
        raise upstream_error("no_browser_hls")
    for line, attrs in media:
        if (attrs.get("TYPE"), attrs.get("GROUP-ID")) not in used_groups:
            continue
        if "URI" in attrs:
            header.append(rewrite_uri_tag(line, source, session, True))
        else:
            validate_no_uri_attribute(line)
            header.append(line)
    for line, uri in selected:
        header.extend((line, uri))
    return ("\n".join(header) + "\n").encode()


def cast_master(master, relay=False):
    """Select a stable AVC/AAC rendition and its matching default audio."""
    lines = master.decode().splitlines()
    variants = []
    audio_rows = []
    for index, line in enumerate(lines):
        if line.startswith("#EXT-X-STREAM-INF:") and index + 1 < len(lines):
            attrs = attributes(line)
            size = re.fullmatch(r"\d+x(\d+)", attrs.get("RESOLUTION", ""))
            if size:
                height = int(size.group(1))
                try: rate = float(attrs.get("FRAME-RATE", "30"))
                except ValueError: rate = 30
                variants.append((height, rate, line, lines[index+1], attrs))
        elif line.startswith("#EXT-X-MEDIA:"):
            audio_rows.append((line, attributes(line)))
    if not variants:
        raise upstream_error("no_browser_hls")
    _, _, line, uri, attrs = min(variants, key=lambda item: (item[0]>720, not relay and item[1]>30, "mp4a.40.2" not in item[4].get("CODECS", ""), abs(720-item[0])))
    group = attrs.get("AUDIO")
    matching = [(row, values) for row, values in audio_rows if values.get("TYPE")=="AUDIO" and values.get("GROUP-ID")==group]
    audio = next((item for item in matching if item[1].get("DEFAULT")=="YES"), matching[0] if matching else None)
    output = [row for row in lines if row=="#EXTM3U" or row.startswith(("#EXT-X-VERSION:", "#EXT-X-INDEPENDENT-SEGMENTS"))]
    if audio:
        output.append(audio[0])
    for name, kind in (("SUBTITLES", "SUBTITLES"), ("CLOSED-CAPTIONS", "CLOSED-CAPTIONS")):
        output.extend(row for row, values in audio_rows if values.get("TYPE")==kind and values.get("GROUP-ID")==attrs.get(name))
    output.extend((line, uri))
    return ("\n".join(output)+"\n").encode(), uri, audio[1].get("URI") if audio else None


def packed_audio_format(data):
    # YouTube sometimes labels ID3-timestamped packed AAC as a .ts resource.
    # Inspect the elementary-stream header after the ID3 tag, if present.
    offset = 0
    if data[:3]==b"ID3" and len(data)>=10:
        offset = 10
        for index, value in enumerate(data[6:10]):
            offset += (value & 127) << (7*(3-index))
        if data[5] & 0x10:
            offset += 10
    if len(data)>offset+1 and data[offset]==0xff and data[offset+1]&0xf6==0xf0:
        return "aac"
    return "ts"


def rewrite_media_lines(lines, source, session, segment_handle):
    output = []
    uri_tags = {
        "#EXT-X-MAP": False, "#EXT-X-PART": False,
        "#EXT-X-PRELOAD-HINT": False, "#EXT-X-RENDITION-REPORT": True,
    }
    for line in lines:
        if not line:
            continue
        if not line.startswith("#"):
            output.append(segment_handle(source, line.strip()))
            continue
        tag = line.partition(":")[0]
        if tag in ("#EXT-X-DEFINE", "#EXT-X-SESSION-KEY", "#EXT-X-STREAM-INF", "#EXT-X-MEDIA"):
            raise upstream_error("unsupported_manifest")
        if tag == "#EXT-X-KEY" and attributes(line).get("METHOD") != "NONE":
            raise upstream_error("unsupported_encrypted_media")
        if tag in uri_tags:
            output.append(rewrite_uri_tag(line, source, session, uri_tags[tag]))
        elif tag == "#EXTINF":
            # Segment titles are unused and could contain upstream URLs.
            duration = line.partition(",")[0]
            if not re.fullmatch(r"#EXTINF:\d+(?:\.\d+)?", duration):
                raise upstream_error("invalid_manifest")
            output.append(duration + ",")
        elif line.startswith("#EXT"):
            validate_no_uri_attribute(line)
            output.append(line)
        # Ordinary comments are not needed and can contain signed URLs.
    rewritten = ("\n".join(output) + "\n").encode()
    if len(rewritten) > MEDIA_MANIFEST_LIMIT:
        raise upstream_error("manifest_too_large")
    return rewritten


def rewrite_media(body, source, session):
    lines = manifest_lines(body, MEDIA_MANIFEST_LIMIT, MEDIA_LINE_LIMIT)
    return rewrite_media_lines(
        lines, source, session, lambda base, uri: session.handle(base, uri, False, history_delivery=True)
    )


def rewrite_compact_media(body, source, session, child, deadline=None):
    if re.search(rb"(?m)^#EXT-X-ENDLIST\r?$", body) is None:
        raise upstream_error("unsupported_manifest")
    builder = CompactBuilder(session, child)
    rewritten = rewrite_media_lines(long_manifest_lines(body, deadline), source, builder, builder.add)
    if builder.count == 0:
        raise upstream_error("invalid_manifest")
    return builder.finish(rewritten)


def extractor_environment():
    safe_environment = {
        key: value for key, value in os.environ.items()
        if key.upper() in {
            "PATH", "SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "TEMP", "TMP", "TMPDIR",
            "LANG", "LC_ALL", "LC_CTYPE", "PATHEXT", "COMSPEC",
            "APPDATA", "LOCALAPPDATA", "USERPROFILE", "HOME", "PROGRAMFILES",
        }
    }
    safe_environment["YTDLP_NO_PLUGINS"] = "1"
    return safe_environment


def resolve_video(video_id, timeout=40):
    script = Path(__file__).with_name("resolve.py")
    try:
        result = subprocess.run(
            [sys.executable, "-I", str(script), video_id],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=min(40, timeout),
            env=extractor_environment(), check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if result.returncode or len(result.stdout) > 40000:
            raise upstream_error("no_browser_hls")
        data = json.loads(result.stdout)
        if not isinstance(data.get("masters"), list) or not 1 <= len(data["masters"]) <= 4:
            raise upstream_error("no_browser_hls")
        return data
    except subprocess.TimeoutExpired:
        raise ServiceError(504, "resolver_timeout") from None
    except (OSError, ValueError, TypeError, AttributeError):
        raise upstream_error("no_browser_hls") from None


def parse_segments(data, video_id):
    if not isinstance(data, list):
        raise upstream_error("invalid_sponsorblock_response")
    result = []
    for entry in data:
        if not isinstance(entry, dict) or entry.get("videoID") != video_id:
            continue
        records = entry.get("segments", [])
        if not isinstance(records, list):
            raise upstream_error("invalid_sponsorblock_response")
        for record in records:
            if not isinstance(record, dict) or record.get("actionType") != "skip":
                continue
            category, times = record.get("category"), record.get("segment")
            if not isinstance(category, str) or category not in SPONSOR_CATEGORIES:
                continue
            if not isinstance(times, list) or len(times) != 2 or not all(
                isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
                and 0 <= value <= 7 * 24 * 3600 for value in times
            ):
                continue
            start, end = (round(value * 1000) for value in times)
            if end <= start:
                continue
            duration = record.get("videoDuration")
            segment = {"startMs": start, "endMs": end, "category": category}
            if isinstance(duration, (float, int)) and not isinstance(duration, bool) and 0 < duration <= 7 * 24 * 3600:
                segment["videoDurationMs"] = round(duration * 1000)
            result.append(segment)
            if len(result) >= 512:
                break
        if len(result) >= 512:
            break
    return sorted(result, key=lambda segment: (segment["startMs"], segment["endMs"]))


class MediaService:
    def __init__(
        self, resolver=resolve_video, fetcher=fetch, clock=time.time,
        owner_verifier=verify_home_owner, internal_key=None,
    ):
        self.resolver = resolver
        self.fetcher = fetcher
        self.clock = clock
        self.owner_verifier = owner_verifier
        self.internal_key = internal_key
        self.sessions = {}
        self.segment_cache = OrderedDict()
        self.resolver_attempts = deque()
        self.segment_attempts = deque()
        self.target_budget = TargetBudget()
        self.lock = threading.Lock()
        self.resolvers = threading.BoundedSemaphore(2)
        self.segment_requests = threading.BoundedSemaphore(4)
        self.playlist_requests = threading.BoundedSemaphore(2)
        self.sprite_requests = threading.BoundedSemaphore(2)

    def prune(self, now):
        for key, session in list(self.sessions.items()):
            detached_expired = session.detached and (
                not session.receiver_secret or now >= min(session.receiver_deadline, session.receiver_idle))
            if session.expires_at <= now or detached_expired or (not session.detached and session.last_used + SESSION_IDLE <= now):
                session.close()
                del self.sessions[key]

    def open(self, video_id, owner, deadline=None, profile=None):
        if not self.resolvers.acquire(blocking=False):
            raise ServiceError(429, "resolver_busy")
        try:
            deadline = min(time.monotonic() + OPEN_SECONDS, deadline if deadline is not None else math.inf)
            now = self.clock()
            with self.lock:
                self.prune(now)
                if len(self.sessions) >= SESSION_LIMIT or sum(
                    session.owner == owner for session in self.sessions.values()
                ) >= PROFILE_SESSION_LIMIT:
                    raise ServiceError(429, "session_limit")
                while self.resolver_attempts and self.resolver_attempts[0] <= now - 60:
                    self.resolver_attempts.popleft()
                if len(self.resolver_attempts) >= 16:
                    raise ServiceError(429, "resolver_rate_limit")
                self.resolver_attempts.append(now)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ServiceError(504, "resolver_timeout")
            info = self.resolver(video_id, timeout=min(40, remaining))
            session = None
            for source in info["masters"]:
                if time.monotonic() >= deadline:
                    raise ServiceError(504, "resolver_timeout")
                candidate = None
                try:
                    checked_url(source)
                    upstream = self.fetcher(source, MASTER_MANIFEST_LIMIT, deadline=deadline)
                    candidate = Session(
                        video_id, owner, source, self.clock(), self.target_budget,
                        duration_ms=info.get("durationMs"), is_live=info.get("isLive"), profile=profile,
                    )
                    candidate.master = build_master(upstream.body, source, candidate)
                    if candidate.expires_at <= self.clock() + 5:
                        raise upstream_error("media_expired")
                    if time.monotonic() >= deadline:
                        raise ServiceError(504, "resolver_timeout")
                    session = candidate
                    break
                except ServiceError as error:
                    if candidate is not None:
                        candidate.close()
                    if error.status in (429, 504):
                        raise
                    continue
            if session is None:
                if time.monotonic() >= deadline:
                    raise ServiceError(504, "resolver_timeout")
                raise upstream_error("no_browser_hls")
            response = {"url": session.root_url, "expiresAt": int(session.expires_at * 1000)}
            if session.duration_ms is not None:
                response["durationMs"] = session.duration_ms
            chapters = validated_chapters(info.get("chapters"), session.duration_ms, session.is_live)
            if chapters:
                response["chapters"] = chapters
            sprite = checked_descriptor(info.get("storyboard"), video_id, session.duration_ms, session.is_live)
            if sprite:
                session.storyboard = sprite
                response["storyboard"] = {k: sprite[k] for k in ("width", "height", "rows", "columns", "fps", "frames", "sheets")}
            channel_id = info.get("channelId")
            if isinstance(channel_id, str) and re.fullmatch(r"UC[A-Za-z0-9_-]{22}", channel_id):
                response["channelId"] = channel_id
            with self.lock:
                now = self.clock()
                self.prune(now)
                if len(self.sessions) >= SESSION_LIMIT or sum(
                    other.owner == owner for other in self.sessions.values()
                ) >= PROFILE_SESSION_LIMIT:
                    session.close()
                    raise ServiceError(429, "session_limit")
                self.sessions[session.key] = session
            return response, session
        finally:
            self.resolvers.release()

    def close(self, key, video_id, owner):
        with self.lock:
            self.prune(self.clock())
            session = self.sessions.get(key)
            if session is not None:
                if session.owner != owner or session.video_id != video_id:
                    raise ServiceError(403, "profile_unverified")
                now = self.clock()
                if session.receiver_secret and now < min(session.receiver_deadline, session.receiver_idle):
                    session.detached = True
                else:
                    session.close()
                    del self.sessions[key]

    def session_for(self, key, cookie):
        with self.lock:
            now = self.clock()
            self.prune(now)
            session = self.sessions.get(key)
            if session is None:
                raise ServiceError(410, "session_expired")
            if session.detached or not cookie or not secrets.compare_digest(session.cookie, cookie):
                raise ServiceError(403, "media_access_denied")
            session.last_used = now
            return session

    def sprite(self, key, index_text, cookie):
        with self.lock:
            now = self.clock()
            self.prune(now)
            session = self.sessions.get(key)
            if not session or session.detached or not cookie or not secrets.compare_digest(session.cookie, cookie):
                raise ServiceError(403, "media_access_denied")
            data = session.storyboard
            index = int(index_text)
            if not data or str(index) != index_text or index >= data["sheets"]:
                raise ServiceError(404, "not_found")
            url = f"https://i.ytimg.com/sb/{session.video_id}/{data['level']}/M{index}.jpg?{data['query']}"
        if not self.sprite_requests.acquire(blocking=False):
            raise ServiceError(429, "sprite_busy")
        try:
            response = self.fetcher(url, 2 * 1024 * 1024, sprite=True)
            dimensions = jpeg_dimensions(response.body) if response.content_type == "image/jpeg" else webp_dimensions(response.body) if response.content_type == "image/webp" else None
            if response.status != 200 or dimensions != (data["width"] * data["columns"], data["height"] * data["rows"]):
                raise upstream_error("invalid_sprite")
            with self.lock:
                now = self.clock()
                self.prune(now)
                if self.sessions.get(key) is not session or session.detached or not secrets.compare_digest(session.cookie, cookie):
                    raise ServiceError(410, "session_expired")
            return response
        finally:
            self.sprite_requests.release()

    def receiver_grant(self, key, video_id, owner, relay=False):
        with self.lock:
            now = self.clock()
            self.prune(now)
            session = self.sessions.get(key)
            if not session or session.detached or session.owner != owner or session.video_id != video_id:
                raise ServiceError(403, "profile_unverified")
        master, video, audio = cast_master(session.get_master(), relay=relay and session.is_live is not True)
        video_playlist = self.receiver_source(session, video).body
        video_format = "fmp4" if b"#EXT-X-MAP:" in video_playlist else "mpeg2_ts"
        audio_format = "fmp4" if video_format=="fmp4" else "ts"
        if audio:
            audio_playlist = self.receiver_source(session, audio).body
            if b"#EXT-X-MAP:" in audio_playlist:
                audio_format = "fmp4"
            else:
                first = next((line for line in audio_playlist.decode().splitlines() if line and not line.startswith("#")), None)
                if not first:
                    raise upstream_error("no_browser_hls")
                audio_format = packed_audio_format(self.receiver_source(session, first).body[:8192])
        with self.lock:
            now = self.clock()
            self.prune(now)
            if self.sessions.get(key) is not session or session.detached:
                raise ServiceError(410, "session_expired")
            session.receiver_master = master
            session.receiver_secret = secrets.token_hex(32)
            session.receiver_deadline = min(session.expires_at, now + SESSION_TTL)
            session.receiver_idle = now + 120
            return {"url":f"{PREFIX}/receiver/{key}/{session.receiver_secret}/master.m3u8", "videoFormat":video_format, "audioFormat":audio_format, "live":session.is_live is True}

    def receiver_url(self, key, video_id, owner):
        return self.receiver_grant(key, video_id, owner)["url"]

    def receiver_source(self, session, original, byte_range=None):
        if original.startswith(f"{PREFIX}/session/{session.key}/"):
            compact = COMPACT_SEGMENT_PATH.fullmatch(original)
            path = SESSION_PATH.fullmatch(original)
            if compact:
                return self.compact_segment_for(session, *compact.groups()[1:], byte_range)
            if path:
                return self.media_for(session, path.group(2), byte_range)
        raise ServiceError(404, "not_found")

    def receiver_media(self, key, secret, child, byte_range):
        with self.lock:
            now = self.clock()
            self.prune(now)
            session = self.sessions.get(key)
            if not session or not session.receiver_secret or not secrets.compare_digest(session.receiver_secret, secret) or now >= min(session.receiver_deadline, session.receiver_idle):
                raise ServiceError(403, "media_access_denied")
            master = session.receiver_master
        response = Upstream(200, MIME_HLS, master) if child=="master.m3u8" else self.receiver_source(session, f"{PREFIX}/session/{key}/{child}", byte_range)
        if response.content_type == MIME_HLS:
            receiver = f"{PREFIX}/receiver/{key}/{secret}/"
            response = Upstream(response.status, response.content_type, response.body.replace(f"{PREFIX}/session/{key}/".encode(), receiver.encode()), response.content_range, response.history_delivery)
        elif response.status == 200 and response.content_type in ("video/mp2t", "audio/mp2t") and packed_audio_format(response.body[:8192]) == "aac":
            response = Upstream(response.status, "audio/aac", response.body, response.content_range, response.history_delivery)
        with self.lock:
            now = self.clock()
            self.prune(now)
            if (self.sessions.get(key) is not session or not session.receiver_secret or
                    not secrets.compare_digest(session.receiver_secret, secret) or
                    now >= min(session.receiver_deadline, session.receiver_idle)):
                raise ServiceError(403, "media_access_denied")
            session.receiver_idle = now + 300
            session.last_used = now
        return response

    def release_receiver_grant(self, path):
        match = RECEIVER_PATH.fullmatch(path) if isinstance(path, str) else None
        if not match or match.group(3) != "master.m3u8":
            raise ServiceError(400, "invalid_session")
        key, secret, _ = match.groups()
        with self.lock:
            session = self.sessions.get(key)
            if not session or not session.receiver_secret:
                return
            if not secrets.compare_digest(session.receiver_secret, secret):
                raise ServiceError(403, "media_access_denied")
            session.receiver_secret = ""
            session.receiver_master = b""
            session.receiver_deadline = session.receiver_idle = 0
            if session.detached:
                session.close()
                del self.sessions[key]

    def record_media_delivery(self, key):
        with self.lock:
            now = self.clock()
            self.prune(now)
            session = self.sessions.get(key)
            if session is not None:
                session.record_delivery(now)

    def history_proof(self, key, owner, profile, video_id):
        with self.lock:
            now = self.clock()
            self.prune(now)
            session = self.sessions.get(key)
            if session is None:
                raise ServiceError(404, "proof_unavailable")
            return session.history_proof(owner, profile, video_id, now)

    def media(self, key, child, cookie, byte_range=None):
        session = self.session_for(key, cookie)
        return self.media_for(session, child, byte_range)

    def media_for(self, session, child, byte_range=None):
        if child == "master.m3u8":
            return Upstream(200, MIME_HLS, session.get_master())
        target = session.get(child)
        if target is None:
            raise ServiceError(404, "unknown_media")
        if target.playlist:
            return self.playlist(session, child, target)
        return self.segment_response(target.url, child.rsplit(".", 1)[-1], byte_range, target.history_delivery)

    def playlist(self, session, child, target):
        deadline = time.monotonic() + PLAYLIST_SECONDS
        cached = session.compact(child)
        if cached is not None:
            return Upstream(200, MIME_HLS, cached.body)
        lock = session.playlist_lock(child)
        if lock is None or not lock.acquire(timeout=25):
            raise ServiceError(503, "playlist_busy")
        try:
            cached = session.compact(child)
            if cached is not None:
                return Upstream(200, MIME_HLS, cached.body)
            if session.long_vod_hint:
                return self.long_playlist(session, child, target, deadline)
            try:
                upstream = self.fetcher(target.url, MEDIA_MANIFEST_LIMIT, deadline=deadline)
                if len(upstream.body) > MEDIA_MANIFEST_LIMIT:
                    raise upstream_error("response_too_large")
            except ServiceError as error:
                if session.is_live or error.code != "response_too_large":
                    raise
                # Unknown and unexpectedly large VODs may escalate only
                # through the separate long-playlist concurrency budget.
                return self.long_playlist(session, child, target, deadline)
            if not session.is_live and compact_eligible(upstream.body):
                return self.long_playlist(session, child, target, deadline, upstream.body)
            body = rewrite_media(upstream.body, target.url, session)
            if time.monotonic() >= deadline:
                raise ServiceError(504, "playlist_timeout")
            return Upstream(200, MIME_HLS, body)
        finally:
            lock.release()

    def long_playlist(self, session, child, target, deadline, body=None):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ServiceError(504, "playlist_timeout")
        if not self.playlist_requests.acquire(timeout=min(2, remaining)):
            raise ServiceError(503, "playlist_busy")
        try:
            # At most two large responses can be held and rewritten at once.
            # Short or live playlists use their independent eight-MiB path.
            if body is None:
                body = self.fetcher(target.url, LONG_VOD_MANIFEST_LIMIT, deadline=deadline).body
            if compact_eligible(body):
                table = rewrite_compact_media(body, target.url, session, child, deadline)
                if time.monotonic() >= deadline:
                    raise ServiceError(504, "playlist_timeout")
                return Upstream(200, MIME_HLS, session.install_compact(child, table).body)
            rewritten = rewrite_media(body, target.url, session)
            if time.monotonic() >= deadline:
                raise ServiceError(504, "playlist_timeout")
            return Upstream(200, MIME_HLS, rewritten)
        finally:
            self.playlist_requests.release()

    def compact_segment(self, key, stem, index_text, tag, suffix, cookie, byte_range=None):
        session = self.session_for(key, cookie)
        return self.compact_segment_for(session, stem, index_text, tag, suffix, byte_range)

    def compact_segment_for(self, session, stem, index_text, tag, suffix, byte_range=None):
        index = int(index_text)
        if str(index) != index_text or not secrets.compare_digest(session.segment_tag(stem, index, suffix), tag):
            raise ServiceError(404, "unknown_media")
        table = session.compact(stem + ".m3u8")
        if table is None:
            raise ServiceError(404, "unknown_media")
        url = table.lookup(index)
        if media_suffix(checked_url(url)) != suffix:
            raise ServiceError(404, "unknown_media")
        return self.segment_response(url, suffix, byte_range, history_delivery=True)

    def segment_response(self, url, suffix, byte_range, history_delivery=False):
        upstream = self.fetcher(url, MEDIA_LIMIT, byte_range=validate_range(byte_range), media_redirects=2)
        if not upstream.body or upstream.content_type not in MEDIA_TYPES:
            raise upstream_error("unsupported_media_type")
        content_type = upstream.content_type
        if content_type in ("application/octet-stream", "binary/octet-stream"):
            content_type = MEDIA_SUFFIXES.get(suffix, content_type)
        delivery = history_delivery and content_type.startswith(("audio/", "video/")) and upstream.status in (200, 206)
        return Upstream(upstream.status, content_type, upstream.body, upstream.content_range, delivery)

    def segments(self, video_id):
        with self.lock:
            now = self.clock()
            entry = self.segment_cache.get(video_id)
            if entry and entry[0] > now:
                self.segment_cache.move_to_end(video_id)
                return entry[1]
            while self.segment_attempts and self.segment_attempts[0] <= now - 60:
                self.segment_attempts.popleft()
            if len(self.segment_attempts) >= 120:
                raise ServiceError(429, "sponsorblock_rate_limit")
            if not self.segment_requests.acquire(blocking=False):
                raise ServiceError(429, "sponsorblock_busy")
            self.segment_attempts.append(now)
        try:
            prefix = hashlib.sha256(video_id.encode()).hexdigest()[:4]
            query = urlencode({"categories": json.dumps(sorted(SPONSOR_CATEGORIES)), "actionType": "skip"})
            response = self.fetcher(
                "https://sponsor.ajay.app/api/skipSegments/" + prefix + "?" + query,
                JSON_LIMIT, sponsor=True,
            )
            try:
                segments = [] if response.status == 404 else parse_segments(json.loads(response.body), video_id)
            except (ValueError, TypeError, OverflowError):
                raise upstream_error("invalid_sponsorblock_response") from None
            with self.lock:
                self.segment_cache[video_id] = (self.clock() + 300, segments)
                self.segment_cache.move_to_end(video_id)
                while len(self.segment_cache) > 256:
                    self.segment_cache.popitem(last=False)
            return segments
        finally:
            self.segment_requests.release()


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        # Neither access lines (capabilities) nor error text contain useful
        # diagnostics for this private service.
        pass

    def reply(self, response, cookie=None):
        self.send_response(response.status)
        self.send_header("Content-Type", response.content_type)
        self.send_header("Content-Length", str(len(response.body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        if response.status in (429, 503):
            self.send_header("Retry-After", "5")
        if cookie:
            self.send_header("Set-Cookie", cookie)
        if response.content_range:
            self.send_header("Content-Range", response.content_range)
        self.end_headers()
        deadline = time.monotonic() + 15
        timeout = self.connection.gettimeout()
        try:
            body = memoryview(response.body)
            for offset in range(0, len(body), 65536):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError()
                self.connection.settimeout(min(remaining, timeout or remaining))
                self.wfile.write(body[offset:offset + 65536])
        finally:
            self.connection.settimeout(timeout)

    def reply_json(self, status, data, cookie=None):
        self.reply(Upstream(status, "application/json", json.dumps(data).encode()), cookie)

    def json_body(self, max_size=4096):
        lengths = self.headers.get_all("Content-Length", [])
        if (
            len(lengths) != 1 or not lengths[0].isdecimal() or len(lengths[0]) > max(5, len(str(max_size)))
            or self.headers.get("Transfer-Encoding")
            or self.headers.get_content_type() != "application/json"
        ):
            raise ServiceError(400, "invalid_body")
        size = int(lengths[0])
        if not 1 <= size <= max_size:
            raise ServiceError(413, "body_too_large")
        try:
            body = self.rfile.read(size)
            if len(body) != size:
                raise ValueError()
            data = json.loads(body)
            if not isinstance(data, dict):
                raise ValueError()
            return data
        except (ValueError, TypeError):
            raise ServiceError(400, "invalid_body") from None

    def input(self):
        if self.headers.get("Sec-Fetch-Site") == "cross-site":
            raise ServiceError(403, "cross_site_request")
        data = self.json_body()
        try:
            video, guest = data["videoId"], data["guest"]
            profile, profile_uuid = data["profile"], data["profileUuid"]
            if (
                not isinstance(video, str) or not VIDEO_ID.fullmatch(video)
                or not isinstance(guest, str) or not GUEST_ID.fullmatch(guest)
                or type(profile) is not int or not 1 <= profile <= 6
            ):
                raise ValueError()
            return video, profile, canonical_uuid(profile_uuid), data.get("sessionId"), data.get("relay") is True
        except (ValueError, KeyError, TypeError):
            raise ServiceError(400, "invalid_video_or_guest") from None

    def do_POST(self):
        self.dispatch(self.post)

    def post(self):
        if self.path == HISTORY_PROOF_PATH:
            self.history_proof_post()
            return
        if self.path == "/internal/onetube/receiver-release":
            self.server.service.release_receiver_grant(self.json_body().get("grant"))
            self.reply_json(200,{"released":True})
            return
        if self.path not in (PREFIX + "/open", PREFIX + "/segments", PREFIX + "/close", PREFIX + "/receiver"):
            raise ServiceError(404, "not_found")
        deadline = time.monotonic() + OPEN_SECONDS
        video_id, profile, profile_uuid, session_id, relay = self.input()
        owner = self.server.service.owner_verifier(
            self.headers.get("Authorization"), self.headers.get("apikey"), profile, profile_uuid
        )
        if self.path.endswith("/open"):
            secure = (
                self.headers.get("X-Forwarded-Proto") == "https"
                or os.environ.get("ONETUBE_MEDIA_SECURE_COOKIE") == "1"
            )
            origin = self.headers.get("Origin")
            if origin and not secure:
                parsed = urlsplit(origin)
                if parsed.scheme != "http" or parsed.hostname not in ("localhost", "127.0.0.1", "::1"):
                    raise ServiceError(403, "https_required")
            response, session = self.server.service.open(video_id, owner, deadline=deadline, profile=profile)
            max_age = max(1, int(session.expires_at - self.server.service.clock()))
            cookie = (
                f"{COOKIE_NAME}={session.cookie}; Path={PREFIX}/session/{session.key}/; "
                f"Max-Age={max_age}; HttpOnly; SameSite=Strict"
                + ("; Secure" if secure else "")
            )
            self.reply_json(200, response, cookie)
        elif self.path.endswith("/receiver"):
            if not isinstance(session_id, str) or not re.fullmatch(r"[a-f0-9]{32}", session_id):
                raise ServiceError(400, "invalid_session")
            self.reply_json(200, self.server.service.receiver_grant(session_id, video_id, owner, relay=relay))
        elif self.path.endswith("/close"):
            if not isinstance(session_id, str) or not re.fullmatch(r"[a-f0-9]{32}", session_id):
                raise ServiceError(400, "invalid_session")
            self.server.service.close(session_id, video_id, owner)
            self.reply_json(
                200, {"closed": True},
                f"{COOKIE_NAME}=; Path={PREFIX}/session/{session_id}/; Max-Age=0; HttpOnly; SameSite=Strict",
            )
        else:
            self.reply_json(200, {"segments": self.server.service.segments(video_id)})

    def history_proof_post(self):
        # This route sits outside the Web proxy's media prefix. An independent
        # shared service secret authorizes it on the encrypted private overlay.
        key = self.server.service.internal_key
        supplied = self.headers.get_all(HISTORY_PROOF_HEADER, [])
        if (
            key is None or len(supplied) != 1 or not INTERNAL_KEY_PATTERN.fullmatch(supplied[0])
            or not secrets.compare_digest(key, supplied[0])
            or self.headers.get("Origin") is not None or self.headers.get("Sec-Fetch-Site") is not None
        ):
            raise ServiceError(404, "not_found")
        data = self.json_body()
        try:
            owner = (canonical_uuid(data["userId"]), canonical_uuid(data["profileUuid"]))
            profile = data["profile"]
            session_id, video_id = data["mediaSessionId"], data["videoId"]
            if (
                type(profile) is not int or not 1 <= profile <= 6
                or not isinstance(session_id, str) or not re.fullmatch(r"[a-f0-9]{32}", session_id)
                or not isinstance(video_id, str) or not VIDEO_ID.fullmatch(video_id)
            ):
                raise ValueError()
        except (ValueError, KeyError, TypeError, ServiceError):
            raise ServiceError(400, "invalid_proof_request") from None
        self.reply_json(200, self.server.service.history_proof(session_id, owner, profile, video_id))

    def do_GET(self):
        self.dispatch(self.get_media)

    def get_media(self):
        if self.path == PREFIX + "/healthz":
            self.reply_json(200, {"ready": True})
            return
        receiver = RECEIVER_PATH.fullmatch(self.path)
        if receiver:
            response = self.server.service.receiver_media(*receiver.groups(), self.headers.get("Range"))
            self.reply(response)
            if response.history_delivery:
                self.server.service.record_media_delivery(receiver.group(1))
            return
        cookie = media_cookie(self.headers.get_all("Cookie", []))
        sprite = SPRITE_PATH.fullmatch(self.path)
        if sprite is not None:
            self.reply(self.server.service.sprite(*sprite.groups(), cookie))
            return
        compact = COMPACT_SEGMENT_PATH.fullmatch(self.path)
        if compact is not None:
            response = self.server.service.compact_segment(*compact.groups(), cookie, self.headers.get("Range"))
            session_id = compact.group(1)
        else:
            path = SESSION_PATH.fullmatch(self.path)
            if path is None:
                raise ServiceError(404, "not_found")
            response = self.server.service.media(*path.groups(), cookie, self.headers.get("Range"))
            session_id = path.group(1)
        self.reply(response)
        # Upstream fetch success is insufficient. Commit delivery only after
        # the complete downstream body (or requested range) was sent.
        if response.history_delivery:
            self.server.service.record_media_delivery(session_id)

    def dispatch(self, action):
        try:
            action()
        except OSError:
            pass
        except ServiceError as error:
            try:
                self.reply_json(error.status, {"error": error.code})
            except OSError:
                pass
        except Exception:
            try:
                self.reply_json(502, {"error": "service_unavailable"})
            except OSError:
                pass


class BoundedServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 16

    def __init__(self, address, service):
        self.service = service
        self.connections = threading.BoundedSemaphore(16)
        super().__init__(address, Handler)

    def process_request(self, request, client_address):
        request.settimeout(12)
        if not self.connections.acquire(blocking=False):
            try:
                request.sendall(b"HTTP/1.0 503 Service Unavailable\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            except OSError:
                pass
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self.connections.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.connections.release()

    def handle_error(self, request, client_address):
        # The default traceback can expose an upstream URL.
        pass


def configured_bind():
    bind = os.environ.get("ONETUBE_MEDIA_BIND", "127.0.0.1")
    if bind not in ("127.0.0.1", "0.0.0.0"):
        raise ValueError("ONETUBE_MEDIA_BIND must be 127.0.0.1 or 0.0.0.0")
    return bind


def configured_internal_key():
    path = os.environ.get("ONETUBE_MEDIA_INTERNAL_KEY_FILE")
    if not path:
        return None
    try:
        with Path(path).open("rb") as stream:
            raw = stream.read(131)
        if len(raw) > 130:
            raise ValueError()
        key = raw.removesuffix(b"\n").removesuffix(b"\r").decode("ascii")
        if not INTERNAL_KEY_PATTERN.fullmatch(key):
            raise ValueError()
        return key
    except (OSError, ValueError):
        raise ValueError("Invalid OneTube internal key configuration") from None


def main():
    bind = configured_bind()
    port = int(os.environ.get("ONETUBE_MEDIA_PORT", "8101"))
    with BoundedServer((bind, port), MediaService(internal_key=configured_internal_key())) as server:
        print(f"OneTube media ready on {bind}:{server.server_port}", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    main()
