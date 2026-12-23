"""Conservative indexed YouTube storyboard descriptor validation."""
import math
import re
from urllib.parse import urlsplit


def descriptor(video, duration_ms, live, formats):
    if live is not False or type(duration_ms) is not int or not 0 < duration_ms <= 30 * 86400 * 1000 or not isinstance(formats, list):
        return None
    for fmt in reversed(formats):
        if not isinstance(fmt, dict) or fmt.get("format_note") != "storyboard":
            continue
        width, height, rows, columns, fps = (fmt.get(k) for k in ("width", "height", "rows", "columns", "fps"))
        if (any(type(x) is not int or x < 1 for x in (width, height, rows, columns)) or
                width > 640 or height > 360 or rows > 20 or columns > 20 or
                width * height * rows * columns > 16_000_000 or
                type(fps) not in (int, float) or not math.isfinite(fps) or not 0 < fps <= 10):
            continue
        fragments = fmt.get("fragments")
        frames = math.ceil(duration_ms / 1000 * fps)
        sheets = math.ceil(frames / (rows * columns))
        if not isinstance(fragments, list) or not 1 <= sheets <= 1024 or len(fragments) != sheets:
            continue
        template = None
        valid = True
        for index, fragment in enumerate(fragments):
            url = fragment.get("url") if isinstance(fragment, dict) else None
            try:
                if not isinstance(url, str) or len(url) > 8192 or not re.fullmatch(r"[\x21-\x7e]+", url) or "\\" in url:
                    raise ValueError()
                p = urlsplit(url)
                path = re.fullmatch(r"/sb/([A-Za-z0-9_-]{11})/(storyboard[0-9]+_L[0-9]+)/M([0-9]+)\.jpg", p.path)
                if (p.scheme != "https" or p.netloc != "i.ytimg.com" or p.fragment or not path or
                        path.group(1) != video or path.group(3) != str(index) or not p.query):
                    raise ValueError()
                current = (path.group(2), p.query)
                if template is None:
                    template = current
                elif current != template:
                    raise ValueError()
            except ValueError:
                valid = False
                break
        if valid and template:
            return {"video": video, "level": template[0], "query": template[1], "width": width,
                    "height": height, "rows": rows, "columns": columns, "fps": fps,
                    "frames": frames, "sheets": sheets}
    return None


def checked_descriptor(value, video, duration_ms, live):
    if not isinstance(value, dict):
        return None
    try:
        sheets = value["sheets"]
        if type(sheets) is not int or not 1 <= sheets <= 1024:
            return None
        fragments = [{"url": f"https://i.ytimg.com/sb/{video}/{value['level']}/M{i}.jpg?{value['query']}"} for i in range(sheets)]
        fmt = {k: value[k] for k in ("width", "height", "rows", "columns", "fps")}
        fmt.update(format_note="storyboard", fragments=fragments)
        result = descriptor(video, duration_ms, live, [fmt])
        return result if result == value else None
    except (KeyError, TypeError, ValueError):
        return None
