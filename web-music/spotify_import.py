"""Spotify metadata/matching only. No download method is invoked."""
import csv
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from difflib import SequenceMatcher
from urllib.parse import urlsplit

from media_service import ServiceError
from catalog import text

LIMIT=50

def spotify_url(value):
    if not isinstance(value,str) or len(value)>512:raise ServiceError(400,"invalid_spotify_link")
    parsed=urlsplit(value.strip())
    match=re.fullmatch(r"/(?:intl-[a-z]{2}(?:-[A-Za-z]{2})?/)?(track|album|playlist)/([A-Za-z0-9]{22})/?",parsed.path)
    if parsed.scheme!="https" or parsed.netloc!="open.spotify.com" or not match:raise ServiceError(400,"invalid_spotify_link")
    return f"https://open.spotify.com/{match.group(1)}/{match.group(2)}"

def secret(name):
    path=os.environ.get(name)
    return Path(path).read_text(encoding="utf-8").strip() if path else ""

def spotdl_tracks(link):
    # SpotDL 4.6 uses its guest metadata client by default. Explicitly configured
    # official credentials remain supported and must be supplied as a pair.
    if bool(os.environ.get("MUSIC_SPOTIFY_CLIENT_ID_FILE")) != bool(os.environ.get("MUSIC_SPOTIFY_CLIENT_SECRET_FILE")):
        raise ServiceError(503,"spotify_import_requires_configuration")
    try:
        result=subprocess.run([sys.executable, str(Path(__file__).resolve()), spotify_url(link)], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=25, check=True)
        if len(result.stdout)>128*1024:raise ValueError()
        rows=json.loads(result.stdout)
        if not isinstance(rows,list):raise ValueError()
        return rows[:LIMIT+1]
    except (OSError,ValueError,subprocess.SubprocessError):raise ServiceError(502,"spotify_metadata_unavailable") from None

def metadata_worker(link):
    # A fresh process avoids reusing spotDL's singleton and credential cache.
    # The metadata helper does not instantiate the downloader or resolve audio.
    from spotdl.utils.spotify import SpotifyClient
    from spotdl.utils.search import get_simple_songs
    client_id=secret("MUSIC_SPOTIFY_CLIENT_ID_FILE")
    client_secret=secret("MUSIC_SPOTIFY_CLIENT_SECRET_FILE")
    official=bool(os.environ.get("MUSIC_SPOTIFY_CLIENT_ID_FILE") or os.environ.get("MUSIC_SPOTIFY_CLIENT_SECRET_FILE"))
    if official and (not client_id or not client_secret):raise ValueError("Incomplete official API configuration")
    SpotifyClient.init(client_id=client_id,client_secret=client_secret,user_auth=False,no_cache=True,headless=True,use_official_api=official,max_retries=0)
    songs=get_simple_songs([spotify_url(link)],use_ytm_data=False,playlist_numbering=True)
    return [{"title":text(song.name),"artist":text(", ".join(song.artists)),"spotifyId":text(song.song_id,80),"duration":song.duration} for song in songs[:LIMIT+1]]

def pasted_tracks(value):
    if not isinstance(value,str) or len(value)>3000:raise ServiceError(400,"invalid_track_list")
    if value.lstrip().startswith("[") or value.lstrip().startswith("{"):
        try:
            data=json.loads(value);data=data.get("songs") if isinstance(data,dict) else data
            if not isinstance(data,list):raise ValueError()
            return [{"title":x.get("name") or x.get("title"),"artist":", ".join(x.get("artists",[])) if isinstance(x.get("artists"),list) else x.get("artist"),"spotifyId":x.get("song_id"),"duration":x.get("duration")} for x in data[:LIMIT+1] if isinstance(x,dict)]
        except (ValueError,TypeError):raise ServiceError(400,"invalid_track_list") from None
    rows=list(csv.reader(io.StringIO(value)))[:LIMIT+2]
    if rows and rows[0] and rows[0][0].strip().lower() in ("title","track","track name","name"):rows=rows[1:]
    return [{"title":row[0],"artist":row[1] if len(row)>1 else ""} for row in rows[:LIMIT+1] if row and row[0].strip()]

def normalize(value):return " ".join(re.findall(r"\w+",text(value).casefold()))

def match_score(row,card):
    title=SequenceMatcher(None,normalize(row.get("title")),normalize(card.get("title"))).ratio()
    artist=SequenceMatcher(None,normalize(row.get("artist")),normalize(card.get("artist"))).ratio() if row.get("artist") else .5
    duration=row.get("duration");actual=card.get("duration")
    if isinstance(duration,(int,float)) and isinstance(actual,(int,float)) and abs(duration-actual)>8:return 0
    return round(title*.65+artist*.35,3)

def import_tracks(data,catalog,spotify=spotdl_tracks):
    action=data.get("action")
    if action=="spotify": rows=spotify(spotify_url(data.get("link")))
    elif action=="paste": rows=pasted_tracks(data.get("text"))
    else:raise ServiceError(400,"unknown_import_action")
    # Return a bounded ordered list and make a longer import explicit.
    if not rows:raise ServiceError(400,"empty_import")
    return {"truncated":len(rows)>LIMIT,"tracks":[{"title":text(x.get("title")),"artist":text(x.get("artist")),"spotifyId":text(x.get("spotifyId"),80),"duration":x.get("duration") if isinstance(x.get("duration"),(int,float)) else None} for x in rows[:LIMIT] if text(x.get("title"))]}

def match_track(data,catalog):
    title=text(data.get("title"),120);artist=text(data.get("artist"),100)
    if not title:raise ServiceError(400,"invalid_track")
    query=f"{title} {artist}".strip()
    rows=catalog.page({"action":"search","query":query,"kind":"songs"})["rows"]
    cards=[card for row in rows for card in row["items"] if card.get("kind")=="song"]
    ranked=sorted(({"track":card,"score":match_score(data,card)} for card in cards),key=lambda row:-row["score"])
    return {"matches":ranked[:5],"confidence":"found" if ranked and ranked[0]["score"]>=.90 else "review" if ranked and ranked[0]["score"]>=.65 else "missing"}

if __name__=="__main__":
    # Reserve stdout for the bounded result; provider diagnostics go to stderr.
    with redirect_stdout(sys.stderr):
        rows=metadata_worker(sys.argv[1])
    print(json.dumps(rows,allow_nan=False))
