import http.client
import json
import tempfile
import threading
import time
import unittest
import uuid
from dataclasses import replace
from unittest.mock import Mock, patch

from cast_service import Controller, Source, serve
from media_service import MIME_HLS, ServiceError
from music_service import MusicService
from test_cast_service import DEVICE, MARKER, FakeDevices
from voice_service import Authority, Preset, Voice, START_PATH, ALIASES_PATH, VOICE_PREFIX, RADIO_START_CACHE_SECONDS


ACCOUNT = str(uuid.uuid4())
PROFILE = str(uuid.uuid4())
PRESET = Preset(str(uuid.uuid4()), (ACCOUNT, PROFILE), 1, DEVICE, "fixture1234", "Fixture song")
TOKEN = "b" * 64
AUTH = "Bearer " + TOKEN


class VoiceTests(unittest.TestCase):
    def setUp(self):
        self.devices = FakeDevices()
        self.release = Mock()
        self.source = Mock(return_value=Source(MIME_HLS, entry="audio.m3u8", release=self.release))
        self.authority = Mock(side_effect=self.resolve)
        self.controller = Controller("http://10.54.8.11:8103", self.devices, lambda *_: PRESET.owner, self.source)
        self.voice = Voice(self.controller, self.authority, {ACCOUNT}, self.source)
        self.server = serve(self.controller, "127.0.0.1", 0, MARKER, self.voice)
        self.devices.media.play_media.side_effect = self.playing
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.controller.close)

    @staticmethod
    def resolve(token):
        if token != TOKEN:
            raise ServiceError(401, "voice_unauthorized")
        return PRESET

    def playing(self, url, *_args, **_kwargs):
        self.devices.app_running = True
        self.devices.receiver.status.app_id = "CC1AD845"
        self.devices.media.status.content_id = url
        self.devices.media.status.player_state = "PLAYING"
        self.devices.media.status.idle_reason = None

    def request(self, method, path, data=None, auth=AUTH, marker=MARKER):
        headers = {"Content-Type": "application/json"}
        if auth is not None:
            headers["Authorization"] = auth
        if marker is not None:
            headers["X-Nuvio-Cast-LAN"] = marker
        body = json.dumps(data) if data is not None else None
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=3)
        try:
            connection.request(method, path, body=body, headers=headers)
            result = connection.getresponse()
            return result.status, json.loads(result.read())
        finally:
            connection.close()

    @staticmethod
    def body():
        return {"requestId": str(uuid.uuid4())}

    def terminal(self, job):
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            value = self.voice.status(AUTH, job["jobId"])
            if value["state"] != "starting":
                return value
            time.sleep(0.025)
        self.fail("voice job did not reach terminal state")

    def test_unauthorized_disabled_and_strict_body(self):
        self.assertEqual(self.request("POST", START_PATH, self.body(), auth=None)[0], 401)
        self.assertEqual(self.request("POST", START_PATH, self.body(), auth="Bearer " + "c" * 64)[0], 401)
        self.assertEqual(self.request("POST", START_PATH, self.body(), marker=None)[0], 403)
        self.assertEqual(self.request("POST", START_PATH, {**self.body(), "device": DEVICE})[0], 400)
        self.assertEqual(self.request("POST", START_PATH + "?url=x", self.body())[0], 404)
        self.server.voice = None
        self.assertEqual(self.request("POST", START_PATH, self.body())[0], 404)
        self.source.assert_not_called()

    def test_confirmed_playback_and_idempotency(self):
        data = self.body()
        status, job = self.request("POST", START_PATH, data)
        self.assertEqual(status, 202)
        confirmed = self.terminal(job)
        self.assertEqual(confirmed, {"jobId": job["jobId"], "state": "playing", "error": None})
        self.assertEqual(self.request("GET", VOICE_PREFIX + "jobs/" + job["jobId"])[1], confirmed)
        self.assertEqual(self.request("GET", VOICE_PREFIX + "jobs/" + job["jobId"], auth="Bearer " + "c" * 64)[0], 404)
        self.assertEqual(self.request("POST", START_PATH, data)[1], confirmed)
        self.assertEqual(self.request("POST", START_PATH, self.body())[1], confirmed)
        self.source.assert_called_once()
        self.assertEqual(self.source.call_args.kwargs["voice"], True)
        self.devices.media.play_media.assert_called_once()
        self.assertEqual(len(self.controller.active(PRESET.owner)), 1)
        self.controller.stop(next(iter(self.controller.sessions.values())))
        self.release.assert_called_once()

    def test_voice_playlist_uses_authorized_snapshot(self):
        playlist = str(uuid.uuid4())
        entries = [{"id":str(uuid.uuid4()),"listId":playlist,"backendId":"playlist","backendItemId":str(i),
                    "backendEntryId":str(i),"track":{"provider":"shared"}} for i in range(2)]
        row = {"grant_id":PRESET.id,"account_id":ACCOUNT,"profile_uuid":PROFILE,"profile_index":1,
               "receiver_id":DEVICE,"title":"Family mix","playlist_id":playlist,"entries":entries}
        self.authority.side_effect = None
        self.authority.return_value = Preset.from_row(row)
        self.source.return_value = Source("audio/mp4",entry="track0001.m4a",release=self.release)
        job = self.voice.submit(AUTH, {**self.body(),"alias":"Family Mix"})
        self.assertEqual(self.terminal(job)["state"], "playing")
        descriptor=self.source.call_args.args[1]
        self.assertEqual(descriptor["kind"],"music-shared")
        self.assertEqual(descriptor["sharedRows"],tuple(entries))
        self.assertTrue(self.source.call_args.kwargs["voice"])
        self.authority.mark_verified.assert_called_once_with(TOKEN,"Family Mix",PRESET.id)

    def test_playlist_voice_verification_outage_keeps_owned_playback(self):
        playlist = str(uuid.uuid4())
        entries = ({"id":str(uuid.uuid4()),"listId":playlist,"track":{"provider":"youtube","id":"fixture1234","title":"Fixture"}},)
        self.authority.side_effect = None
        self.authority.return_value = replace(PRESET,video=None,playlist_id=playlist,entries=entries)
        self.authority.mark_verified.side_effect = ServiceError(503,"voice_authority_unavailable")
        job = self.voice.submit(AUTH,{**self.body(),"alias":"Fixture mix"})
        self.assertEqual(self.terminal(job)["state"],"playing")
        self.assertEqual(len(self.controller.active(PRESET.owner)),1)
        self.release.assert_not_called()
        self.authority.mark_verified.assert_called_once_with(TOKEN,"Fixture mix",PRESET.id)

    def test_playlist_voice_verification_denial_stops_owned_playback(self):
        playlist = str(uuid.uuid4())
        entries = ({"id":str(uuid.uuid4()),"listId":playlist,"track":{"provider":"youtube","id":"fixture1234","title":"Fixture"}},)
        self.authority.side_effect = None
        self.authority.return_value = replace(PRESET,video=None,playlist_id=playlist,entries=entries)
        self.authority.mark_verified.side_effect = ServiceError(403,"voice_unauthorized")
        job = self.voice.submit(AUTH,{**self.body(),"alias":"Fixture mix"})
        self.assertEqual(self.terminal(job)["error"],"voice_unauthorized")
        deadline=time.monotonic()+3
        while (self.controller.active(PRESET.owner) or not self.release.called) and time.monotonic()<deadline:
            time.sleep(.025)
        self.assertEqual(self.controller.active(PRESET.owner),[])
        self.release.assert_called_once()

    def test_false_verification_result_is_authority_denial(self):
        authority=Authority("fixture-key")
        authority.call=Mock(return_value=False)
        with patch.dict("os.environ",{"MUSIC_PLAYLIST_WORKER_TOKEN_FILE":"fixture"}), patch("voice_service.Path.read_text",return_value="a"*64):
            with self.assertRaises(ServiceError) as raised:
                authority.mark_verified(TOKEN,"Fixture mix",PRESET.id)
        self.assertEqual(raised.exception.status,403)

    def test_voice_personal_playlist_passes_complete_online_queue(self):
        playlist = str(uuid.uuid4())
        tracks = [{"id":"fixture1234","title":"First","provider":"youtube"},
                  {"id":"second12345","title":"Second","provider":"youtube"}]
        entries = [{"id":str(uuid.uuid4()),"listId":playlist,"track":track} for track in tracks]
        self.authority.side_effect = None
        self.authority.return_value = replace(PRESET,video=None,playlist_id=playlist,entries=tuple(entries))
        self.source.return_value.next_music = Mock()
        job = self.voice.submit(AUTH, {**self.body(),"alias":"Personal Mix"})
        self.assertEqual(self.terminal(job)["state"], "playing")
        descriptor=self.source.call_args.args[1]
        self.assertEqual(descriptor["video"], tracks[0]["id"])
        self.assertEqual([row["video"] for row in descriptor["queue"]],[tracks[1]["id"]])
        self.assertEqual(next(iter(self.controller.sessions.values())).queue,[(tracks[1]["id"],tracks[1]["title"])])

    def test_aliases_require_room_capability(self):
        self.authority.aliases.return_value=["Family Mix"]
        self.assertEqual(self.request("GET",ALIASES_PATH),(200,{"aliases":["Family Mix"]}))
        self.assertEqual(self.request("GET",ALIASES_PATH,marker=None)[0],403)
        self.assertEqual(self.request("GET",ALIASES_PATH,auth=None)[0],401)
        self.authority.aliases.side_effect=ServiceError(401,"voice_unauthorized")
        self.assertEqual(self.request("GET",ALIASES_PATH)[0],401)

    def test_radio_preset_uses_existing_autonomous_station(self):
        seeds = (PRESET.video, "second12345")
        station = replace(PRESET, title="Fixture Party Radio", radio_seeds=seeds)
        self.authority.side_effect = None
        self.authority.return_value = station
        tracks = [{"video":"first123456", "title":"First", "artist":"Artist", "duration":100},
                  {"video":"next1234567", "title":"Next", "artist":"Other", "duration":120}]
        refill_entered,proceed=threading.Event(),threading.Event()
        def recommendations(seed_ids,excluded):
            if excluded:
                refill_entered.set()
                proceed.wait(3)
            return tracks
        self.controller.radio_tracks = Mock(side_effect=recommendations)
        self.source.return_value.next_music = Mock()
        receiver = self.devices.receiver
        receiver.is_idle = False
        receiver.status.app_id = "FOREIGN_APP"
        self.devices.media.status.player_state = "PAUSED"
        try:
            job = self.voice.submit(AUTH, self.body())
            self.assertEqual(self.terminal(job)["state"], "playing")
            self.assertEqual(receiver.socket_client.receiver_controller.send_message.call_args.args[0],
                             {"type": "STOP", "sessionId": "fixture-app"})
            self.assertEqual(self.controller.radio_tracks.call_args_list[0].args,([seeds[0]],[]))
            descriptor = self.source.call_args.args[1]
            self.assertEqual(descriptor["video"], tracks[0]["video"])
            self.assertEqual(descriptor["queue"], [])
            self.assertEqual(descriptor["radio"]["seedIds"], list(seeds))
            session = next(iter(self.controller.sessions.values()))
            self.assertEqual(session.radio.tracks, tracks[:1])
            self.assertTrue(session.voice_owned)
            self.assertTrue(refill_entered.wait(2))
            self.assertEqual(self.controller.radio_tracks.call_args_list[1].args,(list(seeds),[tracks[0]["video"]]))
        finally:
            proceed.set()
        deadline=time.monotonic()+2
        while len(session.radio.tracks)<2 and time.monotonic()<deadline:
            time.sleep(0.025)
        self.assertEqual(session.radio.tracks,tracks)

    def test_radio_preset_requires_confirmed_takeover(self):
        self.authority.side_effect = None
        self.authority.return_value = replace(PRESET, radio_seeds=(PRESET.video,))
        self.controller.radio_tracks = Mock(return_value=[
            {"video": "first123456", "title": "First", "artist": "Artist", "duration": 100}])
        self.source.return_value.next_music = Mock()
        receiver = self.devices.receiver
        receiver.is_idle = False
        receiver.status.app_id = "FOREIGN_APP"
        receiver.socket_client.receiver_controller.send_message.side_effect = (
            lambda message, callback_function: callback_function(True, self.devices.receiver_status()))
        job = self.voice.submit(AUTH, self.body())
        self.assertEqual(self.terminal(job)["error"], "cast_takeover_failed")
        self.devices.media.play_media.assert_not_called()

    def test_new_station_activation_replaces_paused_radio(self):
        self.authority.side_effect = None
        self.authority.return_value = replace(PRESET, radio_seeds=(PRESET.video,))
        self.controller.radio_tracks = Mock(return_value=[
            {"video": "first123456", "title": "First", "artist": "Artist", "duration": 100}])
        self.source.side_effect = lambda *_args, **_kwargs: Source(
            MIME_HLS, entry="audio.m3u8", release=self.release, next_music=Mock())
        body = self.body()
        first = self.voice.submit(AUTH, body)
        self.assertEqual(self.terminal(first)["state"], "playing")
        self.devices.media.status.player_state = "PAUSED"
        self.assertEqual(self.voice.submit(AUTH, body)["jobId"], first["jobId"])
        second = self.voice.submit(AUTH, self.body())
        self.assertNotEqual(first["jobId"], second["jobId"])
        self.assertEqual(self.terminal(second)["state"], "playing")
        self.assertEqual(self.devices.media.play_media.call_count, 2)
        self.assertEqual(len(self.controller.sessions), 1)

    def test_initial_station_cache_is_seed_scoped_and_expires(self):
        now=[1000]
        self.voice.clock=lambda:now[0]
        track={"video":"first123456", "title":"First", "artist":"Artist", "duration":100}
        self.controller.radio_tracks=Mock(side_effect=lambda *_:[track.copy()])
        seeds=(PRESET.video,)
        first=self.voice.station_tracks(seeds)
        first[0]["title"]="Mutated"
        self.assertEqual(self.voice.station_tracks(seeds),[track])
        self.controller.radio_tracks.assert_called_once_with(list(seeds),[])
        self.voice.station_tracks(("second12345",))
        self.assertEqual(self.controller.radio_tracks.call_count,2)
        now[0]+=RADIO_START_CACHE_SECONDS
        self.assertEqual(self.voice.station_tracks(seeds),[track])
        self.assertEqual(self.controller.radio_tracks.call_count,3)

    def test_initial_station_falls_back_to_other_seeds(self):
        track={"video":"next1234567","title":"Next","artist":"Artist","duration":120}
        seeds=(PRESET.video,"second12345")
        self.controller.radio_tracks=Mock(side_effect=[ServiceError(503,"catalog_unavailable"),[track]])
        self.assertEqual(self.voice.station_tracks(seeds),[track])
        self.assertEqual([call.args for call in self.controller.radio_tracks.call_args_list],
                         [([seeds[0]],[]),([seeds[1]],[])])

    def test_radio_fragment_warming_does_not_block_receiver_start(self):
        self.authority.side_effect=None
        self.authority.return_value=replace(PRESET,radio_seeds=(PRESET.video,))
        self.controller.radio_tracks=Mock(return_value=[
            {"video":"first123456","title":"First","artist":"Artist","duration":100}])
        entered,proceed=threading.Event(),threading.Event()
        def warm():
            entered.set()
            proceed.wait(3)
            raise ServiceError(503,"cast_source_unavailable")
        self.source.return_value.next_music=Mock()
        self.source.return_value.warm=warm
        try:
            job=self.voice.submit(AUTH,self.body())
            self.assertTrue(entered.wait(2))
            self.assertEqual(self.terminal(job)["state"],"playing")
            self.devices.media.play_media.assert_called_once()
        finally:
            proceed.set()

    def test_radio_grant_rejects_malformed_seeds_or_retained_source(self):
        row = {"grant_id":PRESET.id,"account_id":ACCOUNT,"profile_uuid":PROFILE,"profile_index":1,
               "receiver_id":DEVICE,"video_id":PRESET.video,"title":"Fixture Party Radio"}
        self.assertEqual(Preset.from_row(row).radio_seeds, ())
        self.assertEqual(Preset.from_row({**row,"radio_seeds":[PRESET.video]}).radio_seeds, (PRESET.video,))
        for changes in ({"radio_seeds":[]}, {"radio_seeds":["other123456"]},
                        {"radio_seeds":[PRESET.video,PRESET.video]},
                        {"radio_seeds":[PRESET.video],"retained_id":"1"*32}, {"radio_seeds":PRESET.video}):
            with self.subTest(changes=changes), self.assertRaises(ServiceError):
                Preset.from_row({**row,**changes})

    def test_radio_skips_unavailable_initial_track_before_receiver_load(self):
        self.authority.side_effect = None
        self.authority.return_value = replace(PRESET, radio_seeds=(PRESET.video,))
        tracks = [{"video":"first123456", "title":"First", "artist":"Artist", "duration":100},
                  {"video":"next1234567", "title":"Next", "artist":"Other", "duration":120}]
        self.controller.radio_tracks = Mock(return_value=tracks)
        source = Source(MIME_HLS, entry="audio.m3u8", release=self.release, next_music=Mock())
        self.source.side_effect = [ServiceError(503,"cast_source_unavailable"), source]
        job = self.voice.submit(AUTH, self.body())
        self.assertEqual(self.terminal(job)["state"], "playing")
        self.assertEqual(self.source.call_count, 2)
        self.assertEqual(self.source.call_args.args[1]["video"], tracks[1]["video"])
        session = next(iter(self.controller.sessions.values()))
        self.assertEqual(session.radio.recent, [tracks[0]["video"]])
        self.devices.media.play_media.assert_called_once()
        self.assertNotIn((PRESET.video,),self.voice.radio_start_cache)

    def test_failed_primary_source_falls_back_to_mixed_recommendations(self):
        seeds=(PRESET.video,"second12345")
        self.authority.side_effect=None
        self.authority.return_value=replace(PRESET,radio_seeds=seeds)
        first={"video":"first123456","title":"First","artist":"Artist","duration":100}
        alternate={"video":"next1234567","title":"Next","artist":"Other","duration":120}
        def recommendations(seed_ids,excluded):
            return [alternate] if excluded else [first]
        self.controller.radio_tracks=Mock(side_effect=recommendations)
        source=Source(MIME_HLS,entry="audio.m3u8",release=self.release,next_music=Mock())
        self.source.side_effect=[ServiceError(503,"cast_source_unavailable"),source]
        job=self.voice.submit(AUTH,self.body())
        self.assertEqual(self.terminal(job)["state"],"playing")
        self.assertEqual(self.controller.radio_tracks.call_args_list[0].args,([seeds[0]],[]))
        self.assertEqual(self.controller.radio_tracks.call_args_list[1].args,(list(seeds),[first["video"]]))
        self.assertEqual(self.source.call_args.args[1]["radio"]["recentIds"],[first["video"]])
        self.assertEqual(self.source.call_args.args[1]["video"],alternate["video"])
        self.assertEqual(self.source.call_args.args[1]["queue"],[])

    def test_google_duplicate_while_source_is_preparing(self):
        entered, proceed = threading.Event(), threading.Event()

        def source(*_args, **_kwargs):
            entered.set()
            if not proceed.wait(2):
                raise ServiceError(503, "cast_source_unavailable")
            return Source(MIME_HLS, entry="audio.m3u8", release=self.release)

        self.source.side_effect = source
        first = self.voice.submit(AUTH, self.body())
        try:
            self.assertTrue(entered.wait(1))
            second = self.voice.submit(AUTH, self.body())
            self.assertEqual(first["jobId"], second["jobId"])
        finally:
            proceed.set()
        self.assertEqual(self.terminal(first)["state"], "playing")
        self.devices.media.play_media.assert_called_once()

    def test_foreign_receiver_is_never_stopped(self):
        self.devices.receiver.is_idle = False
        self.devices.receiver.status.app_id = "FOREIGN_APP"
        job = self.voice.submit(AUTH, self.body())
        self.assertEqual(self.terminal(job)["state"], "busy")
        self.devices.media.play_media.assert_not_called()
        self.devices.receiver.socket_client.receiver_controller.send_message.assert_not_called()
        deadline = time.monotonic() + 1
        while not self.release.called and time.monotonic() < deadline:
            time.sleep(0.025)
        self.release.assert_called_once()

    def test_revocation_while_preparing_releases_without_load(self):
        self.authority.side_effect = [PRESET, ServiceError(401, "voice_unauthorized")]
        job = self.voice.submit(AUTH, self.body())
        self.assertEqual(self.terminal(job)["error"], "voice_unauthorized")
        self.devices.media.play_media.assert_not_called()
        deadline = time.monotonic() + 1
        while not self.release.called and time.monotonic() < deadline:
            time.sleep(0.025)
        self.release.assert_called_once()

    def test_native_cancel_never_restarts(self):
        def cancelled(url, *_args, **_kwargs):
            self.devices.receiver.status.app_id = "CC1AD845"
            self.devices.media.status.content_id = url
            self.devices.media.status.player_state = "IDLE"
            self.devices.media.status.idle_reason = "CANCELLED"

        self.devices.media.play_media.side_effect = cancelled
        job = self.voice.submit(AUTH, self.body())
        self.assertEqual(self.terminal(job)["error"], "voice_cancelled")
        self.devices.media.play_media.assert_called_once()

    def test_source_failure_leaves_no_reservation(self):
        self.source.side_effect = ServiceError(503, "cast_source_unavailable")
        job = self.voice.submit(AUTH, self.body())
        self.assertEqual(self.terminal(job)["error"], "cast_source_unavailable")
        self.assertFalse(self.controller.reservations)
        self.assertFalse(self.controller.sessions)
        self.devices.media.play_media.assert_not_called()

    def test_uncertain_load_stops_exact_owned_receiver(self):
        def lost_reply(url, *args, **kwargs):
            self.playing(url, *args, **kwargs)
            raise OSError("LOAD response lost")

        self.devices.media.play_media.side_effect = lost_reply
        job = self.voice.submit(AUTH, self.body())
        self.assertEqual(self.terminal(job)["error"], "cast_load_failed")
        self.devices.receiver.socket_client.receiver_controller.send_message.assert_called_once()
        self.release.assert_called_once()
        self.assertFalse(self.controller.sessions)

    def test_new_request_after_confirmed_stop_can_start_again(self):
        first = self.voice.submit(AUTH, self.body())
        self.assertEqual(self.terminal(first)["state"], "playing")
        self.controller.stop(next(iter(self.controller.sessions.values())))
        self.source.return_value = Source(MIME_HLS, entry="audio.m3u8", release=self.release)
        second = self.voice.submit(AUTH, self.body())
        self.assertNotEqual(first["jobId"], second["jobId"])
        self.assertEqual(self.terminal(second)["state"], "playing")
        self.assertEqual(self.devices.media.play_media.call_count, 2)

    def test_retained_preset_uses_existing_profile_owned_queue(self):
        preset=replace(PRESET,retained_id="b"*32)
        self.authority.return_value=preset
        self.authority.side_effect=None
        self.source.return_value=Source("audio/mp4",entry="track0001.m4a",
            native_items=(("track0001.m4a","Fixture song","",180),),release=self.release)
        self.devices.media.status.media_session_id=1

        def queue(message,inc_session_id,callback_function):
            self.playing(message["items"][0]["media"]["contentId"])
            callback_function(True,{})

        self.devices.media.send_message.side_effect=queue
        job=self.voice.submit(AUTH,self.body())
        self.assertEqual(self.terminal(job)["state"],"playing")
        self.assertEqual(self.source.call_args.args[0],PRESET.owner)
        self.assertEqual(self.source.call_args.args[1]["kind"],"music-retained")
        self.assertEqual(self.source.call_args.args[1]["id"],preset.retained_id)
        self.assertFalse(self.source.call_args.kwargs)

    def test_stale_job_after_restart_is_terminal(self):
        self.assertEqual(self.request("GET", VOICE_PREFIX + "jobs/" + str(uuid.uuid4()))[0], 404)
        self.source.assert_not_called()

    def test_catalog_playlist_alias_resolves_ordered_duplicates_and_large_queue(self):
        playlist_id = str(uuid.uuid4())
        grant_id = str(uuid.uuid4())
        row = {
            "grant_id": grant_id,
            "account_id": ACCOUNT,
            "profile_uuid": PROFILE,
            "profile_index": 1,
            "receiver_id": DEVICE,
            "title": "Fixture Online Mix",
            "playlist_id": playlist_id,
            "entries": [{
                "listId": playlist_id,
                "catalogId": "VLPLfixture1234",
                "provider": "youtube",
                "kind": "playlist",
            }],
        }
        preset = Preset.from_row(row)
        self.assertEqual(preset.catalog_playlist_id, "VLPLfixture1234")
        self.authority.side_effect = None
        self.authority.return_value = preset
        # 500 tracks with intentional duplicate video IDs in exact order.
        tracks = [
            {"video": f"vid{i % 250:08d}", "title": f"Track {i}", "artist": "Artist", "duration": 180}
            for i in range(500)
        ]
        self.controller.playlist_tracks = Mock(return_value=tracks)
        job = self.voice.submit(AUTH, {**self.body(), "alias": "Fixture Online Mix"})
        self.assertEqual(self.terminal(job), {"jobId": job["jobId"], "state": "playing", "error": None})
        self.controller.playlist_tracks.assert_called_once_with("VLPLfixture1234")
        self.source.assert_called_once()
        self.assertEqual(self.source.call_args.kwargs["voice"], True)
        descriptor = self.source.call_args.args[1]
        self.assertEqual(descriptor["kind"], "music")
        self.assertEqual(descriptor["video"], tracks[0]["video"])
        self.assertEqual(len(descriptor["queue"]), 499)
        self.assertEqual([t["video"] for t in descriptor["queue"]], [t["video"] for t in tracks[1:]])
        self.authority.mark_verified.assert_called_once_with(TOKEN, "Fixture Online Mix", grant_id)
        active = self.controller.active(PRESET.owner)
        self.assertEqual(len(active), 1)
        expected_playlist = {"kind": "youtube", "id": "VLPLfixture1234", "title": "Fixture Online Mix"}
        self.assertTrue(active[0]["persistentMusic"])
        self.assertEqual(active[0]["playlist"], expected_playlist)
        session = next(iter(self.controller.sessions.values()))
        self.assertEqual(self.controller.music_queue(session)["playlist"], expected_playlist)

    def test_voice_playlist_handles_absent_artist_title_and_empty_normalized_tracks(self):
        playlist_id = str(uuid.uuid4())
        preset = Preset(str(uuid.uuid4()), (ACCOUNT, PROFILE), 1, DEVICE, None, "Sparse Mix",
                        playlist_id=playlist_id, catalog_playlist_id="VLPLsparse1234")
        self.authority.side_effect = None
        self.authority.return_value = preset
        self.controller.playlist_tracks = Mock(return_value=[
            {"video": "vid00000001", "title": "", "artist": None, "duration": 180},
            {"video": "vid00000002", "title": "Track 2", "artist": None, "duration": 180},
        ])
        job = self.voice.submit(AUTH, {**self.body(), "alias": "Sparse Mix"})
        self.assertEqual(self.terminal(job), {"jobId": job["jobId"], "state": "playing", "error": None})
        descriptor = self.source.call_args.args[1]
        self.assertEqual(descriptor["video"], "vid00000002")
        self.assertEqual(descriptor["queue"], [])
        self.controller.stop(next(iter(self.controller.sessions.values())))

        self.controller.playlist_tracks = Mock(return_value=[
            {"video": "vid00000001", "title": "   ", "artist": None},
            {"video": "vid00000002", "title": None},
        ])
        empty_job = self.voice.submit(AUTH, {**self.body(), "alias": "Sparse Mix"})
        self.assertEqual(self.terminal(empty_job)["error"], "shared_playlist_empty")

        lib_preset = replace(PRESET, video=None, playlist_id=playlist_id, entries=(
            {"id": str(uuid.uuid4()), "listId": playlist_id, "track": None},
            {"id": str(uuid.uuid4()), "listId": playlist_id, "track": {"provider": "youtube", "id": "vid00000003", "title": ""}},
        ))
        self.authority.return_value = lib_preset
        empty_lib_job = self.voice.submit(AUTH, {**self.body(), "alias": "Sparse Lib"})
        self.assertEqual(self.terminal(empty_lib_job)["error"], "shared_playlist_empty")

    def test_catalog_playlist_rejects_invalid_rows_empty_and_revoked_recheck(self):
        playlist_id = str(uuid.uuid4())
        bad_album = {
            "grant_id": str(uuid.uuid4()),
            "account_id": ACCOUNT,
            "profile_uuid": PROFILE,
            "profile_index": 1,
            "receiver_id": DEVICE,
            "title": "Bad Album",
            "playlist_id": playlist_id,
            "entries": [{"listId": playlist_id, "catalogId": "MPREb_1234", "provider": "youtube", "kind": "album"}],
        }
        with self.assertRaises(ServiceError):
            Preset.from_row(bad_album)
        bad_id = {
            **bad_album,
            "entries": [{"listId": playlist_id, "catalogId": "../bad", "provider": "youtube", "kind": "playlist"}],
        }
        with self.assertRaises(ServiceError):
            Preset.from_row(bad_id)

        preset = Preset(str(uuid.uuid4()), (ACCOUNT, PROFILE), 1, DEVICE, None, "Empty Mix",
                        playlist_id=playlist_id, catalog_playlist_id="VLPLempty1234")
        self.authority.side_effect = None
        self.authority.return_value = preset
        self.controller.playlist_tracks = Mock(return_value=[])
        empty_job = self.voice.submit(AUTH, {**self.body(), "alias": "Empty Mix"})
        self.assertEqual(self.terminal(empty_job)["error"], "shared_playlist_empty")

        # Revocation during recheck must stop playback and fail with voice_unauthorized.
        self.controller.playlist_tracks = Mock(return_value=[
            {"video": "vid00000001", "title": "Track 1", "artist": "Artist", "duration": 180}
        ])
        self.authority.side_effect = [preset, ServiceError(401, "voice_unauthorized")]
        revoked_job = self.voice.submit(AUTH, {**self.body(), "alias": "Revoked Mix"})
        self.assertEqual(self.terminal(revoked_job)["error"], "voice_unauthorized")
        self.release.assert_called()

    def test_catalog_playlist_alias_uses_actual_catalog_detail_contract(self):
        playlist_id = str(uuid.uuid4())
        grant_id = str(uuid.uuid4())
        preset = Preset(grant_id, (ACCOUNT, PROFILE), 1, DEVICE, None, "Fixture Online Mix",
                        playlist_id=playlist_id, catalog_playlist_id="VLPLfixture1234")
        self.authority.side_effect = None
        self.authority.return_value = preset
        fake_client = Mock()
        fake_client.get_playlist.return_value = {
            "title": "Fixture Online Mix",
            "trackCount": 2,
            "tracks": [
                {"videoId": "vid00000001", "title": "First", "artists": [{"name": "Artist 1"}], "duration_seconds": 180},
                {"videoId": "vid00000002", "title": "Second", "artists": [{"name": "Artist 2"}], "duration": "3:30"},
            ],
        }
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        service = MusicService(tmpdir.name)
        self.addCleanup(service.download.closed.set)
        service.public_catalog.client_factory = lambda: fake_client
        self.controller.playlist_tracks = service.playlist_tracks
        job = self.voice.submit(AUTH, {**self.body(), "alias": "Fixture Online Mix"})
        self.assertEqual(self.terminal(job), {"jobId": job["jobId"], "state": "playing", "error": None})
        fake_client.get_playlist.assert_called_once_with("PLfixture1234", limit=501)
        descriptor = self.source.call_args.args[1]
        self.assertEqual(descriptor["video"], "vid00000001")
        self.assertEqual([t["video"] for t in descriptor["queue"]], ["vid00000002"])
        self.assertEqual(descriptor["queue"][0]["duration"], 210)
        self.authority.mark_verified.assert_called_once_with(TOKEN, "Fixture Online Mix", grant_id)


if __name__ == "__main__":
    unittest.main()
