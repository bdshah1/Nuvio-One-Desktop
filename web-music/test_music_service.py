import json
import http.client
import os
from pathlib import Path
import subprocess
import shutil
import sys
import tempfile
import time
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import uuid

from catalog import Artwork,Catalog
from media_service import ServiceError,Upstream,PREFIX as MEDIA_PREFIX,MIME_HLS
from music_service import DownloadService,LocalLibrary,MusicService,select_hls,run_probe,server
from spotify_import import import_tracks,match_score,metadata_worker,spotdl_tracks,spotify_url
from youtube_download import validate_source,fetch,supported_formats,separate_selector,download_error
from retained_music import MusicRetention

class CatalogFixture:
    def search(self,query,filter=None,limit=25):
        return [{"resultType":"song","title":"Sample","videoId":"abcdefghijk","artists":[{"name":"Artist"}],"duration":"3:15","thumbnails":[{"url":"https://i.ytimg.com/vi/abcdefghijk/hqdefault.jpg"}]},
                {"resultType":"album","title":"Record","browseId":"MPREalbum","artists":[{"name":"Artist"}]}]

class MusicTests(unittest.TestCase):
    def test_retained_download_is_exact_owned_and_pinned_until_queue_releases(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            retention=MusicRetention(root,limit=1024,profile_limit=1024,reserve=0)
            owner=("account","profile")
            original=root/"original.m4a"
            original.write_bytes(b"0123456789")
            job=SimpleNamespace(id="a"*32,owner=owner,state="ready",kind="music",purpose="download",bytes=10,duration=20,file=original)
            self.assertEqual(retention.retain(job),job.id)
            self.assertTrue(os.path.samefile(original,retention.entries[job.id].file))
            original.unlink()
            with self.assertRaises(ServiceError):retention.lease_many(("account","other"),[job.id])
            entries,release=retention.lease_many(owner,[job.id,job.id])
            entry=entries[job.id]
            self.assertEqual(entry.leases,1)
            retention.delete(owner,job.id)
            self.assertTrue(entry.file.exists())
            self.assertIsNone(retention.receipt(owner,job.id))
            item,file,start,end,partial,done=retention.read(entry,"bytes=2-5")
            self.assertTrue(partial);self.assertEqual(file.read(end-start+1),b"2345")
            file.close();done(item)
            release();release()
            self.assertFalse(entry.file.exists())

    def test_catalog_and_proxy_reference(self):
        artwork=Artwork();catalog=Catalog(artwork,client_factory=CatalogFixture)
        page=catalog.page({"action":"search","query":"Sample","kind":"all"})
        self.assertEqual([r['title'] for r in page['rows']],['Songs','Albums'])
        song=page['rows'][0]['items'][0];self.assertEqual(song['duration'],195)
        self.assertTrue(song['artwork'].startswith('/music/web/artwork/'))
        self.assertIsNone(artwork.ref('https://127.0.0.1/image'))
        with self.assertRaises(ServiceError):artwork.get(song['artwork'].split('/')[-1]+'x')

    def test_song_album_metadata_is_preserved_and_missing_years_are_cached(self):
        client=Mock()
        catalog=Catalog(Artwork(),client_factory=lambda:client)
        album="MPREb_soundtrack"
        song={"videoId":"abcdefghijk","title":"Fixture song","artists":[{"name":"Fixture singer"}],
              "album":{"name":"Fixture film (Original Motion Picture Soundtrack)","id":album},"duration_seconds":240}
        direct=catalog.card({**song,"year":"1998"})
        self.assertEqual((direct["album"],direct["albumId"],direct["year"]),(song["album"]["name"],album,"1998"))
        self.assertEqual(catalog.card(song)["year"],"1998")
        self.assertEqual(catalog.page({"action":"album-years","ids":[album,album]}),{"years":{album:"1998"}})
        client.get_album.assert_not_called()
        english="MPREb_english"
        client.get_album.return_value={"title":"English album","year":"2015","tracks":[{**song,"album":"English album"}]}
        self.assertEqual(catalog.page({"action":"album-years","ids":[english]}),{"years":{english:"2015"}})
        self.assertEqual(catalog.page({"action":"album-years","ids":[english]}),{"years":{english:"2015"}})
        client.get_album.assert_called_once_with(english)
        client.get_album.reset_mock()
        details=catalog.page({"action":"detail","kind":"album","id":english})
        track=details["rows"][0]["items"][0]
        self.assertEqual((track["album"],track["albumId"],track["year"]),("English album",english,"2015"))
        client.get_album.assert_called_once_with(english)
        for ids in ([],["https://example.test"],[english]*5):
            with self.assertRaises(ServiceError):catalog.page({"action":"album-years","ids":ids})

    def test_slow_album_year_lookup_preserves_foreground_catalog_capacity(self):
        entered=threading.Event();resume=threading.Event()
        with tempfile.TemporaryDirectory() as tmp:
            service=MusicService(tmp,owner_verifier=lambda *_:("owner","profile"))
            def catalog_page(data):
                if data["action"]=="album-years":
                    entered.set();resume.wait(4)
                    return {"years":{"MPREfixture":"1998"}}
                return {"rows":[]}
            service.public_catalog.page=catalog_page
            httpd=server(("127.0.0.1",0),service)
            threading.Thread(target=httpd.serve_forever,daemon=True).start()
            profile=str(uuid.uuid4())
            def request(action):
                conn=http.client.HTTPConnection("127.0.0.1",httpd.server_port,timeout=6)
                try:
                    conn.request("POST","/music/web/catalog",json.dumps({"action":action,"profile":1,"profileUuid":profile}),{"Content-Type":"application/json"})
                    response=conn.getresponse();response.read();return response.status
                finally:conn.close()
            status=[]
            lookup=threading.Thread(target=lambda:status.append(request("album-years")),daemon=True)
            try:
                lookup.start();self.assertTrue(entered.wait(3))
                # Both normal slots remain available, and a duplicate optional
                # request yields immediately instead of queuing more work.
                acquired=[service.catalog_slots.acquire(False) for _ in range(2)]
                try:self.assertEqual(acquired,[True,True])
                finally:
                    for held in acquired:
                        if held:service.catalog_slots.release()
                self.assertEqual(request("album-years"),429)
                self.assertEqual(request("search"),200)
            finally:
                resume.set();lookup.join(6);httpd.shutdown();httpd.server_close();service.download.closed.set()
            self.assertEqual(status,[200])

    def test_radio_prompt_uses_native_watch_recommendations_and_excludes_repeats(self):
        def song(index,artist):
            return {"videoId":f"{index:011d}","title":f"Song {index}","artist":artist,"length":"3:15",
                    "thumbnail":[{"url":"https://i.ytimg.com/vi/abcdefghijk/hqdefault.jpg"}]}
        a,b,c,d,e,f=[song(i,name) for i,name in enumerate(("Alpha","Alpha","Beta","Gamma","Delta","Epsilon"))]
        client=Mock()
        client.search.return_value=[a,b,c,d]
        pools={a["videoId"]:[a,e],c["videoId"]:[a,c,f],d["videoId"]:[e,d,{**b,"isAvailable":False}]}
        client.get_watch_playlist.side_effect=lambda videoId,radio,limit:{"tracks":pools[videoId]}
        catalog=Catalog(Artwork(),client_factory=lambda:client)
        result=catalog.page({"action":"radio","prompt":"90s Bollywood romance"})
        self.assertEqual([(call.args[0],call.kwargs) for call in client.search.call_args_list],[
            ("90s Bollywood romance",{"filter":"featured_playlists","limit":10}),
            ("90s Bollywood romance",{"filter":"songs","limit":12})])
        self.assertEqual(result["seedIds"],[a["videoId"],c["videoId"],d["videoId"]])
        items=result["rows"][0]["items"]
        self.assertEqual([x["id"] for x in items],[a["videoId"],c["videoId"],e["videoId"],f["videoId"],d["videoId"]])
        self.assertEqual(items[0]["duration"],195)
        self.assertEqual(items[0]["artist"],"Alpha")
        self.assertTrue(items[0]["artwork"].startswith("/music/web/artwork/"))
        self.assertEqual(client.get_watch_playlist.call_count,3)
        self.assertTrue(all(call.kwargs["radio"] is True and call.kwargs["limit"]==25 for call in client.get_watch_playlist.call_args_list))
        refill=catalog.page({"action":"radio","seedIds":result["seedIds"],"excludeIds":[x["id"] for x in items]})
        self.assertEqual(refill["rows"][0]["items"],[])
        self.assertEqual(client.search.call_count,2)

    def test_radio_latest_uses_fresh_search_seeds_and_filters_by_release_year(self):
        year=time.gmtime().tm_year
        def song(index,release):
            return {"videoId":f"{index:011d}","title":f"Fixture {index}","artist":"Test Artist","year":release}
        newest,recent,old,unknown,future=[song(i,release) for i,release in enumerate((year,year-2,year-3,None,year+1))]
        client=Mock()
        client.search.side_effect=[[],[old],[newest,recent,old]]
        client.get_watch_playlist.return_value={"tracks":[old,unknown,recent,future,newest]}
        catalog=Catalog(Artwork(),client_factory=lambda:client)
        page=catalog.radio({"prompt":"Fixture mood","latest":True})
        self.assertEqual(page["seedIds"][:2],[newest["videoId"],recent["videoId"]])
        client.search.assert_called_with(f"Fixture mood new music {year}",filter="songs",limit=12)
        self.assertEqual([item["id"] for item in page["rows"][0]["items"]],[newest["videoId"],recent["videoId"]])
        self.assertEqual(page["options"],{"latest":True})
        refill=catalog.radio({"seedIds":page["seedIds"],"latest":True,"excludeIds":[newest["videoId"]]})
        self.assertEqual([item["id"] for item in refill["rows"][0]["items"]],[recent["videoId"]])
        for key in ("latest","shuffle"):
            with self.assertRaises(ServiceError):
                catalog.radio({"seedIds":page["seedIds"],key:"true"})

    def test_radio_shuffle_reorders_the_pool_before_cutting_the_batch(self):
        tracks=[{"videoId":f"{i:011d}","title":f"Fixture {i}"} for i in range(45)]
        client=Mock()
        client.get_watch_playlist.return_value={"tracks":tracks}
        catalog=Catalog(Artwork(),client_factory=lambda:client)
        request={"seedIds":[tracks[0]["videoId"]],"excludeIds":[tracks[-1]["videoId"]]}
        with patch("catalog.random.shuffle",side_effect=lambda rows:rows.reverse()):
            result=catalog.radio({**request,"shuffle":True})
        self.assertEqual([item["id"] for item in result["rows"][0]["items"]],
                         [track["videoId"] for track in tracks[-2:3:-1]])
        self.assertEqual(result["options"],{"shuffle":True})

    def test_radio_artist_surprise_and_request_validation(self):
        from ytmusicapi.exceptions import YTMusicUserError
        artist="UC"+"a"*22
        videos=[{"title":f"Track {index}","videoId":f"{index:011d}","artists":[{"name":"Singer"}]} for index in range(60)]
        client=Mock()
        client.get_artist.return_value={"name":"Singer","songs":{"results":videos[:3]}}
        client.get_watch_playlist.return_value={"tracks":videos}
        catalog=Catalog(Artwork(),client_factory=lambda:client)
        result=catalog.page({"action":"radio","artistIds":[artist]})
        self.assertEqual(result["rows"][0]["title"],"Singer")
        self.assertEqual(len(result["rows"][0]["items"]),40)
        self.assertEqual(len(result["seedIds"]),3)
        client.get_artist.assert_called_once_with(artist)
        client.search.assert_not_called()
        from ytmusicapi.parsers.explore import SECTION_LIST, SINGLE_COLUMN_TAB
        client.get_mood_categories.return_value={"Genres":[{"title":"Jazz","params":"jazz-genre"}]}
        raw=[]
        for key in reversed(SINGLE_COLUMN_TAB+SECTION_LIST):
            raw=[raw] if key==0 else {key:raw}
        client._send_request.return_value=raw
        with patch("ytmusicapi.parsers.browsing.parse_mixed_content",return_value=[{"title":"Songs","contents":videos[:3]}]):
            surprise=catalog.page({"action":"radio","surprise":True})
        self.assertEqual(surprise["rows"][0]["title"],"Jazz")
        client._send_request.assert_called_once_with("browse",{"browseId":"FEmusic_moods_and_genres_category","params":"jazz-genre"})
        client.search.assert_not_called()
        client.get_watch_playlist.side_effect=[YTMusicUserError("Unavailable"),{"tracks":videos},YTMusicUserError("Unavailable")]
        partial=catalog.page({"action":"radio","seedIds":result["seedIds"]})
        self.assertEqual(len(partial["rows"][0]["items"]),40)

        for data in ({},{"prompt":"x"*121},{"prompt":42},{"surprise":"yes"},
                     {"artistIds":["UCbad"]},{"seedIds":["bad"]},{"excludeIds":["0"*11]*101,"surprise":True}):
            calls=client.mock_calls[:]
            with self.assertRaises(ServiceError) as error:
                catalog.page({"action":"radio",**data})
            self.assertEqual(error.exception.status,400)
            self.assertEqual(client.mock_calls,calls)

    def test_radio_multiple_artist_names_and_mood_punctuation(self):
        a={"title":"First track","videoId":"aaaaaaaaaaa","artists":[{"name":"Arijit Singh"}]}
        b={"title":"Second track","videoId":"bbbbbbbbbbb","artists":[{"name":"Atif Aslam"}]}
        c={"title":"Third track","videoId":"ccccccccccc","artists":[{"name":"Sonu Nigam"}]}
        client=Mock()
        entries={"Arijit Singh":[a],"Atif Aslam":[b],"Sonu Nigam":[c],"90s Bollywood":[a],"90s Bollywood, romance":[a,b]}
        client.search.side_effect=lambda query,filter,limit:entries[query]
        client.get_watch_playlist.return_value={"tracks":[a,b,c]}
        catalog=Catalog(Artwork(),client_factory=lambda:client)
        page=catalog.page({"action":"radio","prompt":"Arijit Singh + Atif Aslam, Sonu Nigam"})
        self.assertEqual(page["seedIds"],[a["videoId"],b["videoId"],c["videoId"]])
        self.assertEqual([call.args[0] for call in client.search.call_args_list],["Arijit Singh","Atif Aslam","Sonu Nigam"])
        client.search.reset_mock()
        page=catalog.page({"action":"radio","prompt":"90s Bollywood, romance"})
        self.assertEqual(page["seedIds"],[a["videoId"],b["videoId"]])
        self.assertEqual([(call.args[0],call.kwargs["filter"]) for call in client.search.call_args_list],[
            ("90s Bollywood","songs"),("90s Bollywood, romance","featured_playlists"),("90s Bollywood, romance","songs")])
        client.get_watch_playlist.return_value={"tracks":[]}
        page=catalog.page({"action":"radio","seedIds":[a["videoId"]]})
        self.assertEqual(page["rows"][0]["items"],[])

    def test_radio_prefers_exact_editorial_collection_and_individual_recordings(self):
        long={"title":"Nonstop Mix","videoId":"lllllllllll","artist":"DJ","duration":"1:17:52"}
        a={"title":"First song","videoId":"aaaaaaaaaaa","artist":"Singer A","duration":"3:30"}
        b={"title":"Second song","videoId":"bbbbbbbbbbb","artist":"Singer B","duration":"4:15"}
        c={"title":"Third song","videoId":"ccccccccccc","artist":"Singer C","duration":"5:10"}
        client=Mock()
        client.search.return_value=[{"title":"Bollywood Essentials","browseId":"VLRDCLAKother","resultType":"playlist"},
                                    {"title":"Bollywood Party","browseId":"VLRDCLAKparty","resultType":"playlist"}]
        client.get_playlist.return_value={"tracks":[long,a,b,c]}
        client.get_watch_playlist.return_value={"tracks":[long,a,b,c]}
        catalog=Catalog(Artwork(),client_factory=lambda:client)
        page=catalog.page({"action":"radio","prompt":"Bollywood party"})
        self.assertEqual(page["seedIds"],[a["videoId"],b["videoId"],c["videoId"]])
        client.search.assert_called_once_with("Bollywood party",filter="featured_playlists",limit=10)
        client.get_playlist.assert_called_once_with("RDCLAKparty",limit=12)
        self.assertEqual([x["id"] for x in page["rows"][0]["items"]],[a["videoId"],b["videoId"],c["videoId"],long["videoId"]])

        # An unavailable editorial collection falls back to ordinary search;
        # a long-only genre remains playable rather than being filtered out.
        from ytmusicapi.exceptions import YTMusicUserError
        client.get_playlist.side_effect=YTMusicUserError("Unavailable")
        client.search.side_effect=lambda query,filter,limit:client.search.return_value if filter=="featured_playlists" else [long,a,b,c]
        fallback=catalog.page({"action":"radio","prompt":"Bollywood party"})
        self.assertEqual(fallback["seedIds"],[a["videoId"],b["videoId"],c["videoId"]])
        client.search.side_effect=lambda query,filter,limit:[] if filter=="featured_playlists" else [long]
        long_only=catalog.page({"action":"radio","prompt":"Symphonic works"})
        self.assertEqual(long_only["seedIds"],[long["videoId"]])

    def test_bollywood_editorial_collections_and_optional_label_failure(self):
        from ytmusicapi.parsers.explore import CAROUSEL_TITLE, SECTION_LIST, SINGLE_COLUMN_TAB
        from ytmusicapi.exceptions import YTMusicUserError
        from catalog import ID

        def nested(path, value):
            for key in reversed(path):
                value=[value] if key==0 else {key:value}
            return value

        client=Mock()
        client.get_mood_categories.return_value={"Genres":[{"title":"Bollywood & Indian","params":"verified"}]}
        featured={"musicCarouselShelfRenderer":nested(CAROUSEL_TITLE+["text"],"Featured playlists")}
        community={"musicCarouselShelfRenderer":nested(CAROUSEL_TITLE+["text"],"Community playlists")}
        client._send_request.return_value=nested(SINGLE_COLUMN_TAB+SECTION_LIST,[featured,community])
        thumbnail=[{"url":"https://i.ytimg.com/vi/abcdefghijk/hqdefault.jpg"}]
        editorial=[{"title":title,"playlistId":f"RDCLAKfixture{i}","thumbnails":thumbnail}
                   for i,title in enumerate(("Bollywood Hitlist","New Music Hindi","'70s Bollywood","Bollywood Party","Bollywood Romance Hitlist","Punjabi Hits"))]
        def get_playlist(playlist_id, limit):
            self.assertEqual(limit,1)
            self.assertRegex(playlist_id,ID)
            if playlist_id.startswith("PL4OqLl4qvLkfn"):
                raise YTMusicUserError("Unavailable playlist")
            return {"title":"Label collection", "thumbnails":thumbnail}
        client.get_playlist.side_effect=get_playlist
        catalog=Catalog(Artwork(),client_factory=lambda:client)
        with patch("ytmusicapi.parsers.browsing.parse_mixed_content",return_value=[{"title":"Featured playlists","contents":editorial}]) as parse:
            rows=catalog.page({"action":"bollywood"})["rows"]
            self.assertEqual(catalog.page({"action":"bollywood"})["rows"],rows)
            parse.assert_called_once_with([featured])
        self.assertEqual([row["title"] for row in rows],["New & Trending","Classics","Moods"])
        self.assertEqual([len(row["items"]) for row in rows],[3,3,2])
        self.assertNotIn("Punjabi Hits",[card["title"] for row in rows for card in row["items"]])
        self.assertTrue(all(card["artwork"] for row in rows for card in row["items"]))
        client._send_request.assert_called_once_with("browse",{"browseId":"FEmusic_moods_and_genres_category","params":"verified"})
        client._send_request.return_value={}
        broken=Catalog(Artwork(),client_factory=lambda:client)
        with self.assertRaises(ServiceError) as error:
            broken.page({"action":"bollywood"})
        self.assertEqual(error.exception.code,"catalog_unavailable")

    def test_catalog_accepts_larger_but_bounded_responses(self):
        from catalog import MAX_CATALOG_RESPONSE
        with patch("ytmusicapi.YTMusic", side_effect=lambda requests_session: requests_session):
            session = Catalog.new_client()
        response = Mock()
        response.iter_content.return_value = [b"x" * (3 * 1024 * 1024)]
        with patch("requests.Session.request", return_value=response):
            result = session.request("GET", "https://music.youtube.com/fixture")
        self.assertEqual(len(result._content), 3 * 1024 * 1024)
        response.close.assert_called_once()
        response.reset_mock()
        response.iter_content.return_value = [b"x" * (MAX_CATALOG_RESPONSE + 1)]
        with patch("requests.Session.request", return_value=response):
            with self.assertRaises(ServiceError):
                session.request("GET", "https://music.youtube.com/fixture")
        response.close.assert_called_once()

    def test_import_order_and_match(self):
        rows=import_tracks({'action':'paste','text':'title,artist\nFirst,A\nSecond,B'},None)['tracks']
        self.assertEqual([x['title'] for x in rows],['First','Second'])
        self.assertGreater(match_score(rows[0],{'title':'First','artist':'A'}),.9)
        self.assertLess(match_score(rows[0],{'title':'Unrelated','artist':'Z'}),.5)
        with self.assertRaises(ServiceError):spotify_url('http://127.0.0.1/playlist/123')

    def test_spotdl_guest_and_optional_official_client(self):
        link="https://open.spotify.com/playlist/37i9dQZF1E8UXBoz02kGID"
        client=Mock()
        songs=Mock(return_value=[SimpleNamespace(name=f"Song {i}",artists=["Artist"],song_id=str(i),duration=180) for i in range(60)])
        modules={"spotdl.utils.spotify":SimpleNamespace(SpotifyClient=client),"spotdl.utils.search":SimpleNamespace(get_simple_songs=songs)}
        with patch.dict(sys.modules,modules),patch.dict(os.environ,{},clear=True):
            rows=metadata_worker(link)
            self.assertEqual(len(rows),51)
            self.assertEqual([row["title"] for row in rows[:2]],["Song 0","Song 1"])
            client.init.assert_called_once_with(client_id="",client_secret="",user_auth=False,no_cache=True,headless=True,use_official_api=False,max_retries=0)
            songs.assert_called_once_with([link],use_ytm_data=False,playlist_numbering=True)
            imported=import_tracks({"action":"spotify","link":link},None,spotify=lambda _:rows)
            self.assertEqual(len(imported["tracks"]),50)
            self.assertTrue(imported["truncated"])
            with tempfile.TemporaryDirectory() as tmp:
                id_file=Path(tmp)/"client-id";secret_file=Path(tmp)/"client-secret"
                id_file.write_text("test-id");secret_file.write_text("test-secret")
                with patch.dict(os.environ,{"MUSIC_SPOTIFY_CLIENT_ID_FILE":str(id_file),"MUSIC_SPOTIFY_CLIENT_SECRET_FILE":str(secret_file)}):
                    metadata_worker(link)
                client.init.assert_called_with(client_id="test-id",client_secret="test-secret",user_auth=False,no_cache=True,headless=True,use_official_api=True,max_retries=0)
                with patch.dict(os.environ,{"MUSIC_SPOTIFY_CLIENT_ID_FILE":str(id_file)}),patch("spotify_import.subprocess.run") as worker:
                    with self.assertRaises(ServiceError):spotdl_tracks(link)
                    worker.assert_not_called()

    def test_hls_audio_group(self):
        data=b'#EXTM3U\n#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="a",DEFAULT=YES,URI="/audio.m3u8"\n#EXT-X-STREAM-INF:RESOLUTION=640x360,AUDIO="a"\n/small.m3u8\n#EXT-X-STREAM-INF:RESOLUTION=1280x720,AUDIO="a"\n/large.m3u8\n'
        self.assertEqual(select_hls(data,'music','standard'),(360,'/small.m3u8','/audio.m3u8'))
        self.assertEqual(select_hls(data,'onetube','720'),(720,'/large.m3u8','/audio.m3u8'))

    def test_finite_source_validation(self):
        video="abcdefghijk"
        info={"id":video,"is_live":False,"duration":10,"license":"Standard YouTube License","availability":"public"}
        self.assertEqual(validate_source(info,video),10)
        self.assertEqual(validate_source({**info,"license":"Creative Commons Attribution"},video),10)
        self.assertEqual(validate_source({**info,"license":None,"availability":"unlisted"},video),10)
        for changed in ({"id":"otherVideo1"},{"is_live":True},{"duration":0},{"duration":float("inf")}):
            with self.assertRaises(ServiceError):validate_source({**info,**changed},video)
        with tempfile.TemporaryDirectory() as tmp:
            service=DownloadService(Path(tmp)/'jobs',LocalLibrary())
            try:
                with self.assertRaises(ServiceError) as error:
                    service.start(('user','profile'),{'requestId':str(uuid.uuid4()),'provider':'youtube','id':video,'kind':'music','quality':'standard','purpose':'play'})
                self.assertEqual(error.exception.status,400)
            finally:service.closed.set()

    def test_ytdlp_download_accepts_standard_license_video_and_audio(self):
        video="abcdefghijk"
        valid={"format_id":"140","url":"https://rr1.googlevideo.com/videoplayback?fixture=1","protocol":"https"}
        denied={"format_id":"invalid","url":"http://127.0.0.1/file","protocol":"http"}
        info={"id":video,"is_live":False,"duration":10,"license":"Standard YouTube License","availability":"public","formats":[valid,denied]}
        with tempfile.TemporaryDirectory() as tmp, patch("youtube_download.yt_dlp.YoutubeDL") as ydl:
            base=Path(tmp);client=ydl.return_value.__enter__.return_value
            from yt_dlp.utils import DownloadError
            client.extract_info.side_effect=DownloadError("Private video")
            with self.assertRaises(DownloadError) as error:fetch(video,"music",480,base,10000)
            self.assertEqual(download_error(error.exception).status,403)
            client.process_ie_result.assert_not_called()
            client.extract_info.side_effect=lambda *args,**kwargs:{**info}
            for kind in ("music","onetube"):
                path=base/kind;path.mkdir()
                def download(value,download):
                    self.assertEqual(value["formats"],[valid]);self.assertTrue(download)
                    (path/"source.140.m4a").write_bytes(b"audio fixture")
                    if kind=="onetube":(path/"source.135.mp4").write_bytes(b"video fixture")
                client.process_ie_result.side_effect=download
                result=fetch(video,kind,480,path,10000)
                self.assertEqual(result["filenames"],["source.140.m4a"] if kind=="music" else ["source.135.mp4","source.140.m4a"])
                self.assertEqual(result["duration"],10)
                client.extract_info.assert_called_with("https://www.youtube.com/watch?v="+video,download=False,process=False)
                options=ydl.call_args.args[0]
                self.assertTrue(options["noplaylist"]);self.assertEqual(options["allowed_extractors"],["youtube"])
                self.assertIn("ba[protocol=https]",options["format"])
            self.assertEqual(supported_formats([valid,{**valid,"has_drm":True},denied]),[valid])

    def test_ytdlp_falls_back_to_native_hls_after_direct_download_error(self):
        from yt_dlp.utils import DownloadError
        video="abcdefghijk"
        direct={"url":"https://rr1.googlevideo.com/file","protocol":"https"}
        hls={"url":"https://manifest.googlevideo.com/file","protocol":"m3u8_native"}
        info={"id":video,"is_live":False,"duration":10,"formats":[direct,hls]}
        with tempfile.TemporaryDirectory() as tmp, patch("youtube_download.yt_dlp.YoutubeDL") as ydl:
            path=Path(tmp);client=ydl.return_value.__enter__.return_value;client.extract_info.return_value=info
            def download(value,download):
                if len(value["formats"])>1:
                    (path/"source.140.m4a.part").write_bytes(b"partial")
                    raise DownloadError("Direct media unavailable")
                self.assertEqual(value["formats"],[hls]);self.assertFalse((path/"source.140.m4a.part").exists())
                (path/"source.140.m4a").write_bytes(b"fixture")
            client.process_ie_result.side_effect=download
            result=fetch(video,"music",480,path,10000)
            self.assertEqual(result["filenames"],["source.140.m4a"])
            self.assertEqual(client.extract_info.call_count,1)
            self.assertEqual(client.process_ie_result.call_count,2)

    def test_ytdlp_selects_separate_files_within_aggregate_budget(self):
        large={"format_id":"large","filesize":90}
        small={"format_id":"small","filesize":50}
        audio={"format_id":"audio","filesize":20}
        def choose(context):
            if len(context["formats"])>=2:
                yield {"requested_formats":[context["formats"][0],audio]}
        selected=list(separate_selector(choose,100)({"formats":[large,small,audio]}))
        self.assertEqual(selected,[small,audio])
        self.assertEqual(download_error(Exception("ERROR: Private video")).status,403)
        self.assertEqual(download_error(Exception("ERROR: HTTP Error 503")).status,503)
        self.assertEqual(download_error(Exception("ERROR: File too large")).code,"source_too_large")

    def test_ytdlp_subprocess_size_limit_and_cancel_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            base=Path(tmp);script=base/'youtube_download.py'
            script.write_text("import pathlib,sys,time\n"
                              "directory=pathlib.Path(sys.argv[4]);limit=int(sys.argv[5])\n"
                              "size=limit+1024 if sys.argv[1]=='abcdefghijk' else 1\n"
                              "(directory/'source.140.m4a.part').write_bytes(b'x'*size)\n"
                              "time.sleep(30)\n",encoding="utf-8")
            owner=('user','profile')
            service=DownloadService(base/'jobs',LocalLibrary())
            def request(video_id):
                return {'requestId':str(uuid.uuid4()),'provider':'youtube','id':video_id,'kind':'music','quality':'standard','purpose':'download'}
            try:
                with patch('music_service.__file__',str(base/'music_service.py')),patch('music_service.MAX_SOURCE',1024*1024):
                    too_large=service.start(owner,request('abcdefghijk'))
                    deadline=time.monotonic()+6
                    while too_large.state=='preparing' and time.monotonic()<deadline:time.sleep(.05)
                    self.assertEqual(too_large.error,'source too large')
                    self.assertFalse(too_large.retryable)
                    service.release(owner,too_large.id)
                    deadline=time.monotonic()+3
                    while too_large.directory.exists() and time.monotonic()<deadline:time.sleep(.05)
                    self.assertFalse(too_large.directory.exists())
                    self.assertTrue(service.preparing.acquire(timeout=3));service.preparing.release()
                    cancelled=service.start(owner,request('bcdefghijkl'))
                    deadline=time.monotonic()+5
                    while not (cancelled.directory/'source'/'source.140.m4a.part').exists() and time.monotonic()<deadline:time.sleep(.05)
                    self.assertTrue((cancelled.directory/'source'/'source.140.m4a.part').exists())
                    service.release(owner,cancelled.id)
                    deadline=time.monotonic()+5
                    while cancelled.directory.exists() and time.monotonic()<deadline:time.sleep(.05)
                    self.assertFalse(cancelled.directory.exists())
                    self.assertTrue(service.preparing.acquire(timeout=3));service.preparing.release()
            finally:service.closed.set()

    def test_long_audio_source_and_output_budget(self):
        from music_service import MAX_AUDIO, MAX_SOURCE, QUALITIES
        self.assertGreater(MAX_AUDIO, 14400 * max(QUALITIES.values()) * 1000 / 8 * 1.20 + 262144)
        self.assertGreater(MAX_SOURCE, MAX_AUDIO)
        with tempfile.TemporaryDirectory() as tmp:
            base=Path(tmp)
            script=base/'youtube_download.py'
            script.write_text("import json,pathlib,sys\n"
                              "directory=pathlib.Path(sys.argv[4]);limit=int(sys.argv[5])\n"
                              "assert limit>100*1024*1024\n"
                              "with (directory/'source.140.m4a').open('wb') as f:f.truncate(100*1024*1024)\n"
                              "print(json.dumps({'filenames':['source.140.m4a'],'duration':5400}))\n",encoding='utf-8')
            service=DownloadService(base/'jobs',LocalLibrary())
            source=base/'source';source.mkdir()
            job=SimpleNamespace(source_id='abcdefghijk',kind='music',quality='standard',cancelled=threading.Event())
            try:
                with patch('music_service.__file__',str(base/'music_service.py')):
                    paths,duration=service.download_source(job,source)
                self.assertEqual(duration,5400)
                self.assertEqual(paths[0].stat().st_size,100*1024*1024)
            finally:service.closed.set()

    def test_stream_route_and_scope(self):
        session_key='a'*32; child='b'*32; cookie='c'*64
        playlist=f'{MEDIA_PREFIX}/session/{session_key}/{child}.m3u8'
        class Playback:
            def __init__(self):self.closed=False
            def clock(self):return time.time()
            def open(self,video,owner,profile):
                self.owner=owner
                session=type('Session',(),{'key':session_key,'cookie':cookie,'expires_at':time.time()+300,'duration_ms':15000,'master':f'#EXTM3U\n#EXT-X-STREAM-INF:RESOLUTION=640x360\n{playlist}\n'.encode()})()
                return {},session
            def media(self,key,resource,provided,byte_range):
                if provided!=cookie:raise ServiceError(403,'media_access_denied')
                return Upstream(200,MIME_HLS,f'#EXTM3U\n{MEDIA_PREFIX}/session/{key}/{child}.ts\n'.encode())
            def close(self,key,video,owner):
                if owner!=self.owner:raise ServiceError(403,'profile_unverified')
                self.closed=True
        first,second=str(uuid.uuid4()),str(uuid.uuid4())
        with tempfile.TemporaryDirectory() as tmp:
            service=MusicService(tmp,owner_verifier=lambda auth,key,profile,profile_uuid:('owner',profile_uuid))
            service.playback=Playback();httpd=server(('127.0.0.1',0),service)
            threading.Thread(target=httpd.serve_forever,daemon=True).start()
            def request(method,path,data=None,headers=None):
                conn=http.client.HTTPConnection('127.0.0.1',httpd.server_port,timeout=4)
                try:
                    conn.request(method,path,body=json.dumps(data) if data is not None else None,headers={'Content-Type':'application/json','X-Forwarded-Proto':'https',**(headers or {})})
                    response=conn.getresponse();return response.status,response.getheader('Set-Cookie'),response.read()
                finally:conn.close()
            try:
                status,header,body=request('POST','/music/web/play/open',{'id':'abcdefghijk','profile':1,'profileUuid':first})
                self.assertEqual(status,200);self.assertIn('HttpOnly',header);self.assertIn('; Secure',header)
                url=json.loads(body)['url'];self.assertEqual(url,f'/music/web/play/session/{session_key}/{child}.m3u8')
                self.assertEqual(request('GET',url)[0],403)
                status,_,body=request('GET',url,headers={'Cookie':f'onetube_media={cookie}'})
                self.assertEqual(status,200);self.assertIn(b'/music/web/play/session/',body);self.assertNotIn(MEDIA_PREFIX.encode(),body)
                data={'id':'abcdefghijk','sessionId':session_key,'profile':2,'profileUuid':second}
                self.assertEqual(request('POST','/music/web/play/close',data)[0],403)
                self.assertEqual(request('POST','/music/web/play/close',{**data,'profile':1,'profileUuid':first})[0],200)
                self.assertTrue(service.playback.closed)
            finally:httpd.shutdown();httpd.server_close();service.download.closed.set()

    @unittest.skipUnless(os.getenv('MUSIC_TEST_FFMPEG') and os.getenv('MUSIC_TEST_FFPROBE'),'real FFmpeg fixture requires executables')
    def test_real_file_audio_and_video_artifacts(self):
        ffmpeg=os.environ['MUSIC_TEST_FFMPEG'];ffprobe=os.environ['MUSIC_TEST_FFPROBE']
        with tempfile.TemporaryDirectory() as tmp:
            base=Path(tmp);owned=base/'owned';owned.mkdir()
            sample=owned/'sample.mp4'
            subprocess.run([ffmpeg,'-v','error','-y','-f','lavfi','-i','testsrc2=size=640x360:rate=24','-f','lavfi','-i','sine=frequency=440:sample_rate=48000','-t','4','-c:v','libx264','-pix_fmt','yuv420p','-c:a','aac',str(sample)],check=True,timeout=30)
            separate_video=base/'video.mp4';separate_audio=base/'audio.m4a'
            subprocess.run([ffmpeg,'-v','error','-y','-i',str(sample),'-an','-c:v','copy',str(separate_video)],check=True,timeout=30)
            subprocess.run([ffmpeg,'-v','error','-y','-i',str(sample),'-vn','-c:a','copy',str(separate_audio)],check=True,timeout=30)
            library=LocalLibrary(owned,ffprobe);key=next(iter(library.files()))
            service=DownloadService(base/'jobs',library,ffmpeg,ffprobe)
            owner=('user','profile')
            try:
                def downloaded(job,directory):
                    if job.kind=='onetube':
                        a=directory/'source.140.m4a';v=directory/'source.135.mp4'
                        shutil.copyfile(separate_audio,a);shutil.copyfile(separate_video,v)
                        return [a,v],4.0
                    path=directory/'source.140.m4a';shutil.copyfile(separate_audio,path)
                    return [path],4.0
                service.download_source=downloaded
                for provider,source_id in [('local',key),('youtube','abcdefghijk')]:
                    for kind,quality,expected in [('music','standard','audio.m4a'),('onetube','480','video.mp4')]:
                        data={'requestId':str(uuid.uuid4()),'provider':provider,'id':source_id,'kind':kind,'quality':quality,'purpose':'download'}
                        job=service.start(owner,data);self.assertIs(service.start(owner,data),job)
                        deadline=time.monotonic()+60
                        while job.state=='preparing' and time.monotonic()<deadline:time.sleep(.1)
                        self.assertEqual(job.state,'ready',job.error);self.assertEqual(job.filename,expected)
                        info=run_probe(job.file,ffprobe);self.assertEqual(any(s['codec_type']=='video' for s in info['streams']),kind=='onetube')
                        self.assertTrue(any(s['codec_name']=='aac' for s in info['streams']))
                        self.assertGreater(job.bytes,100)
                        with self.assertRaises(ServiceError):service.status(('other','profile'),job.id)
                        with self.assertRaises(ServiceError):service.read(job.id,job.filename,'wrong','bytes=0-99')
                        service.status(owner,job.id)
                        opened,file,start,end,partial=service.read(job.id,job.filename,job.secret,'bytes=0-99')
                        try:self.assertEqual(len(file.read(100)),100);self.assertEqual((start,end,partial),(0,99,True))
                        finally:file.close();service.done(opened)
                        service.release(owner,job.id,finish=True)
                        self.assertFalse(job.directory.exists())
                        deadline=time.monotonic()+2
                        while not service.preparing.acquire(False) and time.monotonic()<deadline:time.sleep(.02)
                        service.preparing.release()
            finally:service.closed.set()

if __name__=='__main__':unittest.main()
