"""Bounded guest music catalog. Provider URLs stay behind signed artwork references."""
import base64
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import time
from urllib.parse import urlsplit

from media_service import ServiceError, VIDEO_ID, PinnedHttps, upstream_error

ART_HOSTS = frozenset({"i.ytimg.com", "i9.ytimg.com", "yt3.ggpht.com", "lh3.googleusercontent.com", "lh4.googleusercontent.com", "lh5.googleusercontent.com", "lh6.googleusercontent.com", "yt3.googleusercontent.com", "i.scdn.co", "mosaic.scdn.co"})
ID = re.compile(r"[A-Za-z0-9_-]{3,160}")
MAX_CATALOG_RESPONSE = 8 * 1024 * 1024

def text(value, limit=220):
    return value.strip()[:limit] if isinstance(value, str) else ""

def names(value):
    return text(", ".join(text(x.get("name")) for x in value[:8] if isinstance(x, dict))) if isinstance(value, list) else text(value)

def artwork_url(value):
    if not isinstance(value, str) or len(value) > 1000 or "\\" in value or any(ord(c) < 33 or ord(c) > 126 for c in value):
        raise ServiceError(400, "invalid_artwork")
    try:
        parsed = urlsplit(value)
        if parsed.scheme != "https" or parsed.netloc not in ART_HOSTS or parsed.fragment or not parsed.path.startswith("/"):
            raise ValueError()
    except ValueError:
        raise ServiceError(400, "invalid_artwork") from None
    return parsed

class Artwork:
    def __init__(self):
        path=os.environ.get("MUSIC_ARTWORK_KEY_FILE")
        self.key = Path(path).read_bytes() if path else secrets.token_bytes(32)
        if not 32<=len(self.key)<=256:raise ValueError("Invalid artwork key")

    def ref(self, url):
        try: artwork_url(url)
        except ServiceError: return None
        data = base64.urlsafe_b64encode(url.encode()).decode().rstrip("=")
        signature = hmac.new(self.key, data.encode(), hashlib.sha256).hexdigest()[:32]
        return f"/music/web/artwork/{data}_{signature}"

    def get(self, ref):
        data, sep, signature = ref.rpartition("_")
        if not sep or len(ref) > 2048 or not hmac.compare_digest(signature, hmac.new(self.key, data.encode(), hashlib.sha256).hexdigest()[:32]):
            raise ServiceError(404, "artwork_unavailable")
        try: parsed = artwork_url(base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode())
        except (ValueError, UnicodeError): raise ServiceError(404, "artwork_unavailable") from None
        conn = PinnedHttps(parsed.hostname, timeout=6)
        try:
            conn.request("GET", parsed.path + ("?"+parsed.query if parsed.query else ""), headers={"Accept":"image/jpeg,image/png,image/webp", "Accept-Encoding":"identity"})
            with conn.getresponse() as response:
                if response.status != 200 or response.getheader("Content-Encoding", "identity").lower() != "identity":
                    raise upstream_error("artwork_unavailable")
                data = response.read(1_000_001)
                mime = response.getheader("Content-Type", "").split(";")[0].lower()
                valid = (mime == "image/jpeg" and data.startswith(b"\xff\xd8\xff")) or (mime == "image/png" and data.startswith(b"\x89PNG\r\n\x1a\n")) or (mime == "image/webp" and data[:4] == b"RIFF" and data[8:12] == b"WEBP")
                if len(data)>1_000_000 or not valid: raise upstream_error("artwork_unavailable")
                return mime, data
        finally: conn.close()

class Catalog:
    def __init__(self, artwork, client_factory=None, local_tracks=lambda: []):
        self.artwork = artwork
        self.local_tracks = local_tracks
        self.client_factory = client_factory or self.new_client

    @staticmethod
    def new_client():
        import requests
        from ytmusicapi import YTMusic
        class BoundedSession(requests.Session):
            def request(self, method, url, **kwargs):
                parsed=urlsplit(url)
                if parsed.scheme!="https" or parsed.netloc not in ("music.youtube.com","www.youtube.com","youtubei.googleapis.com"):
                    raise upstream_error("catalog_destination_denied")
                kwargs.update(timeout=(5,8),allow_redirects=False,stream=True)
                response=super().request(method,url,**kwargs)
                content=bytearray()
                try:
                    for chunk in response.iter_content(65536):
                        content.extend(chunk)
                        if len(content)>MAX_CATALOG_RESPONSE:raise upstream_error("catalog_response_too_large")
                    response._content=bytes(content); response._content_consumed=True
                    return response
                finally:response.close()
        session=BoundedSession(); session.trust_env=False
        return YTMusic(requests_session=session)

    def card(self, item, fallback=None):
        if not isinstance(item, dict): return None
        title=text(item.get("title") or item.get("artist") or item.get("name"))
        if not title: return None
        artist=names(item.get("artists") or item.get("author"))
        thumbnails=item.get("thumbnails") or item.get("thumbnail")
        art=None
        if isinstance(thumbnails,list):
            for candidate in reversed(thumbnails[:8]):
                if isinstance(candidate,dict) and (art:=self.artwork.ref(candidate.get("url"))): break
        result={"provider":"youtube", "title":title, "artist":artist, "artwork":art}
        video_id=item.get("videoId")
        if isinstance(video_id,str) and VIDEO_ID.fullmatch(video_id):
            duration=item.get("duration_seconds")
            if not isinstance(duration,int) or not 0 < duration < 14400:
                parts=text(item.get("duration"),20).split(":")
                duration=sum(int(p)*60**i for i,p in enumerate(reversed(parts))) if 2<=len(parts)<=3 and all(p.isdecimal() and len(p)<4 for p in parts) else None
            album=item.get("album")
            return {**result,"kind":"song","id":video_id,"duration":duration,"album":text(album.get("name")) if isinstance(album,dict) else text(album)}
        browse=item.get("browseId") or item.get("playlistId")
        kind=item.get("resultType") or fallback
        if isinstance(browse,str) and ID.fullmatch(browse):
            if browse.startswith("MPRE"): kind="album"
            elif browse.startswith("UC"): kind="artist"
            elif kind not in ("album","artist"): kind="playlist"
            return {**result,"id":browse,"kind":kind}
        return None

    def shelf(self,title,items,kind=None):
        if not isinstance(items,list): return {"title":title,"items":[]}
        return {"title":text(title,120),"items":[card for x in items[:100] if (card:=self.card(x,kind)) is not None]}

    def page(self,data):
        action=data.get("action")
        if action=="local": return {"rows":[{"title":"Your music","items":self.local_tracks()}]}
        client=self.client_factory()
        if action=="search":
            query=text(data.get("query"),120)
            kind=data.get("kind","all")
            if not query or kind not in ("all","songs","albums","artists","playlists","videos"): raise ServiceError(400,"invalid_search")
            results=client.search(query,filter=None if kind=="all" else kind,limit=25)
            rows=[]
            if kind=="all":
                for label,types in (("Songs",("song","video")),("Albums",("album",)),("Artists",("artist",)),("Playlists",("playlist",))):
                    shelf=self.shelf(label,[x for x in results if x.get("resultType") in types]);
                    if shelf["items"]: rows.append(shelf)
            else: rows=[self.shelf(kind.title(),results)]
            owned=[x for x in self.local_tracks() if query.casefold() in (x["title"]+" "+x.get("artist","")).casefold()]
            if owned and kind in ("all","songs"): rows.insert(0,{"title":"Your music","items":owned})
            return {"rows":rows}
        if action=="home":
            rows=[self.shelf(row.get("title","Music"),row.get("contents")) for row in client.get_home(limit=3) if isinstance(row,dict)]
            local=self.local_tracks()
            if local: rows.insert(0,{"title":"Your music","items":local[:24]})
            if not any(x["items"] for x in rows):
                releases=client.get_explore().get("new_releases",[])
                rows=[self.shelf("New releases",releases,"album")]
            return {"rows":rows}
        if action=="explore":
            result=client.get_explore()
            rows=[self.shelf("New releases",result.get("new_releases"),"album")]
            for key,label in (("trending","Trending"),("new_music_videos","Music videos"),("top_songs","Top songs")):
                items=result.get(key)
                if isinstance(items,dict):items=items.get("items")
                if isinstance(items,list):rows.append(self.shelf(label,items))
            return {"rows":rows}
        if action=="detail":
            kind,item_id=data.get("kind"),data.get("id")
            if not isinstance(item_id,str) or not ID.fullmatch(item_id): raise ServiceError(400,"invalid_collection")
            if kind=="album" and item_id.startswith("MPRE"):
                result=client.get_album(item_id)
                return {"rows":[self.shelf(result.get("title","Album"),result.get("tracks"))]}
            if kind=="playlist":
                result=client.get_playlist(item_id.removeprefix("VL"),limit=100)
                return {"rows":[self.shelf(result.get("title","Playlist"),result.get("tracks"))]}
            if kind=="artist" and item_id.startswith("UC"):
                result=client.get_artist(item_id)
                return {"rows":[self.shelf(k.title(),result.get(k,{}).get("results"),"album" if k in ("albums","singles") else None) for k in ("songs","albums","singles","videos") if isinstance(result.get(k),dict)]}
            raise ServiceError(400,"invalid_collection")
        raise ServiceError(404,"unknown_catalog_action")
