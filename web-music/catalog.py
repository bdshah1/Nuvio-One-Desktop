"""Bounded guest music catalog. Provider URLs stay behind signed artwork references."""
import base64
from collections import OrderedDict
import hashlib
import hmac
import json
import os
from pathlib import Path
import random
import re
import secrets
import time
import threading
from urllib.parse import urlsplit

from media_service import ServiceError, VIDEO_ID, PinnedHttps, upstream_error

ART_HOSTS = frozenset({"i.ytimg.com", "i9.ytimg.com", "yt3.ggpht.com", "lh3.googleusercontent.com", "lh4.googleusercontent.com", "lh5.googleusercontent.com", "lh6.googleusercontent.com", "yt3.googleusercontent.com", "i.scdn.co", "mosaic.scdn.co"})
ID = re.compile(r"[A-Za-z0-9_-]{3,160}")
MAX_CATALOG_RESPONSE = 8 * 1024 * 1024
ALBUM_YEAR_CACHE_LIMIT = 512
ALBUM_YEAR_CACHE_SECONDS = 86400
ALBUM_YEAR_BATCH = 4


def radio_options(data):
    options = {}
    for key in ("latest", "shuffle"):
        value = data.get(key, False)
        if type(value) is not bool:
            raise ServiceError(400, "invalid_radio_request")
        if value:
            options[key] = value
    return options

def long_radio_track(track):
    # Prefer individual recordings in a radio rotation. Keep longer works
    # available, particularly for classical, ambient and spoken genres.
    return (track.get("duration") or 0)>15*60

def text(value, limit=220):
    return value.strip()[:limit] if isinstance(value, str) else ""

def release_year(value):
    if type(value) is int:
        value=str(value)
    return value if isinstance(value,str) and re.fullmatch(r"[0-9]{4}",value) else None


def album_id(value):
    return bool(isinstance(value,str) and value.startswith("MPRE") and ID.fullmatch(value))


def names(value):
    if isinstance(value, dict):
        return text(value.get("name"))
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
        self._bollywood_cache = None
        self._bollywood_lock = threading.Lock()
        self._album_years = OrderedDict()
        self._year_lock = threading.Lock()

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
            if not artist:
                result["artist"]=names(item.get("artist"))
            duration=item.get("duration_seconds")
            if not isinstance(duration,int) or not 0 < duration < 14400:
                parts=text(item.get("duration") or item.get("length"),20).split(":")
                duration=sum(int(p)*60**i for i,p in enumerate(reversed(parts))) if 2<=len(parts)<=3 and all(p.isdecimal() and len(p)<4 for p in parts) else None
            album=item.get("album")
            track={**result,"kind":"song","id":video_id,"duration":duration,"album":text(album.get("name")) if isinstance(album,dict) else text(album)}
            album_key=album.get("id") if isinstance(album,dict) else None
            year=release_year(item.get("year"))
            if album_id(album_key):
                track["albumId"]=album_key
                if year:
                    self.remember_year(album_key,year)
                else:
                    _,year=self.cached_year(album_key)
            if year:
                track["year"]=year
            return track
        browse=item.get("browseId") or item.get("playlistId")
        kind=item.get("resultType") or fallback
        if isinstance(browse,str) and ID.fullmatch(browse):
            if browse.startswith("MPRE"): kind="album"
            elif browse.startswith("UC"): kind="artist"
            elif kind not in ("album","artist"): kind="playlist"
            card={**result,"id":browse,"kind":kind}
            if kind=="album":
                year=release_year(item.get("year"))
                if year and album_id(browse):
                    self.remember_year(browse,year)
                elif album_id(browse):
                    _,year=self.cached_year(browse)
                if year:
                    card["year"]=year
            return card
        return None

    def shelf(self,title,items,kind=None):
        if not isinstance(items,list): return {"title":title,"items":[]}
        return {"title":text(title,120),"items":[card for x in items[:100] if (card:=self.card(x,kind)) is not None]}

    def radio_tracks(self, items):
        if not isinstance(items,list):
            return []
        cards=[]
        for item in items[:100]:
            if not isinstance(item,dict) or item.get("isAvailable") is False:
                continue
            card=self.card(item)
            if card and card["kind"]=="song":
                cards.append(card)
        return sorted(cards,key=long_radio_track)

    def radio_genre_tracks(self,client,params):
        from ytmusicapi.parsers.browsing import parse_mixed_content
        from ytmusicapi.parsers.explore import SECTION_LIST, SINGLE_COLUMN_TAB, nav

        # get_mood_playlists in 1.12.4 assumes playlist-only renderer shapes.
        # Native genre pages mix songs, videos, albums and curated playlists.
        raw=client._send_request("browse",{"browseId":"FEmusic_moods_and_genres_category","params":params})
        rows=parse_mixed_content(nav(raw,SINGLE_COLUMN_TAB+SECTION_LIST))
        tracks=[track for row in rows if row.get("title")=="Songs"
                for track in self.radio_tracks(row.get("contents"))]
        if tracks:
            return tracks[:12]
        playlists=[card for row in rows for card in self.shelf(row.get("title"),row.get("contents"),"playlist")["items"]
                   if card["kind"]=="playlist" and card["id"].removeprefix("VL").startswith("RDCLAK")]
        if not playlists:
            return []
        playlist=secrets.choice(playlists[:10])
        result=client.get_playlist(playlist["id"].removeprefix("VL"),limit=12)
        return self.radio_tracks(result.get("tracks"))

    def radio_prompt_tracks(self,client,prompt):
        from ytmusicapi.exceptions import YTMusicError

        def match_key(value):
            return re.sub(r"[\W_]+","",value.casefold())

        parts=[value.strip() for value in re.split(r"[+,]",prompt)]
        if 2<=len(parts)<=3 and all(parts):
            # Separate explicit artist names when the catalog confirms them.
            # Commas and plus signs also appear in mood prompts, so search the
            # whole prompt if any part cannot be matched to an artist credit.
            matched=[]
            for part in parts:
                tracks=self.radio_tracks(client.search(part,filter="songs",limit=12))
                key=match_key(part)
                track=next((item for item in tracks if item["id"] not in {row["id"] for row in matched}
                            and any(match_key(name)==key for name in item["artist"].split(", "))),None)
                if not track:
                    break
                matched.append(track)
            if len(matched)==len(parts):
                return matched

        # Exact genre/mood editorial collections contain individual tracks
        # matched to the topic, unlike song search which may rank long DJ
        # compilations or songs sharing the requested words first.
        tracks=[]
        try:
            results=client.search(prompt,filter="featured_playlists",limit=10)
            key=match_key(prompt)
            collection=next((card for card in self.shelf("Radio",results,"playlist")["items"]
                             if card["kind"]=="playlist" and card["id"].removeprefix("VL").startswith("RDCLAK")
                             and match_key(card["title"])==key),None)
            if collection:
                result=client.get_playlist(collection["id"].removeprefix("VL"),limit=12)
                tracks=self.radio_tracks(result.get("tracks"))
        except (YTMusicError,OSError,KeyError,TypeError,IndexError,ValueError,ServiceError):
            pass
        if not tracks:
            tracks=self.radio_tracks(client.search(prompt,filter="songs",limit=12))
        return [track for track in tracks if not long_radio_track(track)] or tracks

    def radio(self, data):
        from ytmusicapi.exceptions import YTMusicError

        def ids(key, limit, pattern):
            values=data.get(key,[])
            if not isinstance(values,list) or len(values)>limit or any(not isinstance(x,str) or not pattern.fullmatch(x) for x in values):
                raise ServiceError(400,"invalid_radio_request")
            return list(dict.fromkeys(values))

        prompt=data.get("prompt","")
        surprise=data.get("surprise",False)
        options=radio_options(data)
        latest=options.get("latest",False)
        shuffle=options.get("shuffle",False)
        year=time.gmtime().tm_year

        def recent(track):
            release=release_year(track.get("year"))
            return release is not None and year-2<=int(release)<=year
        if not isinstance(prompt,str) or len(prompt)>120 or type(surprise) is not bool:
            raise ServiceError(400,"invalid_radio_request")
        prompt=prompt.strip()
        artists=ids("artistIds",3,re.compile(r"UC[A-Za-z0-9_-]{22}"))
        seeds=ids("seedIds",3,VIDEO_ID)
        excluded=set(ids("excludeIds",100,VIDEO_ID))
        if not (prompt or artists or seeds or surprise):
            raise ServiceError(400,"invalid_radio_request")

        client=self.client_factory()
        failures=(YTMusicError,OSError,KeyError,TypeError,IndexError,ValueError,ServiceError)
        artist_names=[]
        seed_tracks=[]
        if not seeds:
            try:
                for artist_id in artists:
                    try:
                        artist=client.get_artist(artist_id)
                        name=text(artist.get("name"))
                        if name:
                            artist_names.append(name)
                        tracks=self.radio_tracks(artist.get("songs",{}).get("results"))
                        if not tracks:
                            tracks=self.radio_tracks(artist.get("videos",{}).get("results"))
                        if tracks:
                            if shuffle:
                                anchors=[track for track in tracks[:8] if not long_radio_track(track)]
                                random.shuffle(anchors)
                                tracks=anchors+[track for track in tracks if track not in anchors]
                            seed_tracks.append(tracks[0])
                            # One selected artist gets additional anchor songs
                            # to provide fresh mixes on subsequent radio rounds.
                            if len(artists)==1 and not prompt:
                                seed_tracks.extend(tracks[1:3])
                    except failures:
                        continue
                candidates=[]
                if surprise and not prompt and not artists:
                    categories=client.get_mood_categories()
                    options=[x for x in categories.get("Genres",[])
                             if isinstance(x,dict) and text(x.get("title"),120) and isinstance(x.get("params"),str)]
                    if not options:
                        raise ServiceError(422,"radio_no_tracks")
                    genre=secrets.choice(options)
                    prompt=text(genre["title"],120)
                    try:
                        candidates=self.radio_genre_tracks(client,genre["params"])
                    except failures:
                        pass
                if prompt and len(seed_tracks)<3:
                    if not candidates:
                        candidates=self.radio_prompt_tracks(client,prompt)
                    if shuffle and candidates:
                        # Retain the strongest match and vary the other anchors
                        # so restarting changes recommendations as well as order.
                        alternate=candidates[1:]
                        random.shuffle(alternate)
                        candidates=[candidates[0],*alternate]
                    # Anchor the most relevant result, then favour different
                    # artists before filling unused slots with other songs.
                    names_seen={track["artist"].casefold() for track in seed_tracks}
                    for track in candidates:
                        if len(seed_tracks)>=3:
                            break
                        key=track["artist"].casefold()
                        if key not in names_seen:
                            seed_tracks.append(track)
                            names_seen.add(key)
                    for track in candidates:
                        if len(seed_tracks)>=3:
                            break
                        if track not in seed_tracks:
                            seed_tracks.append(track)
            except failures:
                if not seed_tracks:
                    raise upstream_error("catalog_unavailable") from None
            if latest:
                # Ordinary artist and mood results often lead with all-time
                # favourites. Add fresh search anchors before expanding radio.
                query=" ".join([prompt,*artist_names]).strip()
                if query:
                    try:
                        fresh=self.radio_tracks(client.search(f"{query[:120]} new music {year}",filter="songs",limit=12))
                        candidates=[track for track in fresh if not long_radio_track(track) and
                                    (not track.get("year") or recent(track))]
                        candidates.sort(key=recent,reverse=True)
                        seed_tracks=candidates[:2]+seed_tracks
                    except failures:
                        pass
            seeds=list(dict.fromkeys(track["id"] for track in seed_tracks))[:3]
            if not seeds:
                raise ServiceError(422,"radio_no_tracks")

        pools=[]
        for seed in seeds:
            try:
                response=client.get_watch_playlist(videoId=seed,radio=True,limit=25)
                cards=self.radio_tracks(response.get("tracks"))
                if latest:
                    cards=[card for card in cards if recent(card)]
                if shuffle:
                    random.shuffle(cards)
                pools.append(iter(cards))
            except failures:
                continue
        if not pools:
            raise upstream_error("catalog_unavailable")

        # Interleave native radio results so a multi-artist station remains
        # balanced. Suppress repeat video identities across all pools and
        # successive batches without a server-side station or user history.
        tracks=[]
        limit=75 if latest or shuffle else 40
        while pools and len(tracks)<limit:
            active=[]
            for pool in pools:
                for card in pool:
                    if card["id"] not in excluded:
                        tracks.append(card)
                        excluded.add(card["id"])
                        active.append(pool)
                        break
                if len(tracks)>=limit:
                    break
            pools=active
        if latest:
            tracks.sort(key=lambda track: (-int(track["year"]),long_radio_track(track)))
        else:
            tracks.sort(key=long_radio_track)
        tracks=tracks[:40]
        if latest and shuffle:
            random.shuffle(tracks)
            tracks.sort(key=long_radio_track)
        title=prompt or ", ".join(artist_names) or "Radio"
        return {"rows":[{"title":text(title,120),"items":tracks}],"seedIds":seeds,"options":options}

    def bollywood(self):
        from ytmusicapi.exceptions import YTMusicError
        cached=self._bollywood_cache
        if cached and time.monotonic()<cached[0]:
            return cached[1]
        if not self._bollywood_lock.acquire(False):
            if cached:
                return cached[1]
            raise ServiceError(429, "catalog_busy")
        try:
            cached=self._bollywood_cache
            if cached and time.monotonic()<cached[0]:
                return cached[1]
            page=self.bollywood_feed(self.client_factory())
            self._bollywood_cache=(time.monotonic()+300,page)
            return page
        except (OSError, YTMusicError, KeyError, TypeError, IndexError, ValueError):
            raise upstream_error("catalog_unavailable") from None
        finally:
            self._bollywood_lock.release()

    def bollywood_feed(self, client):
        from ytmusicapi.exceptions import YTMusicError
        from ytmusicapi.parsers.browsing import parse_mixed_content
        from ytmusicapi.parsers.explore import CAROUSEL_TITLE, SECTION_LIST, SINGLE_COLUMN_TAB, nav

        # The genre includes regional music and community playlists. Only use
        # the official featured editorial collections for this Bollywood page.
        params=next((item["params"] for items in client.get_mood_categories().values()
                     for item in items if item["title"]=="Bollywood & Indian"), None)
        if not params:
            raise upstream_error("catalog_unavailable")
        raw=client._send_request("browse", {"browseId":"FEmusic_moods_and_genres_category", "params":params})
        sections=nav(raw, SINGLE_COLUMN_TAB+SECTION_LIST)
        featured=[section for section in sections if nav(section.get("musicCarouselShelfRenderer", {}),
                  [*CAROUSEL_TITLE, "text"], True)=="Featured playlists"]
        cards=[card for row in parse_mixed_content(featured)
               for card in self.shelf(row.get("title"), row.get("contents"), "playlist")["items"]
               if card["kind"]=="playlist" and card["id"].removeprefix("VL").startswith("RDCLAK")]
        if not cards:
            raise upstream_error("catalog_unavailable")

        def title_key(title):
            return re.sub(r"[^a-z0-9]+", "", title.casefold())

        editorial={title_key(card["title"]):card for card in cards}
        def collections(titles):
            return [editorial[key] for title in titles if (key:=title_key(title)) in editorial]

        trending=collections(("Bollywood Hitlist", "New Music Hindi", "Bollywood Essentials"))
        classics=collections(("Bollywood Retro Essentials", "70s Bollywood", "80s Bollywood", "90s Bollywood"))
        moods=collections(("Bollywood Party", "Bollywood Dance Hitlist", "Bollywood Romance Hitlist",
                           "Bollywood Romantic Moments", "90s Bollywood Romance", "Bollywood Retro Romance",
                           "90s Bollywood Dance", "Bollywood Heartbreak", "Bollywood Sufi Essentials",
                           "Feelin' Good: Bollywood", "Bollywood Lo-Fi"))

        # Fill the early and 2000s eras missing from the native genre with
        # verified label playlists, plus the broader Hindi weekly chart.
        for destination, playlist_id, publisher in (
            (trending, "PL4fGSI1pDJn5RgLW0Sb_zECecWdH_4zOX", "YouTube Charts"),
            (classics, "PL4OqLl4qvLkdQTiKk4Pgd06L7691ca69Y", "Shemaroo Filmi Gaane"),
            (classics, "PL4OqLl4qvLkfnppFj1GAqmKEVh-1aHWyo", "Shemaroo Filmi Gaane"),
            (classics, "PLcVfz1-_0rj8eivW9paKkZRbtnosWpgPZ", "YRF"),
        ):
            try:
                playlist=client.get_playlist(playlist_id, limit=1)
                card=self.card({**playlist, "playlistId":playlist_id, "author":publisher}, "playlist")
                if card:
                    destination.append(card)
            except (ServiceError, OSError, YTMusicError, KeyError, TypeError, IndexError, ValueError):
                # An unavailable supplemental collection should not hide the genre.
                continue

        rows=[{"title":title,"items":items} for title,items in (
            ("New & Trending",trending),("Classics",classics),("Moods",moods)) if items]
        if not rows:
            raise upstream_error("catalog_unavailable")
        return {"rows":rows}

    def remember_year(self, key, year):
        with self._year_lock:
            expiry=time.monotonic()+(ALBUM_YEAR_CACHE_SECONDS if year else 600)
            self._album_years[key]=(expiry,year)
            self._album_years.move_to_end(key)
            while len(self._album_years)>ALBUM_YEAR_CACHE_LIMIT:
                self._album_years.popitem(last=False)

    def cached_year(self, key):
        with self._year_lock:
            cached=self._album_years.get(key)
            if cached and cached[0]>time.monotonic():
                self._album_years.move_to_end(key)
                return True,cached[1]
            return False,None

    def album_years(self, keys):
        from ytmusicapi.exceptions import YTMusicError

        if not isinstance(keys,list) or not 1<=len(keys)<=ALBUM_YEAR_BATCH or any(not album_id(key) for key in keys):
            raise ServiceError(400,"invalid_music_albums")
        years={}
        client=None
        for key in dict.fromkeys(keys):
            found,year=self.cached_year(key)
            if not found:
                try:
                    if client is None:
                        client=self.client_factory()
                    year=release_year(client.get_album(key).get("year"))
                except (OSError,ServiceError):
                    # Background enrichment yields on upstream failure.
                    break
                except (YTMusicError, KeyError, TypeError, IndexError, ValueError):
                    continue
                self.remember_year(key,year)
            if year:
                years[key]=year
        return {"years":years}

    def page(self,data):
        action=data.get("action")
        if action=="local": return {"rows":[{"title":"Your music","items":self.local_tracks()}]}
        if action=="bollywood": return self.bollywood()
        if action=="radio": return self.radio(data)
        if action=="album-years": return self.album_years(data.get("ids"))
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
                year=release_year(result.get("year"))
                self.remember_year(item_id,year)
                shelf=self.shelf(result.get("title","Album"),result.get("tracks"))
                for track in shelf["items"]:
                    if track["kind"]=="song":
                        track["albumId"]=item_id
                        track["album"]=track.get("album") or shelf["title"]
                        if year:
                            track["year"]=year
                return {"rows":[shelf]}
            if kind=="playlist":
                # Fetch one extra source row to identify the bounded copy
                # limit. Keep duplicate recording identities and their order.
                result=client.get_playlist(item_id.removeprefix("VL"),limit=501)
                tracks=result.get("tracks")
                if not isinstance(tracks,list):
                    raise upstream_error("catalog_unavailable")
                declared=result.get("trackCount")
                source_count=max(len(tracks),declared) if type(declared) is int and declared>=0 else len(tracks)
                cards=[]
                for item in tracks[:500]:
                    card=self.card(item) if isinstance(item,dict) else None
                    if card and card["kind"]=="song":
                        cards.append(card)
                return {"rows":[{"title":text(result.get("title","Playlist"),120),"items":cards}],
                        "sourceCount":source_count,"truncated":source_count>len(tracks[:500]),
                        "unavailableCount":len(tracks[:500])-len(cards)}
            if kind=="artist" and item_id.startswith("UC"):
                result=client.get_artist(item_id)
                return {"rows":[self.shelf(k.title(),result.get(k,{}).get("results"),"album" if k in ("albums","singles") else None) for k in ("songs","albums","singles","videos") if isinstance(result.get(k),dict)]}
            raise ServiceError(400,"invalid_collection")
        raise ServiceError(404,"unknown_catalog_action")
