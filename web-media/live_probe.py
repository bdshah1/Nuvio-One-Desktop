"""Opt-in real public browser probe using a temporary synthetic owner verifier."""

import json
import os
from pathlib import Path
import subprocess
import threading
import time

from media_service import BoundedServer, Handler, MediaService, ServiceError, Upstream, VIDEO_ID
from test_media_service import OWNER, PROFILE_ID, VIDEO


def fixture_owner(bearer, key, slot, profile_uuid):
    if (bearer, key, slot, profile_uuid) != ("Bearer fixture", "fixture", 1, PROFILE_ID):
        raise ServiceError(401, "sign_in_required")
    return OWNER


def main():
    hls_js = Path(os.environ["ONETUBE_HLS_JS"]).read_bytes()
    video_id = os.environ.get("ONETUBE_LIVE_VIDEO_ID", VIDEO)
    if not VIDEO_ID.fullmatch(video_id):
        raise ValueError("Invalid public video ID")
    quality = os.environ.get("ONETUBE_LIVE_QUALITY", "720")
    if quality != "auto" and not quality.isdecimal():
        raise ValueError("Invalid probe quality")
    fixture = json.dumps({
        "videoId": video_id, "guest": "probe", "profile": 1, "profileUuid": PROFILE_ID,
    })
    page = f"""<!doctype html><meta charset="utf-8">
      <video muted playsinline controls style="width:90vw"></video>
      <script src="/hls.js"></script><script>
      const v=document.querySelector('video');
      window.stats={{fatal:[],recoverable:[],audioTracks:0,levels:0,levelHeight:0}};
      let hls, source;
      async function start(resume=0) {{
        const response=await fetch('/onetube/web/media/open',{{
          method:'POST',headers:{{'Content-Type':'application/json',
            Authorization:'Bearer fixture',apikey:'fixture'}},
          body:JSON.stringify({fixture})
        }});
        if(!response.ok) throw Error('resolver status '+response.status);
        const previous=source;
        source=await response.json();
        if(hls) hls.destroy();
        const quality={json.dumps(quality)};
        hls=new Hls({{enableWorker:true,lowLatencyMode:false,startLevel:quality==='auto'?-1:0}});
        hls.on(Hls.Events.ERROR,(_,d)=>{{
          const errors=d.fatal?stats.fatal:stats.recoverable;
          if(errors.length<32)errors.push(d.type+':'+d.details);
        }});
        hls.on(Hls.Events.MANIFEST_PARSED,(_,d)=>{{
          stats.levels=d.levels.length;
          stats.audioTracks=hls.audioTracks.length;
          if(quality!=='auto') {{
            const level=d.levels.findIndex(l=>l.height===Number(quality));
            if(level>=0)hls.currentLevel=level;
          }}
          if(resume>0) v.currentTime=resume;
          v.play().catch(()=>{{}});
        }});
        hls.on(Hls.Events.AUDIO_TRACKS_UPDATED,(_,d)=>{{stats.audioTracks=d.audioTracks.length}});
        hls.on(Hls.Events.LEVEL_SWITCHED,(_,d)=>{{stats.levelHeight=hls.levels[d.level]?.height||0}});
        hls.loadSource(source.url);hls.attachMedia(v);
        if(previous) {{
          const body={fixture};
          body.sessionId=previous.url.split('/').at(-2);
          await fetch('/onetube/web/media/close',{{
            method:'POST',headers:{{'Content-Type':'application/json',
              Authorization:'Bearer fixture',apikey:'fixture'}},
            body:JSON.stringify(body)
          }});
        }}
      }}
      window.renew=()=>start(v.currentTime);
      start().catch(e=>stats.fatal.push(e.message));
      </script>"""

    metrics = {}
    metrics_lock = threading.Lock()

    class ProbeHandler(Handler):
        status_seen = None

        def reply(self, response, cookie=None):
            self.status_seen = response.status
            super().reply(response, cookie)

        def dispatch(self, action):
            start = time.monotonic()
            try:
                super().dispatch(action)
            finally:
                kind = (
                    "playlist" if self.path.endswith(".m3u8") else "media"
                ) if "/session/" in self.path else "setup"
                key = f"{kind}_{self.status_seen or 'aborted'}"
                elapsed = round((time.monotonic() - start) * 1000)
                with metrics_lock:
                    item = metrics.setdefault(key, {"count": 0, "maxMs": 0})
                    item["count"] += 1
                    item["maxMs"] = max(item["maxMs"], elapsed)

        def get_media(self):
            if self.path == "/":
                self.reply(Upstream(200, "text/html; charset=utf-8", page.encode()))
            elif self.path == "/hls.js":
                self.reply(Upstream(200, "application/javascript", hls_js))
            else:
                super().get_media()

    with BoundedServer(("127.0.0.1", 0), MediaService(owner_verifier=fixture_owner)) as server:
        server.RequestHandlerClass = ProbeHandler
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            script = Path(__file__).with_name("live_browser.cjs")
            hold = int(os.environ.get("ONETUBE_LIVE_HOLD_SECONDS", "15"))
            seeks = int(os.environ.get("ONETUBE_LIVE_SEEK_COUNT", "2"))
            renew = os.environ.get("ONETUBE_LIVE_RENEW", "0")
            browsers = os.environ.get("ONETUBE_LIVE_BROWSERS", "Edge,Firefox")
            recover = os.environ.get("ONETUBE_LIVE_RECOVER", "0")
            targets = os.environ.get("ONETUBE_LIVE_SEEK_TARGETS", "")
            if targets:
                seeks = len(targets.split(","))
            result = subprocess.run(
                ["node", str(script), str(server.server_port), str(hold), str(seeks), renew, browsers, recover, targets],
                timeout=hold + 80 * seeks + 190, check=False,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            reports = [json.loads(line) for line in result.stdout.splitlines() if line.startswith("{")]
            for report in reports:
                print(json.dumps(report), flush=True)
            with metrics_lock:
                print(json.dumps({"relay": metrics}), flush=True)
            if {item.get("browser") for item in reports} != set(browsers.split(",")):
                print("Browser reports missing.", flush=True)
                return 1
            return result.returncode or int(not all(item.get("passed") is True for item in reports))
        finally:
            server.shutdown()
            thread.join(5)


if __name__ == "__main__":
    raise SystemExit(main())
