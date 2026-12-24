"""Isolated Home catalog and finite media preparation service.

Online playback uses the existing authenticated HLS proxy. Offline YouTube
media is fetched by yt-dlp; FFmpeg only reads local staged or library files.
"""
from dataclasses import dataclass, field
import hashlib
import http.server
import json
import math
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid

import media_service as media
from catalog import Artwork, Catalog, text
from retained_music import MusicRetention
from playlist_library import PlaylistLibrary, WorkerAuthority, MAX_REQUEST

PREFIX = "/music/web"
PLAY_PREFIX = PREFIX + "/play"
JOB_ID = re.compile(r"[a-f0-9]{32}")
SOURCE_NAME = re.compile(r"source\.[A-Za-z0-9_-]{1,64}\.(mp4|m4a|webm|mkv|ts|aac|opus)")
FILE_PATH = re.compile(PREFIX + r"/download/file/([a-f0-9]{32})/(audio\.m4a|video\.mp4)")
ART_PATH = re.compile(PREFIX + r"/artwork/([A-Za-z0-9_-]{24,2048})")
THUMB_PATH = re.compile(PREFIX+r"/thumbnail/([A-Za-z0-9_-]{11})")
QUALITIES = {"low":96, "standard":192, "high":256}
VIDEO_QUALITIES = {"480":(480,850,96),"720":(720,1500,128),"1080":(1080,2800,128)}
# Four hours at 256 kbps, including the existing conversion size margin.
MAX_AUDIO = 640 * 1024 * 1024
MAX_VIDEO = 4 * 1024 * 1024 * 1024
MAX_SOURCE = 4 * 1024 * 1024 * 1024
STAGED = 8 * 1024 * 1024 * 1024
COOKIE = "nuvio_music"
TTL = 7200
MAX_JOBS = 10
LOCAL_EXTS = {".mp3", ".m4a", ".aac", ".flac", ".wav", ".ogg", ".opus", ".mp4"}

def fault(status, code): return media.ServiceError(status, code)

def run_probe(path, executable):
    try:
        result=subprocess.run([executable,"-v","error","-show_streams","-show_format","-of","json",str(path)], capture_output=True, timeout=20, check=True)
        if len(result.stdout)>128*1024: raise ValueError()
        return json.loads(result.stdout)
    except (OSError,ValueError,subprocess.SubprocessError): raise fault(422,"invalid_media") from None

def duration_of(info):
    try: duration=float(info["format"]["duration"])
    except (ValueError,TypeError,KeyError): raise fault(422,"unknown_duration") from None
    if not math.isfinite(duration) or not 0 < duration <= 14400: raise fault(422,"unsupported_duration")
    return duration

class LocalLibrary:
    def __init__(self, root=None, ffprobe="ffprobe"):
        self.root=Path(root).resolve() if root else None
        self.ffprobe=ffprobe

    def files(self):
        if self.root is None or not self.root.is_dir(): return {}
        result={}
        for path in sorted(self.root.iterdir())[:500]:
            if path.suffix.lower() in LOCAL_EXTS and path.is_file() and not path.is_symlink() and path.resolve().parent==self.root:
                result[hashlib.sha256(path.name.encode()).hexdigest()[:32]]=path
        return result

    def tracks(self):
        # The configured read-only folder is an explicit owned-media library.
        return [{"kind":"song","provider":"local","id":key,"title":text(path.stem),"artist":"Your music"} for key,path in self.files().items()]

def select_hls(master, kind, quality):
    lines=master.decode().splitlines(); variants=[]; audio=[]
    for i,line in enumerate(lines):
        if line.startswith("#EXT-X-STREAM-INF:") and i+1<len(lines):
            attrs=media.attributes(line); size=re.fullmatch(r"\d+x(\d+)",attrs.get("RESOLUTION",""))
            if size: variants.append((int(size.group(1)),lines[i+1],attrs))
        if line.startswith("#EXT-X-MEDIA:"):
            attrs=media.attributes(line)
            if attrs.get("TYPE")=="AUDIO" and attrs.get("URI"): audio.append(attrs)
    if not variants: raise fault(422,"no_compatible_rendition")
    height=VIDEO_QUALITIES[quality][0] if kind=="onetube" else 480
    chosen=min(variants,key=lambda row:(row[0]>height,abs(height-row[0])))
    matching=[a for a in audio if a.get("GROUP-ID")==chosen[2].get("AUDIO")]
    a=next((x for x in matching if x.get("DEFAULT")=="YES"),matching[0] if matching else None)
    if kind=="music" and not a:
        chosen=min(variants,key=lambda row:row[0])
    return chosen[0],chosen[1],a.get("URI") if a else None

@dataclass
class Job:
    owner: tuple
    request_id: str
    provider: str
    source_id: str
    kind: str
    quality: str
    purpose: str
    directory: Path
    id: str = field(default_factory=lambda:secrets.token_hex(16))
    secret: str = field(default_factory=lambda:secrets.token_hex(32))
    state: str = "preparing"
    duration: float = 0
    bytes: int = 0
    error: str = ""
    mode: str | None = None
    retryable: bool = False
    failed_at: float = 0
    touched: float = field(default_factory=time.time)
    cookie_until: float = 0
    cancelled: threading.Event = field(default_factory=threading.Event)
    readers: int = 0
    playlist_id: str | None = None
    shared_audio: object | None = None

    @property
    def filename(self): return "audio.m4a" if self.kind=="music" else "video.mp4"
    @property
    def file(self): return self.directory/self.filename
    def snapshot(self):
        return {"id":self.id,"state":self.state,"duration":self.duration,"seconds":self.duration if self.state=="ready" else 0,"bytes":self.bytes,"subtitle":False,"error":self.error,"mode":self.mode,"retryable":self.retryable,"retryAfter":5,"filename":self.filename,"mime":"audio/mp4" if self.kind=="music" else "video/mp4"}

class DownloadService:
    def __init__(self, root, library, ffmpeg="ffmpeg", ffprobe="ffprobe", retain_limit=0):
        self.root=Path(root).resolve(); self.root.mkdir(parents=True,exist_ok=True)
        self.library=library; self.ffmpeg=ffmpeg; self.ffprobe=ffprobe
        self.lock=threading.RLock(); self.jobs={}; self.preparing=threading.BoundedSemaphore(1)
        self.closed=threading.Event(); self.download_times=[]
        # This directory must be exclusively assigned to this service instance.
        if os.name=="posix":
            import fcntl
            self.staging_lock=(self.root/".music.lock").open("a+b")
            fcntl.flock(self.staging_lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        self.retention=MusicRetention(self.root,retain_limit)
        for path in self.root.iterdir():
            if re.fullmatch(r"job-[a-f0-9]{32}",path.name) and path.is_dir() and not path.is_symlink(): shutil.rmtree(path)
        self.janitor_thread=threading.Thread(target=self.janitor,daemon=True)
        self.janitor_thread.start()

    def janitor(self):
        while not self.closed.wait(30):
            with self.lock:self.prune()

    def prune(self):
        now=time.time()
        self.retention.prune()
        for job in list(self.jobs.values()):
            if job.touched+TTL<now or (job.state=="failed" and job.failed_at+300<now): job.cancelled.set()
            if job.cancelled.is_set() and job.state!="preparing" and not job.readers:
                self.jobs.pop(job.id,None);shutil.rmtree(job.directory,ignore_errors=True)

    def start(self,owner,data,shared_audio=None):
        provider,source_id,kind,quality,purpose,request_id=(data.get(k) for k in ("provider","id","kind","quality","purpose","requestId"))
        try: request_id=str(uuid.UUID(request_id))
        except (ValueError,TypeError,AttributeError): raise fault(400,"invalid_request") from None
        playlist_id = data.get("playlistId") if provider == "shared" else None
        shared = provider == "shared" and shared_audio is not None and kind == "music"
        if (provider not in ("youtube","local","shared") or not isinstance(source_id,str) or
            not (media.VIDEO_ID.fullmatch(source_id) if provider=="youtube" else media.canonical_uuid(source_id) if shared else JOB_ID.fullmatch(source_id)) or
            (provider == "shared" and (not shared or not media.canonical_uuid(playlist_id))) or
            kind not in ("music","onetube") or quality not in (QUALITIES if kind=="music" else VIDEO_QUALITIES) or purpose not in ("play","download") or (purpose=="play" and (kind!="music" or provider not in ("local","shared")))):
            raise fault(400,"invalid_media_request")
        with self.lock:
            self.prune()
            for job in self.jobs.values():
                if job.owner==owner and job.request_id==request_id and not job.cancelled.is_set():
                    if (job.provider,job.source_id,job.kind,job.quality,job.purpose,job.playlist_id)!=(provider,source_id,kind,quality,purpose,playlist_id): raise fault(409,"request_changed")
                    if job.state=="failed" and job.retryable:
                        job.cancelled.set();self.prune();break
                    return job
            cap=MAX_AUDIO if kind=="music" else MAX_VIDEO
            if shutil.disk_usage(self.root).free<cap+128*1024*1024:raise fault(507,"insufficient_storage")
            if (len(self.jobs)>=MAX_JOBS or sum(j.owner==owner for j in self.jobs.values())>=4 or
                sum(j.bytes for j in self.jobs.values())+cap>STAGED or not self.preparing.acquire(blocking=False)):
                raise fault(429,"relay_busy")
            try:
                job=Job(owner,request_id,provider,source_id,kind,quality,purpose,self.root/"unused")
                job.playlist_id, job.shared_audio = playlist_id, shared_audio
                job.directory=self.root/("job-"+job.id);job.directory.mkdir();self.jobs[job.id]=job
                threading.Thread(target=self.prepare,args=(job,),daemon=True).start();return job
            except Exception:
                if 'job' in locals():self.jobs.pop(job.id,None);shutil.rmtree(job.directory,ignore_errors=True)
                self.preparing.release();raise

    def owned(self,owner,job_id):
        if not isinstance(job_id,str) or not JOB_ID.fullmatch(job_id): raise fault(400,"invalid_job")
        job=self.jobs.get(job_id)
        if not job or job.cancelled.is_set(): raise fault(404,"job_expired")
        if job.owner!=owner: raise fault(403,"profile_unverified")
        job.touched=time.time();return job

    def status(self,owner,job_id):
        with self.lock:
            self.prune();job=self.owned(owner,job_id)
            if job.state=="ready":job.cookie_until=time.time()+max(180,min(TTL,int(job.duration)+300))
            return job

    def release(self,owner,job_id,finish=False):
        with self.lock:
            if finish and (receipt:=self.retention.receipt(owner,job_id)):
                return receipt
            job=self.owned(owner,job_id)
            if finish and job.state!="ready":raise fault(409,"job_not_ready")
            receipt=self.retention.retain(job) if finish and job.provider!="shared" else None
            job.cancelled.set();job.cookie_until=0;self.prune()
            return receipt

    def download_source(self, job, directory):
        now=time.monotonic()
        self.download_times=[x for x in self.download_times if x>now-60]
        if len(self.download_times)>=8:
            raise fault(429,"relay_busy")
        self.download_times.append(now)
        cap=MAX_AUDIO if job.kind=="music" else MAX_VIDEO
        with self.lock:
            staged=sum(other.bytes for other in self.jobs.values())
        available=shutil.disk_usage(self.root).free-cap-128*1024*1024
        if available<=0:
            raise fault(507,"insufficient_storage")
        # Reserve space for both the downloaded source and the final artifact.
        # An audio-only result may require a larger source, including a
        # muxed video when separate audio is unavailable.
        limit=min(MAX_SOURCE,STAGED-staged-cap,available)
        if limit<=0:
            raise fault(429,"relay_busy")
        script=Path(__file__).with_name("youtube_download.py")
        height=VIDEO_QUALITIES[job.quality][0] if job.kind=="onetube" else 480
        command=[sys.executable,"-I",str(script),job.source_id,job.kind,str(height),str(directory),str(limit)]
        if job.cancelled.is_set():
            raise fault(409,"cancelled")
        try:
            process=subprocess.Popen(command,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,
                                     env=media.extractor_environment(),start_new_session=os.name=="posix",
                                     creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
        except OSError:
            raise fault(503,"youtube_download_unavailable") from None
        deadline=time.monotonic()+3600
        last_progress=time.monotonic();previous=0
        try:
            while process.poll() is None:
                if job.cancelled.wait(.2):
                    raise fault(409,"cancelled")
                now=time.monotonic()
                if now>deadline:
                    raise fault(422,"download_time_limit")
                staged=0
                for path in directory.iterdir():
                    try:staged+=path.stat().st_size
                    except FileNotFoundError:pass
                if staged>=limit:
                    raise fault(422,"source_too_large")
                if staged!=previous:
                    last_progress=now;previous=staged
                elif now-last_progress>90:
                    raise fault(504,"preparation_timeout")
            raw=process.communicate()[0]
            if process.returncode==-getattr(signal,"SIGXFSZ",999):
                raise fault(422,"source_too_large")
            if process.returncode or len(raw)>2048:
                raise fault(503,"youtube_download_unavailable")
            result=json.loads(raw)
            if "error" in result:
                raise fault(result["status"],result["error"])
            names=result["filenames"]
            if not isinstance(names,list) or len(names) not in ((1,) if job.kind=="music" else (1,2)) or not all(isinstance(name,str) and SOURCE_NAME.fullmatch(name) for name in names) or len(set(names))!=len(names):
                raise fault(422,"invalid_media")
            paths=[directory/name for name in names]
            if any(not path.is_file() or path.is_symlink() or path.stat().st_size<=0 for path in paths):
                raise fault(422,"invalid_media")
            if sum(path.stat().st_size for path in paths)>=limit:
                raise fault(422,"source_too_large")
            duration=duration_of({"format":{"duration":result["duration"]}})
            return paths,duration
        except (OSError,ValueError,KeyError,TypeError):
            raise fault(503,"youtube_download_unavailable") from None
        finally:
            if process.poll() is None:
                if os.name=="posix":
                    try:os.killpg(process.pid,signal.SIGKILL)
                    except ProcessLookupError:pass
                else:process.kill()
                process.wait()
            if process.stdout:process.stdout.close()

    def prepare(self,job):
        staging=None
        try:
            expected=None
            if job.provider=="shared":
                backend,audio=job.shared_audio
                # Copy exactly the authorized indexed recording from the
                # storage server, using its static audio response. Offline
                # files run through the same portable audio preparation path.
                staging=job.directory/"source"
                staging.mkdir()
                source=staging/"indexed.m4a"
                if shutil.disk_usage(self.root).free<audio.bytes+MAX_AUDIO+128*1024**2:
                    raise fault(507,"insufficient_storage")
                _,response,_,_,_,_=backend.open_audio(audio,None)
                with response,source.open("wb") as output:
                    remaining=audio.bytes
                    while remaining:
                        if job.cancelled.is_set():raise fault(409,"cancelled")
                        chunk=response.read(min(65536,remaining))
                        if not chunk:raise fault(503,"shared_audio_unavailable")
                        output.write(chunk);remaining-=len(chunk)
                sources=[source];expected=audio.duration
            elif job.provider=="local":
                source=self.library.files().get(job.source_id)
                if source is None:raise fault(404,"source_unavailable")
                sources=[source]
            else:
                staging=job.directory/"source"
                staging.mkdir()
                sources,expected=self.download_source(job,staging)
            inputs=[];probed=[]
            for source in sources:
                info=run_probe(source,self.ffprobe)
                actual=duration_of(info)
                if expected is not None and abs(actual-expected)>max(2,expected*.015):
                    raise fault(422,"invalid_media")
                videos=[s for s in info.get("streams",[]) if s.get("codec_type")=="video" and not s.get("disposition",{}).get("attached_pic")]
                probed.append((source,videos,actual))
            if len(probed)==2:
                # The downloader may return audio first. Keep the video in
                # input zero and the separate audio track in input one.
                probed.sort(key=lambda item:not item[1])
                if not probed[0][1] or probed[1][1]:
                    raise fault(422,"invalid_media")
            for source,_,_ in probed:
                inputs.extend(["-protocol_whitelist","file","-i",str(source)])
            audio_index="1:a:0" if len(probed)==2 else "0:a:0"
            _,videos,actual=probed[0]
            job.duration=expected if expected is not None else actual
            height=videos[0].get("height",0) if videos else 0
            if job.kind=="music":
                kbps=QUALITIES[job.quality];cap=min(MAX_AUDIO,math.ceil(job.duration*kbps*1000/8*1.20)+262144)
                # Copy the selected audio track when the actual result is portable
                # AAC at an acceptable size. Retry once with audio-only encoding.
                args=["-map",audio_index,"-vn","-c:a","copy"]
                if self.encode(job,inputs,args,cap,copy=True):job.mode="copy"
                else:
                    self.encode(job,inputs,["-map",audio_index,"-vn","-c:a","aac","-b:a",f"{kbps}k","-ac","2","-ar","48000"],cap);job.mode="transcode"
            else:
                target,kbps,audio_kbps=VIDEO_QUALITIES[job.quality];cap=min(MAX_VIDEO,math.ceil(job.duration*(kbps+audio_kbps)*1000/8*1.12)+524288)
                maps=["-map","0:v:0","-map",audio_index,"-c:a","aac","-b:a",f"{audio_kbps}k","-ac","2"]
                if height<=target and height>0 and self.encode(job,inputs,maps+["-c:v","copy"],cap,copy=True):job.mode="copy"
                else:
                    self.encode(job,inputs,maps+["-vf",f"scale=-2:'min(ih,{target})'","-c:v","libx264","-preset","veryfast","-pix_fmt","yuv420p","-b:v",f"{kbps}k","-maxrate",f"{kbps}k","-bufsize",f"{kbps*2}k"],cap);job.mode="transcode"
            with self.lock:
                if job.cancelled.is_set():raise fault(409,"cancelled")
                job.bytes=job.file.stat().st_size;job.state="ready";job.touched=time.time()
        except Exception as error:
            job.file.unlink(missing_ok=True)
            with self.lock:
                job.state="failed";job.failed_at=time.time();job.error=getattr(error,"code","media_preparation_failed").replace("_"," ")
                job.retryable=getattr(error,"status",None) in (429,503,504)
        finally:
            if staging:shutil.rmtree(staging,ignore_errors=True)
            with self.lock:self.prune()
            self.preparing.release()

    def encode(self,job,inputs,args,cap,copy=False):
        job.file.unlink(missing_ok=True)
        command=[self.ffmpeg,"-nostdin","-hide_banner","-loglevel","error","-y",*inputs,*args,"-map_metadata","-1","-map_chapters","-1","-sn","-dn","-movflags","+faststart","-t",str(job.duration+2),"-fs",str(cap),"-threads","2",str(job.file)]
        process=subprocess.Popen(command,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        deadline=time.monotonic()+min(1800,max(90,job.duration*2))
        try:
            while process.poll() is None:
                if job.cancelled.wait(.2):raise fault(409,"cancelled")
                if time.monotonic()>deadline:raise fault(504,"preparation_timeout")
            if process.returncode or not job.file.is_file():raise fault(422,"conversion_failed")
            output=run_probe(job.file,self.ffprobe); duration=duration_of(output); streams=output.get("streams",[])
            audio=[s for s in streams if s.get("codec_type")=="audio"]; video=[s for s in streams if s.get("codec_type")=="video"]
            if abs(duration-job.duration)>max(2,job.duration*.015) or job.file.stat().st_size>=cap or len(audio)!=1 or audio[0].get("codec_name")!="aac" or (job.kind=="music" and video) or (job.kind=="onetube" and (len(video)!=1 or video[0].get("codec_name")!="h264" or video[0].get("pix_fmt")!="yuv420p" or video[0].get("height",9999)>VIDEO_QUALITIES[job.quality][0])):
                raise fault(422,"output_incompatible")
            return True
        except media.ServiceError as error:
            if copy and error.status==422: return False
            raise
        finally:
            if process.poll() is None:process.kill();process.wait()

    def read(self,job_id,name,cookie,range_header):
        with self.lock:
            self.prune();job=self.jobs.get(job_id)
            if not job:raise fault(404,"job_expired")
            if job.cancelled.is_set() or job.state!="ready" or name!=job.filename or job.cookie_until<time.time() or not cookie or not secrets.compare_digest(cookie,job.secret):raise fault(403,"media_access_denied")
            start,end=0,job.bytes-1
            if range_header:
                match=media.BYTE_RANGE.fullmatch(range_header)
                if not match or not any(match.groups()):raise fault(416,"invalid_range")
                first,last=match.groups()
                if first is None:
                    if int(last)<=0:raise fault(416,"invalid_range")
                    start=max(0,job.bytes-int(last))
                else:start=int(first);end=min(end,int(last)) if last else end
                if start>end or start>=job.bytes:raise fault(416,"invalid_range")
            job.touched=time.time();job.readers+=1
            try:file=job.file.open("rb");file.seek(start)
            except Exception:job.readers-=1;raise
            return job,file,start,end,range_header is not None

    def done(self,job):
        with self.lock:job.readers-=1;self.prune()

class MusicService:
    def __init__(self,root,local_root=None,ffmpeg="ffmpeg",ffprobe="ffprobe",owner_verifier=media.verify_home_owner):
        self.owner_verifier=owner_verifier;self.playlists=PlaylistLibrary();self.art=Artwork();self.library=LocalLibrary(local_root,ffprobe)
        self.catalog=Catalog(self.art,local_tracks=self.library.tracks)
        self.public_catalog=Catalog(self.art)
        self.local_accounts={x.strip() for x in os.environ.get("MUSIC_LOCAL_ACCOUNTS","").split(",") if x.strip()}
        retain_limit=int(os.environ.get("MUSIC_RETAIN_BYTES","0"))
        if not 0<=retain_limit<=8*1024**3:raise ValueError("Invalid Music retention limit")
        self.download=DownloadService(root,self.library,ffmpeg,ffprobe,retain_limit)
        self.playback=media.MediaService()
        self.catalog_slots=threading.BoundedSemaphore(2);self.art_slots=threading.BoundedSemaphore(4)
        self.album_year_slot=threading.BoundedSemaphore(1)
        self.shared=None
        self.shared_worker=None
        if os.environ.get("MUSIC_SHARED_ENABLED")=="1":
            from shared_music import Emby, Ingest, Worker
            self.shared=Emby.configured(os.environ)
            key=Path(os.environ["MUSIC_PLAYLIST_API_KEY_FILE"]).read_text(encoding="ascii").strip()
            token=Path(os.environ["MUSIC_PLAYLIST_WORKER_TOKEN_FILE"]).read_text(encoding="ascii").strip()
            worker=Worker(self.shared,WorkerAuthority(key,token),Ingest(self.shared,self.download,self.local_accounts))
            self.shared_worker=worker
            threading.Thread(target=worker.run,daemon=True).start()

    def refresh_shared(self,bearer,key,profile,profile_uuid,list_id):
        if self.shared is None:
            return
        snapshot=self.playlists.snapshot(bearer,key,profile,profile_uuid,list_id)
        if not snapshot.get("canReconcile"):
            return
        try:
            members=self.shared.members(snapshot["backendId"])
        except media.ServiceError:
            # Preserve the last known list during a backend outage. The
            # existing playback and mutation operations still verify scope.
            return
        entry_ids=[entry for entry,_ in members]
        item_ids=[item for _,item in members]
        if (entry_ids,item_ids)==(snapshot["expectedBackendEntryIds"],snapshot["expectedBackendItems"]) and snapshot.get("syncError")!="shared_backend_conflict":
            return
        try:
            self.shared_worker.authority({"action":"reconcile","listId":list_id,"expectedRevision":snapshot["revision"],
                "accountId":snapshot["accountId"],"profileUuid":snapshot["profileUuid"],"profile":snapshot["profile"],
                "expectedBackendEntryIds":entry_ids,"expectedBackendItems":item_ids})
        except media.ServiceError as error:
            # A concurrent edit or newly claimed job owns the newer revision.
            if error.status not in (409,503):
                raise

    def radio_tracks(self,seeds,excluded,**options):
        # Recommendations are the same public guest catalog as the Radio UI.
        # No browser token, cookie, or external recipient is needed after handoff.
        if not self.catalog_slots.acquire(False):raise fault(429,"catalog_busy")
        try:
            page=self.public_catalog.radio({"seedIds":seeds,"excludeIds":excluded,**options})
            return [{"video":card["id"],"title":str(card.get("title") or "")[:200],"artist":str(card.get("artist") or "")[:200],
                     "duration":card.get("duration") or 0,**{key:card[key] for key in ("album","year") if card.get(key)}} for row in page["rows"] for card in row["items"]
                    if card.get("kind")=="song" and card.get("provider")=="youtube" and card.get("title")][:40]
        finally:self.catalog_slots.release()

    def playlist_tracks(self,playlist_id):
        if not self.catalog_slots.acquire(False):raise fault(429,"catalog_busy")
        try:
            page=self.public_catalog.page({"action":"detail","kind":"playlist","id":playlist_id})
            return [{"video":card["id"],"title":str(card.get("title") or "")[:200],"artist":str(card.get("artist") or "")[:200],
                     "duration":card.get("duration") or 0,**{key:card[key] for key in ("album","year") if card.get(key)}} for row in page["rows"] for card in row["items"]
                    if card.get("kind")=="song" and card.get("provider")=="youtube" and card.get("title")][:500]
        finally:self.catalog_slots.release()

def cookie_value(headers):
    values=[v.split("=",1)[1].strip() for line in headers.get_all("Cookie",[]) for field in line.split(";") if (v:=field.strip()).startswith(COOKIE+"=")]
    return values[0] if len(values)==1 and re.fullmatch(r"[a-f0-9]{64}",values[0]) else None

class Handler(media.Handler):
    def json_body(self):
        if self.path==PREFIX+"/library":return super().json_body(MAX_REQUEST)
        if self.path not in (PREFIX+"/import",PREFIX+"/artwork-refs"):return super().json_body()
        lengths=self.headers.get_all("Content-Length",[])
        if len(lengths)!=1 or not lengths[0].isdecimal() or len(lengths[0])>5 or self.headers.get("Transfer-Encoding") or self.headers.get_content_type()!="application/json":raise fault(400,"invalid_body")
        size=int(lengths[0])
        if not 1<=size<=32768:raise fault(413,"body_too_large")
        try:
            raw=self.rfile.read(size)
            if len(raw)!=size:raise ValueError()
            data=json.loads(raw)
            if not isinstance(data,dict):raise ValueError()
            return data
        except (ValueError,TypeError):raise fault(400,"invalid_body") from None

    def post(self):
        if self.headers.get("Sec-Fetch-Site")=="cross-site":raise fault(403,"cross_site_request")
        data=self.json_body();profile=data.get("profile");profile_uuid=media.canonical_uuid(data.get("profileUuid"))
        if type(profile) is not int or not 1<=profile<=6:raise fault(403,"profile_unverified")
        service=self.server.service
        owner=service.owner_verifier(self.headers.get("Authorization"),self.headers.get("apikey"),profile,profile_uuid)
        if self.path==PREFIX+"/library":
            if data.get("action")=="detail" and hasattr(service,"refresh_shared"):
                service.refresh_shared(self.headers.get("Authorization"),self.headers.get("apikey"),profile,profile_uuid,data.get("listId"))
            result=service.playlists.request(self.headers.get("Authorization"),self.headers.get("apikey"),profile,profile_uuid,data)
            self.reply_json(200,result);return
        catalog=service.catalog if owner[0] in service.local_accounts else service.public_catalog
        if self.path==PLAY_PREFIX+"/open":
            video=data.get("id")
            if not isinstance(video,str) or not media.VIDEO_ID.fullmatch(video):raise fault(400,"invalid_video")
            _,session=service.playback.open(video,owner,profile=profile)
            try:
                _,variant,audio=select_hls(session.master,"music","standard")
                url=(audio or variant).replace(media.PREFIX,PLAY_PREFIX,1)
                max_age=max(1,int(session.expires_at-service.playback.clock()))
                secure="; Secure" if self.headers.get("X-Forwarded-Proto")=="https" or os.environ.get("MUSIC_SECURE_COOKIE")=="1" else ""
                cookie=f"{media.COOKIE_NAME}={session.cookie}; HttpOnly; SameSite=Strict; Path={PLAY_PREFIX}/session/{session.key}/; Max-Age={max_age}{secure}"
                self.reply_json(200,{"id":session.key,"url":url,"durationMs":session.duration_ms},cookie)
            except Exception:service.playback.close(session.key,video,owner);raise
            return
        if self.path==PLAY_PREFIX+"/close":
            key,video=data.get("sessionId"),data.get("id")
            if not isinstance(key,str) or not JOB_ID.fullmatch(key) or not isinstance(video,str) or not media.VIDEO_ID.fullmatch(video):raise fault(400,"invalid_session")
            service.playback.close(key,video,owner);self.reply_json(200,{"ok":True});return
        if self.path==PREFIX+"/catalog":
            # Slow, optional year lookups never reserve either foreground
            # catalog slot. One bounded metadata request may run at a time.
            slots=service.album_year_slot if data.get("action")=="album-years" else service.catalog_slots
            if not slots.acquire(False):raise fault(429,"catalog_busy")
            try:
                try:page=catalog.page(data)
                except OSError:raise media.upstream_error("catalog_unavailable") from None
                self.reply_json(200,page)
            finally:slots.release()
            return
        if self.path==PREFIX+"/artwork-refs":
            urls=data.get("urls")
            if not isinstance(urls,list) or len(urls)>20:raise fault(400,"invalid_artwork_refs")
            self.reply_json(200,{"refs":[service.art.ref(url) for url in urls]});return
        if self.path in (PREFIX+"/import",PREFIX+"/match"):
            from spotify_import import import_tracks,match_track
            if not service.catalog_slots.acquire(False):raise fault(429,"catalog_busy")
            try:
                try:result=(import_tracks if self.path.endswith("/import") else match_track)(data,catalog)
                except OSError:raise media.upstream_error("catalog_unavailable") from None
                self.reply_json(200,result)
            finally:service.catalog_slots.release()
            return
        action=self.path.removeprefix(PREFIX+"/download/")
        if not self.path.startswith(PREFIX+"/download/") or action not in ("start","status","cancel","finish","retained-remove"):raise fault(404,"not_found")
        if action=="start":
            if data.get("provider")=="local" and owner[0] not in service.local_accounts:raise fault(403,"source_unavailable")
            if data.get("provider")=="shared":
                if service.shared is None:raise fault(503,"shared_storage_unavailable")
                row=service.playlists.resolve(self.headers.get("Authorization"),self.headers.get("apikey"),profile,profile_uuid,
                                              media.canonical_uuid(data.get("playlistId")),media.canonical_uuid(data.get("id")))
                audio=service.shared.resolved([row])[0]
                job=service.download.start(owner,data,shared_audio=(service.shared,audio))
            else:job=service.download.start(owner,data)
            self.reply_json(200,job.snapshot());return
        if action=="status":
            job=service.download.status(owner,data.get("id"));cookie=None
            if job.state=="ready":
                secure="; Secure" if self.headers.get("X-Forwarded-Proto")=="https" or os.environ.get("MUSIC_SECURE_COOKIE")=="1" else ""
                age=max(180,min(TTL,int(job.duration)+300))
                cookie=f"{COOKIE}={job.secret}; HttpOnly; SameSite=Strict; Path={PREFIX}/download/file/{job.id}/; Max-Age={age}{secure}"
            self.reply_json(200,job.snapshot(),cookie);return
        if action=="retained-remove":
            service.download.retention.delete(owner,data.get("id"));self.reply_json(200,{"ok":True});return
        receipt=service.download.release(owner,data.get("id"),finish=action=="finish")
        self.reply_json(200,{"ok":True,**({"retainedMusicId":receipt} if receipt else {})})

    def get_media(self):
        service=self.server.service
        if self.path==PREFIX+"/healthz":
            ready=service.download.janitor_thread.is_alive() and shutil.disk_usage(service.download.root).free>128*1024*1024
            self.reply_json(200 if ready else 503,{"ready":ready});return
        if self.path.startswith(PLAY_PREFIX+"/session/"):
            original=self.path.replace(PLAY_PREFIX,media.PREFIX,1)
            compact=media.COMPACT_SEGMENT_PATH.fullmatch(original)
            match=media.SESSION_PATH.fullmatch(original)
            cookie=media.media_cookie(self.headers.get_all("Cookie",[]))
            if compact:response=service.playback.compact_segment(*compact.groups(),cookie,self.headers.get("Range"))
            elif match:response=service.playback.media(*match.groups(),cookie,self.headers.get("Range"))
            else:raise fault(404,"not_found")
            if response.content_type==media.MIME_HLS:
                response=media.Upstream(response.status,response.content_type,response.body.replace(media.PREFIX.encode(),PLAY_PREFIX.encode()))
            self.reply(response);return
        art=ART_PATH.fullmatch(self.path); thumbnail=THUMB_PATH.fullmatch(self.path)
        if art or thumbnail:
            if not service.art_slots.acquire(timeout=3):raise fault(429,"artwork_busy")
            try:
                ref=art.group(1) if art else service.art.ref(f"https://i.ytimg.com/vi/{thumbnail.group(1)}/hqdefault.jpg").rsplit("/",1)[1]
                try:mime,body=service.art.get(ref)
                except OSError:raise media.upstream_error("artwork_unavailable") from None
                self.reply(media.Upstream(200,mime,body))
            finally:service.art_slots.release()
            return
        match=FILE_PATH.fullmatch(self.path)
        if not match:raise fault(404,"not_found")
        job,file,start,end,partial=service.download.read(*match.groups(),cookie_value(self.headers),self.headers.get("Range"))
        try:
            length=end-start+1;self.send_response(206 if partial else 200);self.send_header("Content-Type","audio/mp4" if job.kind=="music" else "video/mp4");self.send_header("Content-Length",str(length));self.send_header("Accept-Ranges","bytes");self.send_header("Cache-Control","no-store");self.send_header("Referrer-Policy","no-referrer");self.send_header("X-Content-Type-Options","nosniff")
            if partial:self.send_header("Content-Range",f"bytes {start}-{end}/{job.bytes}")
            self.end_headers()
            while length>0 and not job.cancelled.is_set():
                chunk=file.read(min(65536,length))
                if not chunk:break
                self.wfile.write(chunk);length-=len(chunk)
        finally:file.close();service.download.done(job)

def server(address,service):
    result=media.BoundedServer(address,service);result.RequestHandlerClass=Handler;return result

def main():
    bind=os.environ.get("MUSIC_BIND","127.0.0.1")
    if bind not in ("127.0.0.1","0.0.0.0"):raise ValueError("Invalid bind")
    ffmpeg=os.environ.get("MUSIC_FFMPEG","ffmpeg");ffprobe=os.environ.get("MUSIC_FFPROBE","ffprobe")
    if not shutil.which(ffmpeg) or not shutil.which(ffprobe):raise ValueError("Missing media executables")
    service=MusicService(os.environ.get("MUSIC_STAGING","/downloads"),os.environ.get("MUSIC_LOCAL_LIBRARY"),ffmpeg,ffprobe)
    from cast_service import configured as configure_cast
    from cast_sources import factory as cast_source_factory
    cast=None
    try:
        cast=configure_cast(service.owner_verifier,cast_source_factory(service,select_hls),service.radio_tracks,service.playlist_tracks)
    except Exception:
        # Cast is optional and must fail closed without interrupting Music.
        print("LAN Cast initialization failed",flush=True)
    try:
        server((bind,int(os.environ.get("MUSIC_PORT","8102"))),service).serve_forever()
    finally:
        if cast:
            cast.service.close();cast.shutdown();cast.server_close()

if __name__=="__main__":main()
