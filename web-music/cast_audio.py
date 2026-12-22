"""Adapt finite clear fMP4 or packed AAC audio to the AAC/TS Cast format.

Fetch one already-authorized fragment at a time. FFmpeg performs a stream copy,
with no downloaded track or disk staging. The original browser HLS is unchanged.
"""
from collections import OrderedDict
import math
import re
import subprocess
import threading

import media_service as media
from cast_range import byte_range

MAX_FRAGMENT = 8 * 1024 * 1024
MAX_CACHE = 4 * 1024 * 1024


class AudioTransport:
    def __init__(self, manifest, read, prefix, ffmpeg, packed=False, muxed_ts=False):
        self.read = read
        self.ffmpeg = ffmpeg
        self.packed = packed
        self.muxed_ts = muxed_ts
        self.segments = []
        self.lock = threading.Lock()
        self.cache = OrderedDict()
        self.cache_bytes = 0
        lines = manifest.decode("utf-8").splitlines()
        if "#EXT-X-ENDLIST" not in lines:
            raise media.ServiceError(422, "cast_audio_format")
        init = None
        offset = 0.0
        duration = None
        output = []
        for line in lines:
            if line.startswith("#EXT-X-MAP:"):
                attrs = media.attributes(line)
                if packed or muxed_ts or set(attrs) != {"URI"}:
                    raise media.ServiceError(422, "cast_audio_format")
                init = self.child(attrs["URI"], prefix)
            elif packed and line.startswith("#EXTINF:"):
                try: duration=float(line.removeprefix("#EXTINF:").split(",",1)[0])
                except ValueError: raise media.ServiceError(422,"cast_audio_format") from None
                if not math.isfinite(duration) or duration<=0:
                    raise media.ServiceError(422,"cast_audio_format")
                output.append(line)
            elif line.startswith(("#EXT-X-BYTERANGE", "#EXT-X-PART", "#EXT-X-PRELOAD-HINT")):
                raise media.ServiceError(422, "cast_audio_format")
            elif line and not line.startswith("#"):
                if (not packed and not muxed_ts and init is None) or (packed and duration is None) or len(self.segments) >= 10000:
                    raise media.ServiceError(422, "cast_audio_format")
                self.segments.append((init, self.child(line, prefix), offset))
                if packed:
                    offset+=duration
                    duration=None
                output.append("audio-" + str(len(self.segments) - 1) + ".ts")
            elif line.startswith("#EXT-X-VERSION:"):
                output.append("#EXT-X-VERSION:3")
            else:
                output.append(line)
        if not self.segments:
            raise media.ServiceError(422, "cast_audio_format")
        self.manifest = ("\n".join(output) + "\n").encode()

    @staticmethod
    def child(uri, prefix):
        if not uri.startswith(prefix):
            raise media.ServiceError(422, "cast_audio_format")
        return uri.removeprefix(prefix)

    def fragment(self, child):
        response = self.read(child, None)
        if response.status != 200 or not 0 < len(response.body) <= MAX_FRAGMENT:
            raise media.ServiceError(502, "cast_audio_fragment")
        return response.body

    def segment(self, index):
        if not 0 <= index < len(self.segments):
            raise media.ServiceError(404, "not_found")
        with self.lock:
            if index in self.cache:
                self.cache.move_to_end(index)
                return self.cache[index]
            init, data, offset = self.segments[index]
            try:
                if self.packed:
                    source=self.fragment(data)
                    input_args=["-f","aac","-i","pipe:0"]
                    timing=["-output_ts_offset",str(offset)]
                elif self.muxed_ts:
                    source=self.fragment(data)
                    input_args=["-f","mpegts","-copyts","-i","pipe:0"]
                    timing=[]
                else:
                    source=self.fragment(init)+self.fragment(data)
                    input_args=["-f","mp4","-copyts","-i","pipe:0"]
                    timing=[]
                result = subprocess.run(
                    [self.ffmpeg, "-v", "error", "-nostdin", "-protocol_whitelist", "pipe",
                     *input_args, "-map", "0:a:0",
                     "-c:a", "copy", "-muxdelay", "0", "-muxpreload", "0",
                     *timing,"-f", "mpegts", "pipe:1"],
                    input=source, stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL, timeout=12, check=True,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except (OSError, subprocess.SubprocessError):
                raise media.ServiceError(502, "cast_audio_format") from None
            if not 0 < len(result.stdout) <= MAX_FRAGMENT:
                raise media.ServiceError(502, "cast_audio_format")
            output = result.stdout
            if len(output) <= MAX_CACHE:
                while self.cache and self.cache_bytes + len(output) > MAX_CACHE:
                    _, evicted = self.cache.popitem(last=False)
                    self.cache_bytes -= len(evicted)
                self.cache[index] = output
                self.cache_bytes += len(output)
            return output

    def response(self, child, range_header, receiver_prefix):
        if child == "audio.m3u8":
            return media.Upstream(200, media.MIME_HLS, self.manifest)
        match = re.fullmatch(r"audio-(\d{1,5})\.ts", child)
        if not match:
            raise media.ServiceError(404, "not_found")
        data = self.segment(int(match.group(1)))
        start, end, partial = byte_range(range_header, len(data))
        content_range = f"bytes {start}-{end}/{len(data)}" if partial else None
        return media.Upstream(206 if partial else 200, "video/mp2t", data[start:end + 1], content_range)
