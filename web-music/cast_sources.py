"""Resolve a Cast source from an owned existing session, never a user URL."""
from dataclasses import replace
from collections import OrderedDict
from concurrent.futures import Future, TimeoutError
import json
import re
import threading
import time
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
MUSIC_QUEUE_PATH = re.compile(r"track([0-9]{4})/([a-zA-Z0-9._/-]{1,96})")


def cast_subtitle(value):
    if value is None:
        return None
    if not isinstance(value,dict) or len(json.dumps(value).encode()) > 400*1024:
        raise fault(400,"invalid_cast_subtitle")
    if value.get("kind") == "embedded":
        selectors = set(value) - {"kind"}
        if selectors == {"index"} and type(value["index"]) is int and 0 <= value["index"] <= 127:
            return value
        if selectors == {"ordinal"} and type(value["ordinal"]) is int and 0 <= value["ordinal"] <= 11:
            return value
        if selectors == {"language"} and isinstance(value["language"],str) and re.fullmatch(r"[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})?",value["language"]):
            return value
    elif value.get("kind") == "text" and set(value)=={"kind","cues"}:
        cues=value["cues"]
        if isinstance(cues,list) and 1<=len(cues)<=5000 and all(
            isinstance(cue,dict) and set(cue)=={"startMs","endMs","text"}
            and type(cue["startMs"]) is int and type(cue["endMs"]) is int
            and 0<=cue["startMs"]<cue["endMs"]<=43200000
            and isinstance(cue["text"],str) and 1<=len(cue["text"])<=1500 and cue["text"].strip()
            and not any(ord(c)<32 and c not in "\n\t" or 127<=ord(c)<=159 for c in cue["text"]) for cue in cues):
            return value
    raise fault(400,"invalid_cast_subtitle")


class OnlineMusicQueue:
    """Stable HLS URLs for the receiver queue, with only three resolved tracks."""
    def __init__(self, first, upcoming, source):
        self.tracks=[first,*upcoming]
        self.open_track=source.next_music
        self.initial=source
        ready=Future();ready.set_result(source)
        self.sources=OrderedDict([(0,ready)])
        self.lock=threading.RLock()
        self.current=0
        self.closed=False
        self.warm_attempts={}

    @staticmethod
    def entry(index):
        return f"track{index:04d}/index.m3u8"

    def items(self):
        return tuple((self.entry(i),str(track.get("title") or ""),str(track.get("artist") or ""),track.get("duration") or 0)
                     for i,track in enumerate(self.tracks))

    def append(self,tracks):
        with self.lock:self.tracks.extend(tracks)

    def truncate(self,count):
        with self.lock:
            del self.tracks[count:]
            removed=[self.sources.pop(index) for index in list(self.sources) if index>=count]
            for future in removed:
                if not future.done():future.set_exception(fault(410,"cast_ended"))
        for future in removed:
            if future.done() and not future.exception():self.release_source(future.result())

    @staticmethod
    def release_source(source):
        if source.release:
            try:source.release()
            except Exception:pass

    def get(self,index):
        evicted=None
        with self.lock:
            if self.closed or not 0<=index<len(self.tracks):raise fault(404,"not_found")
            future=self.sources.get(index)
            if future and future.done():
                cached=future.result()
                if cached.available and not cached.available():
                    evicted=self.sources.pop(index).result();future=None
            opening=future is None
            if opening:
                if len(self.sources)>=3:
                    victim=next((i for i,entry in self.sources.items() if i!=self.current and entry.done()),None)
                    if victim is None:raise fault(429,"cast_source_busy")
                    evicted=self.sources.pop(victim).result()
                future=Future();self.sources[index]=future
            else:self.sources.move_to_end(index)
            track=self.tracks[index]
        if evicted:self.release_source(evicted)
        if opening:
            source=None
            try:
                source=self.open_track(track["video"],force_ts=True)
                if source.info.get("hlsSegmentFormat")!="ts":raise fault(422,"cast_source_unavailable")
                with self.lock:
                    if self.closed or self.sources.get(index) is not future:raise fault(410,"cast_ended")
                    future.set_result(source);source=None
            except Exception as error:
                with self.lock:
                    if self.sources.get(index) is future:self.sources.pop(index)
                    if not future.done():future.set_exception(error if isinstance(error,media.ServiceError) else fault(503,"cast_source_unavailable"))
            finally:
                if source:self.release_source(source)
        try:return future.result(timeout=65)
        except TimeoutError:raise fault(504,"cast_source_unavailable") from None

    def read(self,child,range_header,prefix):
        match=MUSIC_QUEUE_PATH.fullmatch(child)
        if not match or any(part in ("",".","..") for part in match.group(2).split("/")):raise fault(404,"not_found")
        index=int(match.group(1));source=self.get(index)
        entry=source.entry if match.group(2)=="index.m3u8" else match.group(2)
        track_prefix=prefix+f"track{index:04d}/"
        try:return source.read(entry,range_header,track_prefix)
        except media.ServiceError:
            if not source.available or source.available():raise
            # The provider may have expired since the cache lookup. Only
            # reopen the same track, using the original verified owner.
            refreshed=self.get(index)
            entry=refreshed.entry if match.group(2)=="index.m3u8" else match.group(2)
            return refreshed.read(entry,range_header,track_prefix)

    def activate(self,index,remaining):
        with self.lock:
            self.current=index
            if index>0:self.initial=None
            upcoming=index+1
            if (self.closed or not 0<=remaining<=75 or upcoming>=len(self.tracks)
                    or upcoming in self.sources or time.monotonic()-self.warm_attempts.get(upcoming,-1000)<20):return
            self.warm_attempts[upcoming]=time.monotonic()
        def warm():
            try:
                source=self.get(upcoming)
                if source.warm:source.warm()
            except media.ServiceError:pass
        threading.Thread(target=warm,daemon=True).start()
        return True

    def close(self,preserve_initial=False):
        with self.lock:
            self.closed=True
            futures=list(self.sources.values());self.sources.clear()
            for future in futures:
                if not future.done():future.set_exception(fault(410,"cast_ended"))
        for future in futures:
            if future.done() and not future.exception():
                source=future.result()
                if not preserve_initial or source is not self.initial:self.release_source(source)

    def sequential_fallback(self):
        self.close(preserve_initial=True)
        return self.initial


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
        if e.code==422 and fields.get("subtitle") is not None:
            raise fault(422,"cast_subtitle_unavailable") from None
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
    def source_for(owner, descriptor, headers, *, voice=False, deadline=None):
        kind, sid = descriptor.get("kind"), descriptor.get("id")
        if kind == "music-shared":
            if not service.shared:
                raise fault(503, "shared_storage_unavailable")
            if voice:
                rows = descriptor.get("sharedRows")
                if not isinstance(rows, (list, tuple)) or not 1 <= len(rows) <= MAX_QUEUE:
                    raise fault(400, "invalid_cast_queue")
            else:
                playlist = descriptor.get("playlistId")
                queue = descriptor.get("sharedQueue")
                profile = descriptor.get("profile")
                if (not isinstance(queue, list) or not 1 <= len(queue) <= MAX_QUEUE
                        or type(profile) is not int or not 1 <= profile <= 6
                        or any(not isinstance(entry, dict) or set(entry) != {"id", "playlistId"} for entry in queue)
                        or queue[0] != {"id": sid, "playlistId": playlist}):
                    raise fault(400, "invalid_cast_queue")
                entries = [{"listId": media.canonical_uuid(entry["playlistId"]), "entryId": media.canonical_uuid(entry["id"])} for entry in queue]
                rows = service.playlists.resolve_many(headers.get("Authorization"), headers.get("apikey"), profile, owner[1], entries)
                if len(rows) != len(entries) or any(row.get("id") != entry["entryId"] or row.get("listId") != entry["listId"] for row, entry in zip(rows, entries)):
                    raise fault(502, "shared_backend_invalid_response")
            audio = service.shared.resolved(rows)
            prepared = {}
            native = []
            for index, track in enumerate(audio):
                entry = f"track{index+1:04}.m4a"
                def read(range_header, track=track):
                    return service.shared.open_audio(track, range_header)
                prepared[entry] = read
                native.append((entry, track.title, track.artist, track.duration))
            return Source("audio/mp4", entry=native[0][0], prepared_items=prepared, native_items=tuple(native))
        if voice or (kind == "music" and descriptor.get("video") is not None):
            video, profile = descriptor.get("video"), descriptor.get("profile")
            if (kind != "music" or not isinstance(video, str) or not media.VIDEO_ID.fullmatch(video)
                    or type(profile) is not int or not 1 <= profile <= 6):
                raise fault(400, "invalid_cast_source")
            if descriptor.get("radio") and descriptor["radio"]["current"]["video"] != video:
                raise fault(403, "profile_unverified")
            _, session = service.playback.open(video, owner, profile=profile, deadline=deadline)
            try:
                if descriptor.get("radio"):
                    return station_source(owner, session, descriptor)
                if descriptor.get("queue"):
                    try:
                        initial = music_source(owner, session, owned=True, force_ts=True)
                        first = {"video": video, "title": descriptor.get("title", "Music"), "duration": initial.info.get("duration", 0)}
                        queue = OnlineMusicQueue(first, descriptor["queue"], initial)
                        return Source(media.MIME_HLS, entry=queue.entry(0), read=queue.read, info={"hlsSegmentFormat":"ts"},
                                      native_items=queue.items(), release=queue.close, next_music=initial.next_music, online_queue=queue)
                    except media.ServiceError:
                        # Existing receiver-owned sequential fallback still
                        # retains the complete authorized queue.
                        pass
                return music_source(owner, session, owned=True)
            except Exception:
                service.playback.close(session.key, video, owner)
                raise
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
            subtitle=cast_subtitle(descriptor.get("subtitle"))
            if subtitle is not None: fields["subtitle"]=subtitle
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
            fields={"action":"open","sourceKind":"onetube","profile":profile,"profileId":owner[1],"sessionId":sid,"videoId":video}
            subtitle=cast_subtitle(descriptor.get("subtitle"))
            if subtitle is not None: fields["subtitle"]=subtitle
            value=owner_call("/iptv/cast/receiver",headers,fields,"pool",timeout=60)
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
        upcoming=descriptor.get("queue",[])
        radio=descriptor.get("radio")
        if radio:
            # A browser may explicitly close its own playback after handoff.
            # Give the station a separately authorized relay-owned stream.
            if radio["current"]["video"]!=session.video_id:
                raise fault(403,"profile_unverified")
            _,independent=playback.open(session.video_id,owner,profile=session.profile)
            try:
                return station_source(owner, independent, descriptor)
            except Exception:
                playback.close(independent.key,session.video_id,owner)
                raise
        if upcoming:
            try:
                initial=music_source(owner,session,force_ts=True)
                if initial.info.get("hlsSegmentFormat")!="ts":raise fault(422,"cast_source_unavailable")
                first={"video":session.video_id,"title":descriptor.get("title","Music"),"duration":initial.info.get("duration",0)}
                queue=OnlineMusicQueue(first,upcoming,initial)
                return Source(media.MIME_HLS,entry=queue.entry(0),read=queue.read,info={"hlsSegmentFormat":"ts"},
                              native_items=queue.items(),release=queue.close,next_music=initial.next_music,online_queue=queue)
            except media.ServiceError:
                # A source that cannot form the finite audio queue can still
                # use the ordinary receiver's sequential player.
                pass
        return music_source(owner, session)

    def station_source(owner, session, descriptor):
        # Both voice and browser stations own this independent playback grant.
        try:
            initial = music_source(owner, session, owned=True, force_ts=True)
            if initial.info.get("hlsSegmentFormat") != "ts":
                raise fault(422, "cast_source_unavailable")
            first = {**descriptor["radio"]["current"], "duration": initial.info.get("duration", 0)}
            queue = OnlineMusicQueue(first, descriptor["queue"], initial)
            return Source(media.MIME_HLS, entry=queue.entry(0), read=queue.read, info={"hlsSegmentFormat":"ts"},
                          native_items=queue.items(), release=queue.close, next_music=initial.next_music, online_queue=queue,
                          warm=(lambda: initial.warm(1)) if initial.warm else None)
        except media.ServiceError:
            return music_source(owner, session, owned=True)

    def music_source(owner, session, owned=False, force_ts=False):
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
        def available():
            with playback.lock:
                now=playback.clock()
                return (playback.sessions.get(sid) is session and getattr(session,"expires_at",now+1)>now
                        and getattr(session,"last_used",now)+media.SESSION_IDLE>now)
        def next_music(video,force_ts=False):
            _, next_session = playback.open(video, owner, profile=session.profile)
            try:
                return music_source(owner, next_session, owned=True,force_ts=force_ts)
            except Exception:
                playback.close(next_session.key, video, owner)
                raise
        def fallback():
            transport=AudioTransport(manifest.body,original_read,original_prefix,service.download.ffmpeg,packed=audio_format=="aac",muxed_ts=not audio and not fragmented)
            def warm(count=2):
                for index in range(min(count,len(transport.segments))):transport.segment(index)
            return Source("application/vnd.apple.mpegurl",entry="audio.m3u8",read=transport.response,
                          info={"hlsSegmentFormat":"ts",**duration},release=close if owned else None, next_music=next_music,warm=warm,available=available)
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
        if force_ts:
            if b"#EXT-X-ENDLIST" not in manifest.body:raise fault(422,"cast_source_unavailable")
            if fragmented or audio_format=="aac" or not audio:return fallback()
        if audio_format=="aac" and b"#EXT-X-ENDLIST" in manifest.body:
            return fallback()
        return Source("application/vnd.apple.mpegurl",entry=entry,read=read,
                      info=info,
                      fallback=fallback if fragmented else None, release=close if owned else None,
                      next_music=next_music,available=available)
    return source_for
