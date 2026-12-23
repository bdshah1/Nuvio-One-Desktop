"""Validate optional extractor chapter metadata without retaining upstream URLs."""
import math


def validated_chapters(chapters, duration_ms, live):
    if live is not False or type(duration_ms) is not int or not 0 < duration_ms <= 30 * 86400 * 1000 or not isinstance(chapters, list):
        return []
    result = []
    previous = -1.0
    for chapter in chapters[:100]:
        if not isinstance(chapter, dict):
            continue
        start = chapter.get("start_time")
        title = chapter.get("title")
        if (type(start) not in (int, float) or not math.isfinite(start) or
                start < 0 or start >= duration_ms / 1000 or start <= previous or
                not isinstance(title, str)):
            continue
        title = title.strip()
        if not title or len(title) > 200:
            continue
        result.append({"start_time": start, "title": title})
        previous = start
    return result
