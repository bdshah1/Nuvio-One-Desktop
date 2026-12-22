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


def authorize(info, video_id, allowlisted):
    if not isinstance(info, dict) or info.get("id") != video_id or info.get("_type", "video") != "video":
        raise ServiceError(422, "invalid_media_reference")
    duration = info.get("duration")
    live = info.get("is_live")
    if live is None and info.get("live_status") in ("not_live", "was_live", "post_live"):
        live = False
    if live is not False or type(duration) not in (int, float) or not math.isfinite(duration) or not 0 < duration <= 14400:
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


def fetch(video_id, kind, height, directory, limit, allowlisted):
    if not VIDEO_ID.fullmatch(video_id) or kind not in ("music", "onetube") or height not in (480, 720, 1080) or limit <= 0:
        raise ServiceError(400, "invalid_media_request")
    output = directory / "source.%(ext)s"
    options = {
        "quiet": True, "no_warnings": True, "noplaylist": True,
        "cachedir": False, "proxy": "", "socket_timeout": 12,
        "extractor_retries": 0, "retries": 1, "fragment_retries": 1,
        "skip_unavailable_fragments": False, "concurrent_fragment_downloads": 1,
        "allowed_extractors": ["youtube"], "logger": QuietLogger(),
        "format": format_spec(kind, height), "outtmpl": str(output),
        "merge_output_format": "mkv", "external_downloader": {"m3u8": "native"},
        "max_filesize": limit, "ratelimit": 16 * 1024 * 1024,
        "continuedl": False, "overwrites": False,
    }
    with yt_dlp.YoutubeDL(options) as downloader:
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
    files = [path for path in directory.iterdir() if re.fullmatch(r"source\.(mp4|m4a|webm|mkv|ts|aac|opus)", path.name) and path.is_file() and not path.is_symlink()]
    if len(files) != 1 or not 0 < files[0].stat().st_size <= limit:
        raise ServiceError(422, "invalid_media")
    return {"filename": files[0].name, "duration": duration}


def main(args):
    try:
        video_id, kind, height, directory, limit, allowlisted = args
        limit = int(limit)
        if os.name == "posix":
            import resource
            resource.setrlimit(resource.RLIMIT_FSIZE, (limit, limit))
        result = fetch(video_id, kind, int(height), Path(directory), limit, allowlisted == "1")
    except ServiceError as error:
        result = {"error": error.code, "status": error.status}
    except Exception:
        # yt-dlp exceptions may embed signed URLs. Return a stable error only.
        result = {"error": "youtube_download_unavailable", "status": 503}
    print(json.dumps(result, separators=(",", ":")), flush=True)


if __name__ == "__main__":
    main(sys.argv[1:])
