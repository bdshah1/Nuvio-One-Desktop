"""Download one authorized, finite YouTube recording with the pinned yt-dlp."""
import copy
import json
import math
import os
from pathlib import Path
import re
import sys

# The isolated subprocess imports only installed packages and trusted siblings.
sys.path.insert(0, str(Path(__file__).resolve().parent))
os.environ["YTDLP_NO_PLUGINS"] = "1"
import yt_dlp
from media_service import ServiceError, VIDEO_ID, checked_url
from resolve import QuietLogger

SOURCE_NAME = re.compile(r"source\.[A-Za-z0-9_-]{1,64}\.(mp4|m4a|webm|mkv|ts|aac|opus)")


def authorize(info, video_id, allowlisted):
    if not isinstance(info, dict) or info.get("id") != video_id or info.get("_type", "video") != "video":
        raise ServiceError(422, "invalid_media_reference")
    duration = info.get("duration")
    live = info.get("is_live")
    live_status = info.get("live_status")
    if live is None and live_status in ("not_live", "was_live"):
        live = False
    if live_status not in (None, "not_live", "was_live") or live is not False or type(duration) not in (int, float) or not math.isfinite(duration) or not 0 < duration <= 14400:
        raise ServiceError(422, "finite_media_required")
    license_name = info.get("license")
    if not allowlisted and not (isinstance(license_name, str) and license_name.strip().lower().startswith("creative commons attribution")):
        raise ServiceError(403, "offline_source_not_authorized")
    return float(duration)


def format_spec(kind, height):
    if kind == "music":
        return "ba[protocol=https][acodec^=mp4a]/ba[protocol=https]/ba/w[height<=480]"
    video = f"bv[height<={height}]"
    muxed = f"b[height<={height}]"
    return (f"{video}[protocol=https][vcodec^=avc]+ba[protocol=https][acodec^=mp4a]/"
            f"{video}[protocol=https]+ba[protocol=https]/{muxed}[protocol=https]/"
            f"{video}[vcodec^=avc]+ba/{video}+ba/{muxed}")


def supported_formats(formats):
    result = []
    for item in formats:
        if not isinstance(item, dict) or item.get("has_drm"):
            continue
        try:
            parsed = checked_url(item.get("url"))
            if item.get("manifest_url"):
                checked_url(item["manifest_url"])
        except ServiceError:
            continue
        if (item.get("protocol") or parsed.scheme) in ("https", "m3u8_native"):
            result.append(item)
    return result


def estimated_size(item):
    value = item.get("filesize") or item.get("filesize_approx")
    return value if type(value) in (int, float) and math.isfinite(value) and value > 0 else 0


def separate_selector(choose, limit):
    # Let yt-dlp select the best compatible video/audio combination, then
    # download its individual inputs. Avoid a second copy of large media
    # during an intermediate merge; the existing final FFmpeg handles that.
    def select(context):
        formats = [item for item in context["formats"] if estimated_size(item) < limit]
        size_limited = len(formats) < len(context["formats"])
        while formats:
            chosen = next(iter(choose({**context, "formats": formats})), None)
            if chosen is None:
                break
            parts = chosen.get("requested_formats") or [chosen]
            if sum(estimated_size(item) for item in parts) < limit:
                yield from parts
                return
            largest = max(parts, key=estimated_size)
            formats = [item for item in formats if item["format_id"] != largest["format_id"]]
            size_limited = True
        if size_limited:
            raise ServiceError(422, "source_too_large")
    return select


def download_error(error):
    # Only stable error codes cross the process boundary. The message is
    # inspected locally because downloader errors can contain signed URLs.
    message = str(error).lower()
    if "file is larger" in message or "file too large" in message or "max-filesize" in message:
        return ServiceError(422, "source_too_large")
    if "requested format is not available" in message:
        return ServiceError(422, "no_compatible_rendition")
    if any(phrase in message for phrase in ("private video", "members-only", "sign in", "age-restricted", "not available in your country", "has been removed")):
        return ServiceError(403, "youtube_source_unavailable")
    if re.search(r"http error (?:429|5[0-9]{2})", message) or any(phrase in message for phrase in ("timed out", "timeout", "connection reset", "connection refused", "temporarily unavailable", "incomplete read", "unable to download")):
        return ServiceError(503, "youtube_download_unavailable")
    return ServiceError(422, "youtube_source_unavailable")

def fetch(video_id, kind, height, directory, limit, allowlisted):
    if not VIDEO_ID.fullmatch(video_id) or kind not in ("music", "onetube") or height not in (480, 720, 1080) or limit <= 0:
        raise ServiceError(400, "invalid_media_request")
    output = directory / "source.%(format_id)s.%(ext)s"
    options = {
        "quiet": True, "no_warnings": True, "noprogress": True, "noplaylist": True,
        "cachedir": False, "proxy": "", "socket_timeout": 12,
        "extractor_retries": 0, "retries": 1, "fragment_retries": 1,
        "skip_unavailable_fragments": False, "concurrent_fragment_downloads": 1,
        "allowed_extractors": ["youtube"], "logger": QuietLogger(),
        "format": format_spec(kind, height), "outtmpl": str(output),
        "external_downloader": {"m3u8": "native"}, "restrictfilenames": True,
        "max_filesize": limit, "ratelimit": 16 * 1024 * 1024,
        "continuedl": False, "overwrites": False,
    }
    with yt_dlp.YoutubeDL(options) as downloader:
        downloader.format_selector = separate_selector(downloader.format_selector, limit)
        # Extract once without downloading media, then authorize the exact
        # result before yt-dlp starts any media transfer.
        info = downloader.extract_info("https://www.youtube.com/watch?v=" + video_id, download=False, process=False)
        duration = authorize(info, video_id, allowlisted)
        info["formats"] = supported_formats(info.get("formats", []))
        if not info["formats"]:
            raise ServiceError(422, "no_compatible_rendition")
        try:
            downloader.process_ie_result(copy.deepcopy(info), download=True)
        except yt_dlp.utils.DownloadError:
            # Some public videos advertise direct formats that subsequently
            # refuse a download. Use yt-dlp's native HLS downloader once.
            hls = [item for item in info["formats"] if item.get("protocol") == "m3u8_native"]
            if not hls:
                raise
            for path in directory.iterdir():
                if path.name.startswith("source.") and path.is_file():
                    path.unlink()
            info["formats"] = hls
            downloader.process_ie_result(info, download=True)
    files = sorted(path for path in directory.iterdir() if SOURCE_NAME.fullmatch(path.name) and path.is_file() and not path.is_symlink())
    if len(files) not in ((1,) if kind == "music" else (1, 2)) or any(path.stat().st_size <= 0 for path in files):
        raise ServiceError(422, "invalid_media")
    if sum(path.stat().st_size for path in files) >= limit:
        raise ServiceError(422, "source_too_large")
    return {"filenames": [path.name for path in files], "duration": duration}


def main(args):
    try:
        video_id, kind, height, directory, limit, allowlisted = args
        limit = int(limit)
        if os.name == "posix":
            import resource
            resource.setrlimit(resource.RLIMIT_FSIZE, (limit + 1024 * 1024, limit + 1024 * 1024))
        result = fetch(video_id, kind, int(height), Path(directory), limit, allowlisted == "1")
    except ServiceError as error:
        result = {"error": error.code, "status": error.status}
    except yt_dlp.utils.DownloadError as error:
        failure = download_error(error)
        result = {"error": failure.code, "status": failure.status}
    except Exception:
        # yt-dlp exceptions may embed signed URLs. Return a stable error only.
        result = {"error": "youtube_download_unavailable", "status": 503}
    print(json.dumps(result, separators=(",", ":")), flush=True)


if __name__ == "__main__":
    main(sys.argv[1:])
