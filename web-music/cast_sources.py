"""Resolve a Cast source from an owned existing session, never a user URL."""
from dataclasses import replace
import json
import re
import urllib.error
import urllib.request

import media_service as media
from cast_service import MAX_QUEUE, Source, fault
from cast_audio import AudioTransport

JOB = re.compile(r"[a-f0-9]{32}")
RELAY = re.compile(r"(?:r[2-9][0-9]?-)?[a-f0-9-]{36}")
RELAY_NAME = re.compile(r"(?:index|a\d{1,2})\.m3u8")
RELAY_CAST = re.compile(r"/iptv/cast/access/((?:r[2-9][0-9]?-)?[a-f0-9-]{36})/([a-f0-9-]{36})/((?:index|a\d{1,2})\.m3u8)")
ONETUBE_CAST = re.compile(r"/onetube/web/media/receiver/([a-f0-9]{32})/([a-f0-9]{64})/master\.m3u8")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def owner_call(path, headers, fields, hint=None, timeout=8):
    # The fixed private Web service is the existing owner router. Reject
    # redirects so account authentication cannot be forwarded to another host.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    request_headers = {"Content-Type": "application/json", "Authorization": headers.get("Authorization", ""), "apikey": headers.get("apikey", "")}
    if hint: request_headers["X-Nuvio-Relay"] = hint
    request = urllib.request.Request("http://web:8084" + path, data=json.dumps(fields).encode(), headers=request_headers, method="POST")
    try:
        with opener.open(request, timeout=timeout) as response:
            body = response.read(4097)
            if len(body)>4096: raise ValueError()
            return json.loads(body)
    except urllib.error.HTTPError as e:
        raise fault(e.code if e.code in (400,401,403,404,410,429,503) else 502, "cast_source_unavailable") from None
    except (OSError, ValueError):
        raise fault(502, "cast_source_unavailable") from None


def independent_relay_source(grant):
    match=RELAY_CAST.fullmatch(grant) if isinstance(grant,str) else None
    if not match or not match.group(3).startswith("a"):
        raise fault(502,"cast_source_unavailable")
    hint="r2" if match.group(1).startswith("r2-") else None
    def release():
        owner_call("/iptv/cast/receiver",{}, {"action":"release","grant":grant},hint)
    def renew():
        owner_call("/iptv/cast/receiver",{}, {"action":"renew","grant":grant},hint)
    return Source(media.MIME_HLS,external=grant,release=release,renew=renew)


def factory(service, select_hls):
    def source_for(owner, descriptor, headers):
        kind, sid = descriptor.get("kind"), descriptor.get("id")
        if kind == "relay-vod":
            url, profile = descriptor.get("url"), descriptor.get("profile")
            languages, track = descriptor.get("languages", []), descriptor.get("track")
            slot = descriptor.get("slot")
            if (not isinstance(url,str) or not 1 <= len(url) <= 12000 or type(profile) is not int or not 1 <= profile <= 6
                    or not isinstance(languages,list) or len(languages)>8 or any(not isinstance(lang,str) or len(lang)>32 for lang in languages)
                    or (track is not None and (type(track) is not int or not 0 <= track < 16)) or slot not in (None,"r1","r2")):
                raise fault(400,"invalid_cast_source")
            fields = {"action":"open","profile":profile,"profileId":owner[1],"url":url,"languages":languages}
            if track is not None: fields["track"] = track
            value = owner_call("/iptv/cast/receiver",headers,fields,slot,timeout=45)
            return independent_relay_source(value.get("url",""))
        if kind == "relay":
            name, profile = descriptor.get("name"), descriptor.get("profile")
            if not isinstance(sid,str) or not RELAY.fullmatch(sid) or not isinstance(name,str) or not RELAY_NAME.fullmatch(name) or type(profile) is not int or not 1 <= profile <= 6:
                raise fault(400,"invalid_cast_source")
            hint = sid.split("-",1)[0] if sid.startswith("r") else None
            value = owner_call("/iptv/cast/receiver",headers,{"profile":profile,"profileId":owner[1],"id":sid,"name":name},hint)
            url=value.get("url","")
            match=RELAY_CAST.fullmatch(url) if isinstance(url,str) else None
            if not match or match.group(1)!=sid or match.group(3)!=name:raise fault(502,"cast_source_unavailable")
            return Source("application/vnd.apple.mpegurl",external=url,live=name=="index.m3u8")
        if not isinstance(sid, str) or not JOB.fullmatch(sid):
            raise fault(400,"invalid_cast_source")
        if kind == "onetube":
            video,profile=descriptor.get("video"),descriptor.get("profile")
            if not isinstance(video,str) or not media.VIDEO_ID.fullmatch(video) or type(profile) is not int or not 1<=profile<=6:
                raise fault(400,"invalid_cast_source")
            value=owner_call("/iptv/cast/receiver",headers,{"action":"open","sourceKind":"onetube","profile":profile,"profileId":owner[1],"sessionId":sid,"videoId":video},"pool",timeout=60)
            if value.get("live") is not True:
                return independent_relay_source(value.get("url",""))
            url=value.get("url","");match=ONETUBE_CAST.fullmatch(url) if isinstance(url,str) else None
            if not match or match.group(1)!=sid:raise fault(502,"cast_source_unavailable")
            info={}
            if value.get("audioFormat") in ("aac","ts","fmp4"):
                info["hlsSegmentFormat"]=value["audioFormat"]
            if value.get("videoFormat") in ("mpeg2_ts","fmp4"):
                info["hlsVideoSegmentFormat"]=value["videoFormat"]
            return Source("application/vnd.apple.mpegurl",external=url,info=info,live=value.get("live") is True)
        if kind == "music-file":
            job = service.download.status(owner,sid)
            if job.state!="ready" or job.kind!="music":raise fault(409,"cast_source_unavailable")
            def prepared(range_header):
                result=service.download.read(sid,job.filename,job.secret,range_header)
                return (*result,service.download.done)
            return Source("audio/mp4",prepared=prepared)
        if kind == "music-retained":
            queue = descriptor.get("retainedQueue")
            if (not isinstance(queue, list) or not 1 <= len(queue) <= MAX_QUEUE
                    or any(not isinstance(item, dict) or not isinstance(item.get("id"), str) or not JOB.fullmatch(item["id"])
                           or not isinstance(item.get("title"), str) or not 1 <= len(item["title"]) <= 200
                           or not isinstance(item.get("artist", ""), str) or len(item.get("artist", "")) > 200 for item in queue)
                    or queue[0]["id"] != sid):
                raise fault(400, "invalid_cast_queue")
            retention = service.download.retention
            artifacts, release = retention.lease_many(owner, [item["id"] for item in queue])
            try:
                prepared = {}
                native = []
                for index, item in enumerate(queue):
                    artifact = artifacts[item["id"]]
                    entry = f"track{index+1:04}.m4a"
                    def read(range_header, artifact=artifact):
                        return retention.read(artifact, range_header)
                    prepared[entry] = read
                    native.append((entry, item["title"], item.get("artist", ""), artifact.duration))
                return Source("audio/mp4", entry=native[0][0], prepared_items=prepared, native_items=tuple(native), release=release)
            except Exception:
                release()
                raise
        if kind != "music":raise fault(400,"invalid_cast_source")
        playback=service.playback
        with playback.lock:
            playback.prune(playback.clock());session=playback.sessions.get(sid)
            if not session or session.owner!=owner:raise fault(403,"profile_unverified")
        return music_source(owner, session)

    def music_source(owner, session, owned=False):
        playback=service.playback
        sid=session.key
        _,variant,audio=select_hls(session.get_master(),"music","standard")
        root=audio or variant
        entry=root.removeprefix(f"{media.PREFIX}/session/{sid}/")
        if not re.fullmatch(r"[a-f0-9]{32}\.m3u8",entry):raise fault(422,"cast_source_unavailable")
        def original_read(child,range_header):
            original=f"{media.PREFIX}/session/{sid}/{child}"
            compact=media.COMPACT_SEGMENT_PATH.fullmatch(original);match=media.SESSION_PATH.fullmatch(original)
            if compact:response=playback.compact_segment(*compact.groups(),session.cookie,range_header)
            elif match:response=playback.media(*match.groups(),session.cookie,range_header)
            else:raise fault(404,"not_found")
            return response
        original_prefix=f"{media.PREFIX}/session/{sid}/"
        manifest=original_read(entry,None)
        if manifest.content_type!=media.MIME_HLS:
            raise fault(422,"cast_source_unavailable")
        fragmented = b"#EXT-X-MAP:" in manifest.body
        audio_format="fmp4" if fragmented else "ts"
        if audio and not fragmented:
            first=next((line for line in manifest.body.decode().splitlines() if line and not line.startswith("#")),None)
            if not first or not first.startswith(original_prefix):
                raise fault(422,"cast_source_unavailable")
            sample=original_read(first.removeprefix(original_prefix),None)
            if sample.status!=200 or not sample.body:raise fault(502,"cast_source_unavailable")
            audio_format=media.packed_audio_format(sample.body[:8192])
        info={"hlsSegmentFormat":audio_format}
        if not audio:
            info["hlsVideoSegmentFormat"]="fmp4" if fragmented else "mpeg2_ts"
        duration_ms=getattr(session,"duration_ms",None)
        duration={"duration":duration_ms/1000} if type(duration_ms) is int and duration_ms>0 and getattr(session,"is_live",False) is not True else {}
        info.update(duration)
        def close():
            if owned:
                playback.close(sid, session.video_id, owner)
        def next_music(video):
            _, next_session = playback.open(video, owner, profile=session.profile)
            try:
                return music_source(owner, next_session, owned=True)
            except Exception:
                playback.close(next_session.key, video, owner)
                raise
        def fallback():
            transport=AudioTransport(manifest.body,original_read,original_prefix,service.download.ffmpeg,packed=audio_format=="aac")
            return Source("application/vnd.apple.mpegurl",entry="audio.m3u8",read=transport.response,
                          info={"hlsSegmentFormat":"ts",**duration},release=close if owned else None, next_music=next_music)
        def read(child,range_header,receiver_prefix):
            response=manifest if child==entry and range_header is None else original_read(child,range_header)
            if response.content_type==media.MIME_HLS:
                response=replace(response,body=response.body.replace(f"{media.PREFIX}/session/{sid}/".encode(),receiver_prefix.encode()))
            elif audio_format=="aac" and response.content_type in ("video/mp2t","audio/mp2t"):
                response=replace(response,content_type="audio/aac")
            return response
        # Some receivers accept a packed AAC LOAD but expose only the current
        # fragment's duration. Remux finite packed audio into a seekable TS
        # rendition before LOAD, preserving its playlist and track timeline.
        if audio_format=="aac" and b"#EXT-X-ENDLIST" in manifest.body:
            return fallback()
        return Source("application/vnd.apple.mpegurl",entry=entry,read=read,
                      info=info,
                      fallback=fallback if fragmented else None, release=close if owned else None,
                      next_music=next_music)
    return source_for
