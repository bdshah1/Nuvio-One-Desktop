"""Bounded-output subprocess for resolving public YouTube HLS presentations."""

import json
import math
import os
import re
import sys

# Disable local third-party extractor/postprocessor plugins even when this
# subprocess is invoked directly, outside the service's sanitized environment.
os.environ["YTDLP_NO_PLUGINS"] = "1"
import yt_dlp
# The resolver is intentionally launched with -I. Explicitly admit only its
# own trusted installation directory for these bundled validation modules.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from chapters import validated_chapters
from storyboard import descriptor


class QuietLogger:
    def debug(self, message):
        pass

    def warning(self, message):
        pass

    def error(self, message):
        pass


def main(video_id):
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
        return 2
    options = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "noplaylist": True,
        "cachedir": False,
        "proxy": "",
        "socket_timeout": 12,
        "extractor_retries": 0,
        "retries": 0,
        "logger": QuietLogger(),
    }
    try:
        with yt_dlp.YoutubeDL(options) as resolver:
            info = resolver.extract_info(
                "https://www.youtube.com/watch?v=" + video_id, download=False
            )
        if not info or info.get("id") != video_id:
            return 1
        masters = []
        for fmt in info.get("formats") or []:
            if (fmt.get("protocol") or "").startswith("m3u8"):
                url = fmt.get("manifest_url")
                if isinstance(url, str) and len(url) <= 8192 and url not in masters:
                    masters.append(url)
                    if len(masters) == 4:
                        break
        if not masters:
            return 1
        result = {"masters": masters}
        license_name = info.get("license")
        if isinstance(license_name, str) and len(license_name) <= 160:
            result["license"] = license_name
        channel_id = info.get("channel_id")
        if isinstance(channel_id, str) and re.fullmatch(r"UC[A-Za-z0-9_-]{22}", channel_id):
            result["channelId"] = channel_id
        live = info.get("is_live")
        if isinstance(live, bool):
            result["isLive"] = live
        elif info.get("live_status") in ("is_live", "was_live", "not_live", "post_live"):
            result["isLive"] = info.get("live_status") == "is_live"
        duration = info.get("duration")
        if type(duration) in (float, int) and math.isfinite(duration) and 0 < duration <= 30 * 86400:
            result["durationMs"] = int(duration * 1000)
        chapters = validated_chapters(info.get("chapters"), result.get("durationMs"), result.get("isLive"))
        if chapters:
            result["chapters"] = chapters
        sprite = descriptor(video_id, result.get("durationMs"), result.get("isLive"), info.get("formats"))
        if sprite:
            result["storyboard"] = sprite
        encoded = json.dumps(result, separators=(",", ":"))
        for optional in ("storyboard", "chapters"):
            if len(encoded.encode("utf-8")) <= 40000:
                break
            result.pop(optional, None)
            encoded = json.dumps(result, separators=(",", ":"))
        if len(encoded.encode("utf-8")) > 40000:
            return 1
        print(encoded)
        return 0
    except Exception:
        # Extractor exceptions may contain signed URLs and must stay in this process.
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]) if len(sys.argv) == 2 else 2)
