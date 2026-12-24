import concurrent.futures
import http.client
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from cast_audio import AudioTransport
from cast_range import CHUNK, CACHE_BYTES, RangeSource, byte_range
from cast_service import Controller, Devices, Source, serve, disconnect
from cast_sources import OnlineMusicQueue,cast_subtitle,factory
from media_service import MIME_HLS, ServiceError, Upstream
from ha_dlna import AirPlayReceiver, DlnaReceiver, HomeAssistant, Renderer, State, select_movie_playlist, shifted_movie_playlist, prime_airplay_movie
from datetime import datetime, timezone

DEVICE = "00000000-0000-4000-8000-000000000001"
OWNER = ("account", "profile")
OTHER = ("account", "other")
MARKER = "a" * 64


class FakeDevices:
    def __init__(self):
        self.borrowed = {}
        self.connect_count = 0
        self.media = Mock()
        self.media.status = SimpleNamespace(content_id=None, player_state="IDLE",
                                           idle_reason=None, adjusted_current_time=0, duration=0)
        self.receiver = Mock(is_idle=True, media_controller=self.media)
        self.receiver.status = SimpleNamespace(app_id=None, session_id="fixture-app", volume_level=None, volume_muted=None)
        self.app_running = True
        self.receiver.socket_client.receiver_controller.update_status.side_effect = lambda **kwargs: kwargs["callback_function"](True, self.receiver_status())
        self.media.update_status.side_effect = lambda **kwargs: kwargs["callback_function"](True, {"type":"MEDIA_STATUS", "status": [{"media":{"contentId":self.media.status.content_id}, "playerState":self.media.status.player_state}] if self.media.status.content_id else []})
        self.receiver.socket_client.receiver_controller.send_message.side_effect = self.stop_app

    def receiver_status(self):
        return {"type":"RECEIVER_STATUS", "status":{"applications":[{"appId":self.receiver.status.app_id,"sessionId":self.receiver.status.session_id}] if self.app_running else []}}

    def stop_app(self, message, callback_function):
        assert message == {"type":"STOP", "sessionId":self.receiver.status.session_id}
        self.app_running = False
        callback_function(True, self.receiver_status())

    def list(self):
        return [{"id": DEVICE, "name": "Fixture speaker", "kind": "audio"}]

    def connect(self, device, lease=None):
        self.borrowed[device] = lease
        self.connect_count += 1
        return self.receiver

    def recover_stop(self, device, lease):
        if self.borrowed.get(device) != lease:
            raise ServiceError(409, "cast_not_owned")
        return self.receiver

    def release(self, device, cast, lease=None):
        if self.borrowed.get(device) == lease:
            self.borrowed.pop(device, None)

    def transfer(self, device, cast, old_lease, new_lease):
        if cast is not self.receiver or self.borrowed.get(device) != old_lease:
            raise ServiceError(409, "cast_not_owned")
        self.borrowed[device] = new_lease

    def close(self):
        pass


class PersistentCastTests(unittest.TestCase):
    def setUp(self):
        self.device = Devices.__new__(Devices)
        self.device.library = Mock()
        self.device.connections = {}
        self.device.borrowed = {}
        self.device.retry_at = {}
        self.device.refresh_failures = {}
        self.device.device_locks = {}
        self.device.connection_lock = threading.Lock()
        self.device.prewarm_stop = threading.Event()
        self.device.prewarm_thread = None
        self.device.browser = Mock()
        self.info = SimpleNamespace(host="10.54.8.12", port=8009, cast_type="cast")
        self.device.known = Mock(return_value={DEVICE: self.info})
        self.cast = self.make_cast()
        self.device.library.get_chromecast_from_cast_info.return_value = self.cast
        self.addCleanup(self.device.close)

    @staticmethod
    def make_cast():
        cast = Mock()
        cast.socket_client.is_alive.return_value = True
        cast.socket_client.is_stopped = False
        cast.socket_client.is_connected = True
        cast.socket_client.receiver_controller.update_status.side_effect = lambda **kwargs: kwargs["callback_function"](True, {"type":"RECEIVER_STATUS", "status":{}})
        return cast

    def test_discovery_loss_retains_connected_group_only(self):
        self.device.known = Devices.known.__get__(self.device, Devices)
        self.device.hosts = {"10.54.8.12", "10.54.8.10"}
        self.device.allowed = {DEVICE}
        old = SimpleNamespace(uuid=DEVICE, host="10.54.8.12", port=32100, cast_type="group", friendly_name="Group")
        fresh = SimpleNamespace(uuid=DEVICE, host="10.54.8.10", port=32101, cast_type="group", friendly_name="Group")
        self.device.connections[DEVICE] = (old, self.cast)
        self.device.browser.devices = {}
        self.assertEqual(self.device.known(), {DEVICE:old})
        self.device.browser.devices = {DEVICE:fresh}
        self.assertEqual(self.device.known(), {DEVICE:fresh})
        self.device.browser.devices = {}
        self.cast.socket_client.is_connected = False
        self.assertEqual(self.device.known(), {})

    def test_reuses_one_connection_with_fresh_status_between_sessions(self):
        first = self.device.connect(DEVICE, "session-a")
        self.device.release(DEVICE, first, "session-a")
        second = self.device.connect(DEVICE, "session-b")
        self.assertIs(first, second)
        self.device.library.get_chromecast_from_cast_info.assert_called_once()
        self.cast.socket_client.receiver_controller.update_status.assert_called_once()
        self.cast.disconnect.assert_not_called()
        self.device.release(DEVICE, second, "session-b")

    def test_stale_release_cannot_end_new_session_lease(self):
        cast = self.device.connect(DEVICE, "session-a")
        self.device.release(DEVICE, cast, "session-a")
        self.device.connect(DEVICE, "session-b")
        self.device.release(DEVICE, cast, "session-a")
        with self.assertRaises(ServiceError) as error:
            self.device.connect(DEVICE, "session-c")
        self.assertEqual(error.exception.code, "cast_receiver_busy")
        self.cast.disconnect.assert_not_called()

    def test_transfers_exact_live_socket_and_rejects_stale_lease(self):
        cast = self.device.connect(DEVICE, "session-a")
        self.device.transfer(DEVICE, cast, "session-a", "session-b")
        self.device.release(DEVICE, cast, "session-a")
        self.assertEqual(self.device.borrowed[DEVICE], "session-b")
        with self.assertRaises(ServiceError):
            self.device.transfer(DEVICE, cast, "session-a", "session-c")
        self.cast.disconnect.assert_not_called()

    def test_failed_status_does_not_destroy_live_connection(self):
        cast = self.device.connect(DEVICE, "session-a")
        self.device.release(DEVICE, cast, "session-a")
        self.cast.socket_client.receiver_controller.update_status.side_effect = lambda **kwargs: kwargs["callback_function"](False, None)
        with self.assertRaises(ServiceError) as error:
            self.device.connect(DEVICE, "session-b")
        self.assertEqual(error.exception.code, "cast_receiver_unavailable")
        self.assertNotIn(DEVICE, self.device.borrowed)
        self.device.library.get_chromecast_from_cast_info.assert_called_once()
        self.cast.disconnect.assert_not_called()

    def test_stopped_connection_recreated_after_thread_exits(self):
        cast = self.device.connect(DEVICE, "session-a")
        self.device.release(DEVICE, cast, "session-a")
        cast.socket_client.is_stopped = True
        cast.socket_client.is_alive.return_value = False
        replacement = self.make_cast()
        self.device.library.get_chromecast_from_cast_info.return_value = replacement
        self.assertIs(self.device.connect(DEVICE, "session-b"), replacement)
        cast.disconnect.assert_called_once_with(timeout=7)

    def test_second_failed_refresh_rebuilds_only_idle_connection(self):
        cast = self.device.connect(DEVICE, "session-a")
        self.device.release(DEVICE, cast, "session-a")
        cast.socket_client.receiver_controller.update_status.side_effect = lambda **kwargs: kwargs["callback_function"](False, None)
        cast.disconnect.side_effect = lambda **kwargs: setattr(cast.socket_client.is_alive, "return_value", False)
        replacement = self.make_cast()
        self.device.library.get_chromecast_from_cast_info.return_value = replacement
        with self.assertRaises(ServiceError):
            self.device.connect(DEVICE, "session-b")
        self.assertIs(self.device.connect(DEVICE, "session-c"), replacement)
        self.assertEqual(self.device.borrowed[DEVICE], "session-c")

    def test_stop_recovery_requires_exact_borrowed_lease(self):
        cast = self.device.connect(DEVICE, "session-a")
        with self.assertRaises(ServiceError):
            self.device.recover_stop(DEVICE, "foreign")
        cast.socket_client.receiver_controller.update_status.side_effect = lambda **kwargs: kwargs["callback_function"](False, None)
        cast.disconnect.side_effect = lambda **kwargs: setattr(cast.socket_client.is_alive, "return_value", False)
        replacement = self.make_cast()
        self.device.library.get_chromecast_from_cast_info.return_value = replacement
        self.assertIs(self.device.recover_stop(DEVICE, "session-a"), replacement)
        self.device.release(DEVICE, replacement, "session-a")
        self.assertNotIn(DEVICE, self.device.borrowed)

    def test_stopped_but_alive_connection_is_not_replaced(self):
        cast = self.device.connect(DEVICE, "session-a")
        self.device.release(DEVICE, cast, "session-a")
        cast.socket_client.is_stopped = True
        with self.assertRaises(ServiceError) as error:
            self.device.connect(DEVICE, "session-b")
        self.assertEqual(error.exception.code, "cast_receiver_unavailable")
        self.device.library.get_chromecast_from_cast_info.assert_called_once()

    def test_failed_initial_connection_can_retry_without_overlapping_sockets(self):
        group = "speaker-group"
        self.device.known.return_value[group] = SimpleNamespace(host="10.54.8.12", port=32100, cast_type="group")
        for device, info in self.device.known.return_value.items():
            with self.subTest(device=device):
                cast = self.make_cast()
                self.device.library.get_chromecast_from_cast_info.reset_mock()
                self.device.library.get_chromecast_from_cast_info.side_effect = [OSError("connection failed"), cast]
                with patch("cast_service.time.sleep"):
                    self.assertIs(self.device.connect(device, "session-a"), cast)
                self.assertEqual(self.device.library.get_chromecast_from_cast_info.call_count, 2)
                self.device.library.get_chromecast_from_cast_info.assert_called_with(info, None, timeout=5, tries=None, retry_wait=2)
                self.device.release(device, cast, "session-a")

    def test_every_discovered_receiver_including_groups_reuses_connection(self):
        audio, group = "audio-device", "speaker-group"
        info = {DEVICE: self.info,
                audio: SimpleNamespace(host="10.54.8.10", port=8009, cast_type="audio"),
                group: SimpleNamespace(host="10.54.8.10", port=32100, cast_type="group")}
        casts = {device: self.make_cast() for device in info}
        self.device.known.return_value = info
        self.device.library.get_chromecast_from_cast_info.side_effect = lambda item, *args, **kwargs: next(casts[key] for key, value in info.items() if value is item)
        for device in info:
            with self.subTest(device=device):
                first = self.device.connect(device, "first")
                self.device.release(device, first, "first")
                second = self.device.connect(device, "second")
                self.assertIs(first, casts[device])
                self.assertIs(second, first)
                self.device.release(device, second, "second")
        self.assertEqual(self.device.library.get_chromecast_from_cast_info.call_count, 3)

    def test_receiver_network_wait_does_not_block_another_receiver(self):
        other = "another-receiver"
        self.device.known.return_value[other] = SimpleNamespace(host="10.54.8.10", port=8009, cast_type="audio")
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
            with self.device.device_lock(DEVICE):
                future = executor.submit(self.device.connect, other, "second")
                self.assertIs(future.result(timeout=1), self.cast)

    def test_group_coordinator_change_replaces_connection_after_release(self):
        group = "speaker-group"
        original = SimpleNamespace(host="10.54.8.12", port=32100, cast_type="group")
        moved = SimpleNamespace(host="10.54.8.10", port=32200, cast_type="group")
        self.device.known.return_value = {group: original}
        cast = self.device.connect(group, "first")
        self.device.known.return_value[group] = moved
        with self.assertRaises(ServiceError) as error:
            self.device.connect(group, "second")
        self.assertEqual(error.exception.code, "cast_receiver_busy")
        cast.disconnect.assert_not_called()
        self.device.release(group, cast, "first")
        replacement = self.make_cast()
        def stopped(**kwargs):
            cast.socket_client.is_alive.return_value = False
        cast.disconnect.side_effect = stopped
        self.device.library.get_chromecast_from_cast_info.return_value = replacement
        self.assertIs(self.device.connect(group, "second"), replacement)
        self.device.library.get_chromecast_from_cast_info.assert_called_with(moved, None, timeout=5, tries=None, retry_wait=2)

    def test_prewarm_discovers_all_receivers_and_does_not_take_session_leases(self):
        group = "speaker-group"
        self.device.known.return_value[group] = SimpleNamespace(host="10.54.8.10", port=32100, cast_type="group")
        self.device.library.get_chromecast_from_cast_info.side_effect = lambda *args, **kwargs: self.make_cast()
        with patch.object(self.device.prewarm_stop, "wait", side_effect=lambda _: self.device.prewarm_stop.set()):
            self.device.prewarm()
        self.assertEqual(set(self.device.connections), {DEVICE, group})
        self.assertFalse(self.device.borrowed)
        self.assertEqual(self.device.library.get_chromecast_from_cast_info.call_count, 2)

    def test_unknown_receiver_cannot_open_connection(self):
        with self.assertRaises(ServiceError) as error:
            self.device.connect("unknown", "first")
        self.assertEqual(error.exception.code, "cast_receiver_unavailable")
        self.device.library.get_chromecast_from_cast_info.assert_not_called()


class CastTests(unittest.TestCase):
    def test_radio_queue_preserves_display_only_album_metadata(self):
        from cast_service import music_queue_items
        track={"video":"abcdefghijk","title":"Song","artist":"Artist","duration":180,"album":"Movie","year":"1998"}
        self.assertEqual(music_queue_items([track]),[track])
        self.assertNotIn("year",music_queue_items([{**track,"year":"unknown"}])[0])
        self.assertNotIn("album",music_queue_items([{**track,"album":None}])[0])


    def setUp(self):
        self.devices = FakeDevices()
        self.controller = Controller("http://10.54.8.11:8103", self.devices, lambda *_: OWNER,
                                     lambda *_: Source(MIME_HLS, external="/iptv/cast/access/id/secret/index.m3u8"))
        self.server = serve(self.controller, "127.0.0.1", 0, MARKER)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.controller.close)

    def request(self, method, path, body=None, **headers):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=15)
        try:
            conn.request(method, path, body=body, headers=headers)
            response = conn.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            conn.close()

    def local(self, size=CHUNK * 3 + 123):
        prepared = self.controller.prepare(OWNER, {"device": DEVICE, "title": "Fixture",
                          "source": {"kind": "local", "size": size, "mime": "video/mp4"}}, {})
        return self.controller.owned(prepared["id"], OWNER), prepared["sender"]

    def persistent_song(self):
        self.controller.source_for = lambda *_: Source("audio/mp4", entry="song.m4a", release=Mock())
        result = self.controller.prepare(OWNER, {"device": DEVICE, "title": "First", "source": {"kind": "music-file", "id": "first"},
                                                "persistentMusic": True}, {})
        session = self.controller.owned(result["id"], OWNER)
        self.controller.start(session, 0, True)
        self.devices.receiver.status.app_id = "CC1AD845"
        self.devices.receiver.is_idle = False
        self.devices.media.status.content_id = session.url
        self.devices.media.status.player_state = "PLAYING"
        self.assertEqual(self.controller.status(session)["state"], "playing")
        return session

    def prepare_song_replacement(self, previous, owner=OWNER):
        result = self.controller.prepare(owner, {"device": DEVICE, "title": "Second", "source": {"kind": "music-file", "id": "second"},
                                                "replaceId": previous.id, "persistentMusic": True}, {})
        return self.controller.owned(result["id"], owner)

    def test_music_queue_snapshots_for_sequential_and_radio_sessions(self):
        first = {"video": "abcdefghijk", "title": "First", "artist": None, "duration": 60}
        second = {"video": "bcdefghijkl", "title": "Second", "duration": 61}
        playlist = {"kind": "youtube", "id": "VLPLfixture1234", "title": "Fixture Mix"}
        self.controller.source_for = lambda *_: Source(MIME_HLS, entry="audio.m3u8", next_music=Mock(), release=Mock())
        seq_data = self.controller.prepare(OWNER, {
            "device": DEVICE, "title": "First", "persistentMusic": True, "playlist": playlist,
            "source": {"kind": "music", "video": first["video"], "queue": [second]},
        }, {})
        seq_session = self.controller.owned(seq_data["id"], OWNER)
        seq_snapshot = self.controller.music_queue(seq_session)
        self.assertEqual(seq_snapshot["offset"], 0)
        self.assertEqual(seq_snapshot["current"], 0)
        self.assertEqual(seq_snapshot["length"], 2)
        self.assertEqual([t["video"] for t in seq_snapshot["tracks"]], [first["video"], second["video"]])
        self.assertEqual(seq_snapshot["playlist"], playlist)
        self.controller.release(seq_session, stop_receiver=False)

        self.controller.radio_tracks = Mock(return_value=[second])
        radio_data = self.controller.prepare(OWNER, {
            "device": DEVICE, "title": "First", "persistentMusic": True,
            "source": {"kind": "music", "video": first["video"], "queue": [second],
                       "radio": {"title": "My Radio", "seedIds": [first["video"]], "current": first}},
        }, {})
        radio_session = self.controller.owned(radio_data["id"], OWNER)
        radio_snapshot = self.controller.music_queue(radio_session)
        self.assertEqual(radio_snapshot["offset"], 0)
        self.assertEqual(radio_snapshot["current"], 0)
        self.assertEqual(radio_snapshot["length"], 2)
        self.assertEqual([t["video"] for t in radio_snapshot["tracks"]], [first["video"], second["video"]])
        self.assertEqual(radio_snapshot["tracks"][0]["artist"], "")
        self.assertIsNone(radio_snapshot["playlist"])
        self.controller.release(radio_session, stop_receiver=False)

    def test_music_replacement_retains_old_source_until_new_url_observed(self):
        old = self.persistent_song()
        new = self.prepare_song_replacement(old)
        self.assertEqual(self.controller.status(old)["state"], "playing")
        self.assertNotEqual(old.url, new.url)
        self.controller.start(new, 0, True)
        self.assertEqual(self.devices.connect_count, 1)
        self.assertEqual(self.devices.borrowed[DEVICE], new.id)
        self.assertEqual(self.controller.status(new)["state"], "loading")
        old.source.release.assert_not_called()
        self.assertIs(self.controller.receiver_session(old.id, old.receiver), old)
        with self.assertRaises(ServiceError):
            self.controller.owned(old.id, OWNER)
        self.devices.receiver.socket_client.receiver_controller.send_message.assert_not_called()
        self.devices.media.status.content_id = new.url
        self.assertEqual(self.controller.status(new)["state"], "playing")
        self.assertTrue(old.closed)
        old.source.release.assert_called_once()
        self.assertEqual(self.devices.borrowed[DEVICE], new.id)
        with self.assertRaises(ServiceError):
            self.controller.receiver_session(old.id, old.receiver)
        self.controller.stop(new)
        new.source.release.assert_called_once()

    def test_staged_music_can_cancel_without_interfering_with_playback(self):
        old = self.persistent_song()
        with self.assertRaises(ServiceError):
            self.prepare_song_replacement(old, OTHER)
        new = self.prepare_song_replacement(old)
        with self.assertRaises(ServiceError):
            self.prepare_song_replacement(old)
        self.controller.stop(new)
        self.assertEqual(self.controller.status(old)["state"], "playing")
        self.assertEqual(self.devices.borrowed[DEVICE], old.id)
        old.source.release.assert_not_called()
        new.source.release.assert_called_once()

    def test_replacement_never_overwrites_foreign_app_or_content(self):
        old = self.persistent_song()
        new = self.prepare_song_replacement(old)
        self.devices.media.status.content_id = "http://foreign/audio.mp4"
        with self.assertRaises(ServiceError) as error:
            self.controller.start(new, 0, True)
        self.assertEqual(error.exception.code, "cast_not_owned")
        self.assertEqual(self.devices.borrowed[DEVICE], old.id)
        self.assertEqual(self.devices.media.play_media.call_count, 1)
        self.devices.receiver.socket_client.receiver_controller.send_message.assert_not_called()
        old.source.release.assert_not_called()
        new.source.release.assert_called_once()

    def test_uncertain_music_replacement_restores_old_lease_after_deadline(self):
        old = self.persistent_song()
        new = self.prepare_song_replacement(old)
        self.devices.media.play_media.side_effect = OSError("lost acknowledgement")
        self.controller.start(new, 0, True)
        self.assertEqual(self.controller.status(new)["state"], "loading")
        new.started_at -= 61
        with self.assertRaises(ServiceError) as error:
            self.controller.status(new)
        self.assertEqual(error.exception.code, "cast_ended")
        self.assertEqual(self.devices.borrowed[DEVICE], old.id)
        self.assertEqual(self.controller.status(old)["state"], "playing")
        old.source.release.assert_not_called()
        new.source.release.assert_called_once()

    def test_disconnect_during_uncertain_replacement_stops_old_grant(self):
        old = self.persistent_song()
        new = self.prepare_song_replacement(old)
        self.controller.start(new, 0, True)
        self.controller.stop(new)
        self.assertTrue(old.closed)
        self.assertTrue(new.closed)
        self.assertNotIn(DEVICE, self.devices.borrowed)
        self.devices.receiver.socket_client.receiver_controller.send_message.assert_called_once()

    def test_receiver_disconnect_stops_current_replacement_and_is_idempotent(self):
        old = self.persistent_song()
        new = self.prepare_song_replacement(old)
        self.controller.start(new, 0, True)
        self.controller.disconnect_device(OTHER, DEVICE)
        self.assertFalse(old.closed or new.closed)
        self.controller.disconnect_device(OWNER, DEVICE)
        self.controller.disconnect_device(OWNER, DEVICE)
        self.assertTrue(old.closed and new.closed)
        self.assertNotIn(DEVICE, self.devices.borrowed)
        self.devices.receiver.socket_client.receiver_controller.send_message.assert_called_once()

    def test_receiver_disconnect_cancels_in_flight_prepare(self):
        entered, resume = threading.Event(), threading.Event()
        source = Source("audio/mp4", entry="song.m4a", release=Mock())
        def prepare_source(*args):
            entered.set()
            self.assertTrue(resume.wait(5))
            return source
        self.controller.source_for = prepare_source
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(self.controller.prepare, OWNER, {"device": DEVICE, "title": "Pending", "source": {"kind": "music-file", "id": "pending"}}, {})
            try:
                self.assertTrue(entered.wait(5))
                self.controller.disconnect_device(OWNER, DEVICE)
            finally:
                resume.set()
            with self.assertRaises(ServiceError) as error:
                future.result(timeout=5)
            self.assertEqual(error.exception.code, "cast_ended")
        source.release.assert_called_once()
        self.assertFalse(self.controller.sessions)
        self.assertFalse(self.controller.reservations)

    def test_disconnect_owns_both_current_and_pending_replacement_urls(self):
        old = self.persistent_song()
        new = self.prepare_song_replacement(old)
        self.controller.start(new, 0, True)
        self.devices.media.update_status.side_effect = lambda callback_function: callback_function(True, {
            "type":"MEDIA_STATUS", "status":[{"playerState":"PLAYING", "media":{"contentId":old.url},
                "extendedStatus":{"playerState":"LOADING", "media":{"contentId":new.url}}}]})
        self.controller.stop(new)
        self.assertTrue(old.closed and new.closed)
        self.devices.receiver.socket_client.receiver_controller.send_message.assert_called_once()

    def test_finished_music_lease_can_replace_owned_idle_app(self):
        old = self.persistent_song()
        self.devices.media.status.player_state = "IDLE"
        self.devices.media.status.idle_reason = "FINISHED"
        self.assertEqual(self.controller.status(old)["state"], "finished")
        old.finished_since -= 20
        old.touched -= 20
        self.assertFalse(old.expired())
        self.devices.media.status.content_id = None
        new = self.prepare_song_replacement(old)
        self.controller.start(new, 0, True)
        self.assertEqual(self.devices.connect_count, 1)
        self.devices.receiver.socket_client.receiver_controller.send_message.assert_not_called()

    def prepare_persistent_video(self, previous=None, kind="relay-vod", identifier=None):
        # Independent capability paths even for a second selection of the
        # same finite movie with a different caption preference.
        self.controller.source_for = lambda *_: Source(MIME_HLS, entry="video.m3u8", release=Mock())
        descriptor = {"kind":kind,"id":identifier} if identifier else {"kind":kind}
        payload = {"device": DEVICE, "title":"Video", "source":descriptor, "persistentVideo":True}
        if previous:
            payload["replaceId"] = previous.id
        result = self.controller.prepare(OWNER, payload, {})
        return self.controller.owned(result["id"], OWNER)

    def test_video_replaces_owned_receiver_with_fresh_source_and_resume_position(self):
        old = self.prepare_persistent_video()
        self.controller.start(old, 0, True)
        self.devices.receiver.status.app_id = "CC1AD845"
        self.devices.receiver.is_idle = False
        self.devices.media.status.content_id = old.url
        self.devices.media.status.player_state = "PLAYING"
        self.assertEqual(self.controller.status(old)["state"], "playing")
        self.assertTrue(self.controller.active(OWNER)[0]["persistentVideo"])
        new = self.prepare_persistent_video(old)
        self.controller.start(new, 37, False)
        self.assertEqual(self.devices.connect_count, 1)
        self.devices.receiver.socket_client.receiver_controller.send_message.assert_not_called()
        old.source.release.assert_not_called()
        self.assertEqual(self.devices.media.play_media.call_args.kwargs["current_time"], 37)
        self.assertFalse(self.devices.media.play_media.call_args.kwargs["autoplay"])
        self.devices.media.status.content_id = new.url
        self.devices.media.status.player_state = "PAUSED"
        self.assertEqual(self.controller.status(new)["state"], "paused")
        self.assertEqual(self.controller.active(OWNER)[0]["id"], new.id)
        old.source.release.assert_called_once()
        self.assertEqual(self.devices.borrowed[DEVICE], new.id)

    def test_explicit_google_cast_replaces_music_with_video_and_back(self):
        music = self.persistent_song()
        video = self.prepare_persistent_video(music)
        self.controller.start(video, 0, True)
        self.devices.media.status.content_id = video.url
        self.assertEqual(self.controller.status(video)["state"], "playing")
        self.assertTrue(music.closed)
        self.controller.source_for = lambda *_: Source("audio/mp4", entry="audio.m4a", release=Mock())
        second_music = self.prepare_song_replacement(video)
        self.controller.start(second_music, 0, True)
        self.devices.media.status.content_id = second_music.url
        self.assertEqual(self.controller.status(second_music)["state"], "playing")
        self.assertTrue(video.closed)
        self.assertEqual(self.devices.connect_count, 1)
        self.devices.receiver.socket_client.receiver_controller.send_message.assert_not_called()

    def test_direct_video_replacement_rejects_reuse_of_rotating_source_ticket(self):
        for kind in ("relay", "onetube"):
            with self.subTest(kind=kind):
                old = self.prepare_persistent_video(kind=kind,identifier="existing-source")
                self.controller.start(old, 0, True)
                self.devices.receiver.status.app_id = "CC1AD845"
                self.devices.media.status.content_id = old.url
                self.devices.media.status.player_state = "PLAYING"
                self.controller.status(old)
                with self.assertRaises(ServiceError) as error:
                    self.prepare_persistent_video(old,kind,"existing-source")
                self.assertEqual(error.exception.code, "cast_replacement_requires_fresh_source")
                old.source.release.assert_not_called()
                self.controller.release(old, stop_receiver=False)

    def test_detachable_video_marker_authorizes_only_independent_finite_grants(self):
        for kind, source, expected in (
                ("relay-vod", Source(MIME_HLS, external="/iptv/cast/access/movie/secret/a0.m3u8", release=Mock()), True),
                ("onetube", Source(MIME_HLS, external="/iptv/cast/access/tube/secret/a0.m3u8", release=Mock()), True),
                ("relay", Source(MIME_HLS, external="/iptv/cast/access/live/secret/index.m3u8", live=True), False),
                ("onetube", Source(MIME_HLS, external="/onetube/web/media/receiver/id/secret/master.m3u8", live=True), False)):
            with self.subTest(kind=kind, expected=expected):
                self.controller.source_for = lambda *_: source
                result = self.controller.prepare(OWNER, {"device":DEVICE,"title":"Video","source":{"kind":kind},
                                                        "persistentVideo":True}, {})
                self.assertEqual(result["detachableVideo"], expected)
                session = self.controller.owned(result["id"], OWNER)
                self.controller.start(session, 0, True)
                self.devices.receiver.status.app_id = "CC1AD845"
                self.devices.media.status.content_id = session.url
                self.devices.media.status.player_state = "PLAYING"
                self.assertEqual(self.controller.active(OWNER)[0]["detachableVideo"], expected)
                self.controller.release(session, stop_receiver=False)

    def test_same_shared_list_can_prepare_in_separate_rooms(self):
        second_device = "00000000-0000-4000-8000-000000000002"
        self.devices.list = lambda: [{"id": DEVICE, "name": "Room one", "kind": "audio"},
                                     {"id": second_device, "name": "Room two", "kind": "audio"}]
        self.controller.source_for = lambda *_: Source("audio/mp4", entry="track0001.m4a",
            native_items=(("track0001.m4a", "Shared song", "Artist", 180),))
        descriptor = {"kind": "music-shared", "id": "00000000-0000-4000-8000-000000000003"}
        first = self.controller.prepare(OWNER, {"device": DEVICE, "title": "Shared", "source": descriptor}, {})
        second = self.controller.prepare(OWNER, {"device": second_device, "title": "Shared", "source": descriptor}, {})
        self.assertNotEqual(first["id"], second["id"])
        self.assertNotEqual(self.controller.owned(first["id"], OWNER).url,
                            self.controller.owned(second["id"], OWNER).url)

    def test_receiver_mute_and_volume_state(self):
        session, _ = self.local()
        self.controller.start(session, 0, True)
        self.devices.media.status.content_id = session.url
        self.devices.media.status.player_state = "PLAYING"
        self.devices.receiver.status.app_id = "CC1AD845"
        self.devices.receiver.status.volume_level = 0.4
        self.devices.receiver.status.volume_muted = False
        status = self.controller.status(session)
        self.assertEqual((status["volume"], status["muted"]), (0.4, False))
        self.controller.command(session, "mute", True)
        self.devices.receiver.set_volume_muted.assert_called_once_with(True)
        self.devices.receiver.status.volume_muted = True
        self.controller.command(session, "volume", 0.25)
        self.devices.receiver.set_volume.assert_called_once_with(0.25)
        self.devices.receiver.set_volume_muted.assert_called_with(False)
        with self.assertRaises(ServiceError):
            self.controller.command(session, "mute", 1)

    def test_receiver_native_queue_keeps_all_tracks_and_stop_is_retryable(self):
        self.devices.receiver.status.app_id = "CC1AD845"
        items = tuple((f"track{i:04}.m4a", "🎵" * 200, "Artist", 20) for i in range(500))
        source = Source("audio/mp4", entry=items[0][0], native_items=items, release=Mock())
        self.controller.source_for = lambda *_: source
        data = self.controller.prepare(OWNER, {"device": DEVICE, "title": "Playlist",
            "source": {"kind": "music-retained", "id": "fixture"}}, {})
        session = self.controller.owned(data["id"], OWNER)
        self.devices.media.status.media_session_id = 123
        messages = []
        def send(message, inc_session_id, callback_function):
            messages.append(message)
            self.assertLess(len(json.dumps(message).encode()), 64 * 1024)
            if message["type"] == "QUEUE_LOAD":
                self.devices.media.status.content_id = message["items"][0]["media"]["contentId"]
                self.devices.media.status.player_state = "PAUSED"
            callback_function(True, {})
        self.devices.media.send_message.side_effect = send
        self.controller.start(session, 0, True)
        self.assertEqual(messages[0]["type"], "QUEUE_LOAD")
        self.assertFalse(messages[0]["autoplay"])
        self.assertTrue(all(message["type"] == "QUEUE_INSERT" for message in messages[1:]))
        self.assertEqual(sum(len(message["items"]) for message in messages), 500)
        self.devices.media.play.assert_called_once()
        self.devices.media.status.content_id = self.controller.base + session.prefix + items[7][0]
        self.devices.media.status.player_state = "PLAYING"
        self.assertEqual(self.controller.status(session)["queueOffset"], 7)
        self.assertEqual(self.controller.status(session)["queueLength"], 500)
        self.controller.command(session, "next", None)
        self.devices.media.queue_next.assert_called_once()
        stop_app = self.devices.receiver.socket_client.receiver_controller.send_message
        stop_app.side_effect = OSError("fixture interrupted")
        with self.assertRaises(ServiceError):
            self.controller.stop(session)
        self.assertIs(self.controller.owned(session.id, OWNER), session)
        source.release.assert_not_called()
        self.assertTrue(self.controller.active(OWNER)[0]["status"]["disconnectPending"])
        stop_app.side_effect = self.devices.stop_app
        self.controller.stop(session)
        self.assertFalse(self.devices.app_running)
        source.release.assert_called_once()

    def test_online_hls_queue_preloads_and_appends_without_reloading(self):
        first={"video":"abcdefghijk","title":"First","artist":"Artist","duration":60}
        second={"video":"bcdefghijkl","title":"Second","artist":"Artist","duration":61}
        third={"video":"cdefghijklm","title":"Third","artist":"Artist","duration":62}
        def manifest(child,range_header,prefix):
            return Upstream(200,MIME_HLS,("#EXTM3U\n"+prefix+"audio-0.ts\n").encode())
        upcoming=Source(MIME_HLS,entry="audio.m3u8",read=Mock(side_effect=manifest),info={"hlsSegmentFormat":"ts"},release=Mock(),warm=Mock())
        first_source=Source(MIME_HLS,entry="audio.m3u8",read=manifest,info={"hlsSegmentFormat":"ts"},next_music=Mock(return_value=upcoming))
        online=OnlineMusicQueue(first,[second],first_source)
        source=Source(MIME_HLS,entry=online.entry(0),info={"hlsSegmentFormat":"ts"},native_items=online.items(),read=online.read,release=online.close,online_queue=online,next_music=first_source.next_music)
        self.controller.source_for=lambda *_:source
        self.devices.receiver.status.app_id="CC1AD845"
        self.devices.media.status.media_session_id=123
        messages=[]
        def send(message,inc_session_id,callback_function):
            messages.append(message)
            if message["type"]=="QUEUE_LOAD":
                self.devices.media.status.content_id=message["items"][0]["media"]["contentId"]
                self.devices.media.status.player_state="PLAYING"
                self.devices.media.status.duration=60
            callback_function(True,{})
        self.devices.media.send_message.side_effect=send
        data=self.controller.prepare(OWNER,{"device":DEVICE,"title":"Radio","source":{"kind":"music","id":"fixture","queue":[second]}},{})
        session=self.controller.owned(data["id"],OWNER)
        self.controller.start(session,0,True)
        self.assertEqual(messages[0]["type"],"QUEUE_LOAD")
        self.assertEqual(messages[0]["items"][1]["preloadTime"],30)
        self.assertEqual(messages[0]["items"][1]["media"]["hlsSegmentFormat"],"ts")
        self.assertEqual(self.controller.status(session)["queueLength"],2)
        deadline=time.monotonic()+3
        while not upcoming.warm.called and time.monotonic()<deadline:time.sleep(.02)
        upcoming.warm.assert_called_once()
        response=source.read("track0001/index.m3u8",None,session.prefix)
        self.assertIn((session.prefix+"track0001/audio-0.ts").encode(),response.body)
        first_source.next_music.assert_called_once_with(second["video"],force_ts=True)
        self.assertEqual(self.controller.append_music(session,{"queue":[third],"expectedLength":2}),{"queueLength":3})
        self.assertEqual(messages[-1]["type"],"QUEUE_INSERT")
        self.assertEqual(self.controller.append_music(session,{"queue":[third],"expectedLength":2}),{"queueLength":3})
        self.assertEqual(len(messages),2)
        fourth={"video":"defghijklmn","title":"Fourth","artist":"Artist","duration":63}
        with patch.object(self.controller,"send_queue_message",side_effect=ServiceError(504,"cast_queue_ack_timeout")):
            self.assertEqual(self.controller.append_music(session,{"queue":[fourth],"expectedLength":3}),{"queueLength":4})
            self.assertEqual(self.controller.append_music(session,{"queue":[fourth],"expectedLength":3}),{"queueLength":4})
        self.assertEqual(session.uncertain_queue_length,3)
        self.devices.media.status.content_id=self.controller.base+session.prefix+online.entry(1)
        self.assertEqual(self.controller.status(session)["queueOffset"],1)
        self.assertTrue(self.controller.owns_media(session,self.controller.base+session.prefix+online.entry(2)))
        self.devices.media.status.player_state="IDLE"
        self.devices.media.status.idle_reason="ERROR"
        self.assertEqual(self.controller.status(session)["state"],"loading")
        self.controller.status(session)
        self.devices.media.queue_next.assert_called_once()
        self.controller.stop(session)
        self.assertTrue(online.closed)

    def test_radio_refills_with_sender_absent_and_recovers_queue_rejection(self):
        first={"video":"abcdefghijk","title":"First","artist":"Artist","duration":60}
        second={"video":"bcdefghijkl","title":"Second","artist":"Artist","duration":61}
        third={"video":"cdefghijklm","title":"Third","artist":"Artist","duration":62}
        fourth={"video":"defghijklmn","title":"Fourth","artist":"Artist","duration":63}
        subsequent=Source(MIME_HLS,entry="audio.m3u8",info={"hlsSegmentFormat":"ts"},release=Mock())
        first_source=Source(MIME_HLS,entry="audio.m3u8",info={"hlsSegmentFormat":"ts"},next_music=Mock(return_value=subsequent))
        online=OnlineMusicQueue(first,[second],first_source)
        source=Source(MIME_HLS,entry=online.entry(0),info={"hlsSegmentFormat":"ts"},native_items=online.items(),read=online.read,
                      release=online.close,online_queue=online,next_music=first_source.next_music)
        self.controller.source_for=lambda *_:source
        self.controller.radio_tracks=Mock(side_effect=[[third],[fourth]])
        self.devices.receiver.status.app_id="CC1AD845"
        self.devices.media.status.media_session_id=123
        messages=[]
        def send(message,inc_session_id,callback_function):
            messages.append(message)
            if message["type"]=="QUEUE_LOAD":
                self.devices.media.status.content_id=message["items"][0]["media"]["contentId"]
                self.devices.media.status.player_state="PLAYING"
                self.devices.media.status.duration=60
            callback_function(len(messages)<3,{})
        self.devices.media.send_message.side_effect=send
        prepared=self.controller.prepare(OWNER,{"device":DEVICE,"title":"Radio","source":{"kind":"music","id":"fixture","queue":[second],
            "radio":{"title":"My station","seedIds":[first["video"]],"current":first,"latest":True,"shuffle":True}}},{})
        session=self.controller.owned(prepared["id"],OWNER)
        self.controller.start(session,0,True)
        # No sender status/append invocation. The relay's janitor alone
        # appends a fresh batch, then keeps material after receiver rejection.
        deadline=time.monotonic()+7
        while not session.radio.ready and time.monotonic()<deadline:time.sleep(.05)
        self.assertEqual(session.radio.tracks,[first,second,third])
        self.assertEqual(session.radio.ready,[fourth])
        self.assertEqual([message["type"] for message in messages],["QUEUE_LOAD","QUEUE_INSERT","QUEUE_INSERT"])
        self.assertIn(second["video"],self.controller.radio_tracks.call_args_list[0].args[1])
        self.assertEqual(self.controller.radio_tracks.call_args_list[0].kwargs,{"latest":True,"shuffle":True})
        with self.assertRaises(ServiceError):
            self.controller.append_music(session,{"queue":[fourth],"expectedLength":3})
        self.devices.media.status.content_id=self.controller.base+session.prefix+online.entry(2)
        self.devices.media.status.player_state="IDLE"
        self.devices.media.status.idle_reason="FINISHED"
        deadline=time.monotonic()+5
        while session.queue_offset!=3 and time.monotonic()<deadline:time.sleep(.05)
        self.assertEqual(session.queue_offset,3)
        self.assertEqual(session.title,"Fourth")
        self.assertTrue(online.closed)
        self.devices.media.status.content_id=session.url
        self.devices.media.status.player_state="PLAYING"
        self.devices.media.status.idle_reason=None
        status=self.controller.status(session,touch=False)
        self.assertEqual(status["radioQueue"]["tracks"][-1],fourth)
        self.assertTrue(status["radioQueue"]["latest"] and status["radioQueue"]["shuffle"])
        self.assertEqual(status["queueOffset"],3)
        self.controller.stop(session)
        self.assertTrue(session.closed)

    def test_radio_single_track_starts_before_mixed_station_refill(self):
        first={"video":"abcdefghijk","title":"First","artist":"Artist","duration":60}
        next_track={"video":"bcdefghijkl","title":"Next","artist":"Artist","duration":61}
        seeds=[first["video"],next_track["video"]]
        initial=Source(MIME_HLS,entry="audio.m3u8",info={"hlsSegmentFormat":"ts"},next_music=Mock())
        queue=OnlineMusicQueue(first,[],initial)
        self.controller.source_for=lambda *_:Source(MIME_HLS,entry=queue.entry(0),
            info={"hlsSegmentFormat":"ts"},native_items=queue.items(),read=queue.read,
            release=queue.close,online_queue=queue,next_music=initial.next_music)
        self.controller.radio_tracks=Mock(return_value=[next_track])
        self.devices.receiver.status.app_id="CC1AD845"
        self.devices.media.status.media_session_id=123
        messages=[]
        def send(message,inc_session_id,callback_function):
            messages.append(message)
            if message["type"]=="QUEUE_LOAD":
                self.devices.media.status.content_id=message["items"][0]["media"]["contentId"]
                self.devices.media.status.player_state="PLAYING"
                self.devices.media.status.duration=60
            callback_function(True,{})
        self.devices.media.send_message.side_effect=send
        prepared=self.controller.prepare(OWNER,{"device":DEVICE,"title":"Radio","source":{"kind":"music","id":"fixture","queue":[],
            "radio":{"title":"My station","seedIds":seeds,"current":first}}},{})
        session=self.controller.owned(prepared["id"],OWNER)
        self.controller.start(session,0,True)
        self.assertEqual(len(messages[0]["items"]),1)
        deadline=time.monotonic()+5
        while len(session.radio.tracks)<2 and time.monotonic()<deadline:
            time.sleep(.025)
        self.assertEqual(session.radio.tracks,[first,next_track])
        self.assertEqual([message["type"] for message in messages[:2]],["QUEUE_LOAD","QUEUE_INSERT"])
        self.assertEqual(self.controller.radio_tracks.call_args_list[0].args,(seeds,[first["video"]]))

    def test_expired_warmed_music_source_reopens_the_same_track(self):
        track={"video":"abcdefghijk","title":"First"}
        expired=Source(MIME_HLS,entry="audio.m3u8",info={"hlsSegmentFormat":"ts"},available=lambda:False,release=Mock())
        ready=Source(MIME_HLS,entry="audio.m3u8",info={"hlsSegmentFormat":"ts"},read=Mock(return_value=Upstream(200,MIME_HLS,b"#EXTM3U")),release=Mock())
        expired.next_music=Mock(return_value=ready)
        queue=OnlineMusicQueue(track,[],expired)
        self.assertEqual(queue.read("track0000/index.m3u8",None,"/fixture/").body,b"#EXTM3U")
        expired.next_music.assert_called_once_with(track["video"],force_ts=True)
        expired.release.assert_called_once()
        queue.close();ready.release.assert_called_once()

    def test_online_queue_rejecting_native_commands_uses_sequential_playback(self):
        first=Source(MIME_HLS,entry="audio.m3u8",info={"hlsSegmentFormat":"ts"},next_music=Mock())
        track={"video":"abcdefghijk","title":"First"}
        next_track={"video":"bcdefghijkl","title":"Next"}
        online=OnlineMusicQueue(track,[next_track],first)
        source=Source(MIME_HLS,entry=online.entry(0),native_items=online.items(),online_queue=online,next_music=first.next_music,read=online.read,release=online.close)
        self.controller.source_for=lambda *_:source
        self.devices.media.send_message.side_effect=lambda *args,**kwargs:kwargs["callback_function"](False,{})
        data=self.controller.prepare(OWNER,{"device":DEVICE,"title":"Radio","source":{"kind":"music","id":"fixture","queue":[next_track]}},{})
        session=self.controller.owned(data["id"],OWNER)
        self.controller.start(session,0,True)
        self.assertIs(session.source,first)
        self.devices.media.play_media.assert_called_once()
        self.assertEqual(session.queue,[(next_track["video"],next_track["title"])])
        self.assertTrue(online.closed)

    def test_disconnect_idle_owned_app_and_protect_foreign_media(self):
        self.devices.receiver.status.app_id = "CC1AD845"
        session,_ = self.local()
        self.controller.start(session,0,True)
        self.devices.media.status.content_id=session.url
        self.devices.media.status.player_state="PLAYING"
        self.controller.status(session)
        self.devices.media.status.content_id=None
        self.devices.media.status.player_state="IDLE"
        self.controller.stop(session)
        self.assertFalse(self.devices.app_running)
        self.assertEqual(self.controller.active(OWNER),[])
        self.devices.app_running=True
        session,_ = self.local()
        self.controller.start(session,0,True)
        self.devices.media.status.content_id=session.url
        self.devices.media.status.player_state="PLAYING"
        self.controller.status(session)
        self.devices.media.status.content_id="https://example.invalid/foreign.mp4"
        self.controller.stop(session)
        self.assertTrue(self.devices.app_running)
        self.assertEqual(self.controller.active(OWNER),[])

    def test_disconnect_when_owned_media_channel_is_unresponsive(self):
        self.devices.receiver.status.app_id = "CC1AD845"
        session,_=self.local()
        self.controller.start(session,0,True)
        self.devices.media.status.content_id=session.url
        self.devices.media.status.player_state="BUFFERING"
        self.controller.status(session)
        self.devices.media.update_status.side_effect=lambda **kw: kw["callback_function"](False,None)
        self.controller.stop(session)
        self.assertFalse(self.devices.app_running)
        self.assertEqual(self.controller.active(OWNER),[])

    def test_disconnect_unresponsive_channel_does_not_stop_replaced_media(self):
        self.devices.receiver.status.app_id = "CC1AD845"
        session,_=self.local()
        self.controller.start(session,0,True)
        self.devices.media.status.content_id=session.url
        self.devices.media.status.player_state="PLAYING"
        self.controller.status(session)
        self.devices.media.status.content_id="https://example.invalid/foreign.mp4"
        self.devices.media.update_status.side_effect=lambda **kw: kw["callback_function"](False,None)
        with self.assertRaises(ServiceError):
            self.controller.stop(session)
        self.assertTrue(self.devices.app_running)
        self.assertTrue(self.controller.active(OWNER)[0]["status"]["disconnectPending"])

    def test_phone_playlist_range_and_same_position_resume(self):
        items=[{"size":6,"title":"First","artist":"A","duration":20},{"size":8,"title":"Second","artist":"B","duration":20}]
        prepared=self.controller.prepare(OWNER,{"device":DEVICE,"title":"Phone playlist","source":{"kind":"local-music","localQueue":items}}, {})
        session=self.controller.owned(prepared["id"],OWNER)
        # Read-ahead serves a bounded chunk spanning adjacent private files.
        chunk=session.source.file.next()
        self.assertEqual((chunk["offset"],chunk["length"]),(0,14))
        session.source.file.submit(chunk["id"],b"ABCDEFabcdefgh")
        status,headers,body=self.request("GET",session.prefix+"track0002.m4a",**{"Range":"bytes=2-5"})
        self.assertEqual((status,body),(206,b"cdef"))
        self.assertEqual(headers["Content-Range"],"bytes 2-5/8")
        self.assertEqual(self.request("GET",session.prefix+"track0003.m4a")[0],404)
        self.devices.media.status.media_session_id=123
        messages=[]
        def send(message,inc_session_id,callback_function):
            messages.append(message)
            self.devices.media.status.content_id=message["items"][0]["media"]["contentId"]
            self.devices.media.status.player_state="PLAYING"
            callback_function(True,{})
        self.devices.media.send_message.side_effect=send
        self.controller.start(session,0,True)
        self.devices.media.status.content_id=self.controller.base+session.prefix+"track0002.m4a"
        self.devices.media.status.adjusted_current_time=7
        self.controller.status(session)
        self.devices.media.status.player_state="IDLE"
        self.devices.media.status.idle_reason="ERROR"
        self.devices.media.status.adjusted_current_time=0
        self.assertFalse(session.file_waiting)
        state=self.controller.status(session)
        self.assertTrue(state["waitingForDevice"])
        self.assertEqual((state["state"],state["position"],state["queueOffset"]),("paused",7,1))
        self.assertEqual(self.controller.active(OTHER),[])
        self.assertEqual(self.controller.active(OWNER)[0]["id"],session.id)
        sender=self.controller.reconnect_sender(session)
        self.assertNotEqual(sender["sender"],prepared["sender"])
        self.assertEqual(sender["size"],14)
        self.controller.command(session,"play",None)
        self.assertEqual(messages[-1]["currentTime"],7)
        self.assertTrue(messages[-1]["items"][0]["media"]["contentId"].endswith("track0002.m4a"))
        self.devices.media.status.player_state="IDLE"
        self.devices.media.status.idle_reason="CANCELLED"
        self.assertFalse(self.controller.can_resume_file(session,self.devices.media.status))

    def test_http_control_and_owner(self):
        request = json.dumps({"profile": 1, "profileUuid": DEVICE}).encode()
        status, _, _ = self.request("POST", "/cast/web/devices", request, **{"Content-Type": "application/json"})
        self.assertEqual(status, 403)
        status, _, body = self.request("POST", "/cast/web/devices", request, **{
            "Content-Type": "application/json", "X-Nuvio-Cast-LAN": MARKER})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["devices"][0]["id"], DEVICE)
        session, _ = self.local()
        with self.assertRaises(ServiceError):
            self.controller.owned(session.id, OTHER)
        with self.assertRaises(ServiceError):
            self.controller.lookup({})
        with self.assertRaises(ServiceError):
            self.local()
        self.controller.start(session, 9, True)
        self.devices.media.play_media.assert_called_once()
        self.devices.media.status.content_id = session.url
        self.assertEqual(self.controller.status(session)["state"], "loading")
        self.devices.media.status.player_state = "PLAYING"
        self.devices.media.status.adjusted_current_time = 10
        self.devices.media.status.duration = 15
        self.assertEqual(self.controller.status(session), {"state": "playing", "position": 10, "duration": 15, "queueOffset": 0})
        self.controller.command(session, "seek", 12)
        self.devices.media.seek.assert_called_once_with(12)
        self.devices.media.status.content_id = None
        self.devices.media.status.player_state = "IDLE"
        self.devices.media.status.idle_reason = "FINISHED"
        self.assertEqual(self.controller.status(session)["position"], 15)
        with self.assertRaises(ServiceError):
            self.controller.command(session, "pause", None)

    def test_byte_range_and_sender_isolation(self):
        session, sender = self.local()
        path = session.prefix + "file"
        self.assertEqual(self.request("GET", path.replace(session.receiver, "b" * 64))[0], 403)
        self.assertEqual(self.request("GET", "/cast/web/next/" + session.id,
                                     **{"X-Nuvio-Cast-LAN": MARKER, "X-Nuvio-Cast-Sender": "b" * 64})[0], 403)
        self.assertEqual(self.request("HEAD", path)[1]["Content-Length"], str(session.source.file.size))
        self.assertEqual(self.request("GET", path, **{"Range": "bytes=9999999999-"})[0], 416)
        headers = {"X-Nuvio-Cast-LAN": MARKER, "X-Nuvio-Cast-Sender": sender}
        with concurrent.futures.ThreadPoolExecutor() as pool:
            future = pool.submit(self.request, "GET", path, **{"Range": f"bytes={CHUNK-20}-{CHUNK+19}"})
            for byte in (17, 29):
                status, _, body = self.request("GET", "/cast/web/next/" + session.id, **headers)
                self.assertEqual(status, 200)
                chunk = json.loads(body)["request"]
                self.assertIsNotNone(chunk)
                route = f"/cast/web/chunk/{session.id}/{chunk['id']}"
                status, _, _ = self.request("POST", route, bytes([byte]) * chunk["length"],
                                          **{**headers, "Content-Type": "application/octet-stream"})
                self.assertEqual(status, 200)
            status, response, data = future.result(15)
        self.assertEqual(status, 206)
        self.assertEqual(response["Content-Range"], f"bytes {CHUNK-20}-{CHUNK+19}/{session.source.file.size}")
        self.assertEqual(data, bytes([17]) * 20 + bytes([29]) * 20)
        self.controller.release(session)
        self.assertEqual(self.request("GET", path)[0], 410)
        self.assertEqual(session.source.file.cached_bytes, 0)

    def test_external_grant_is_scoped_and_revoked(self):
        data = self.controller.prepare(OWNER, {"device": DEVICE, "title": "Fixture", "source": {"kind": "relay"}}, {})
        session = self.controller.owned(data["id"], OWNER)
        self.controller.authorize_external("/iptv/cast/access/id/secret/part.ts")
        self.controller.authorize_external("/iptv/cast/access/id/secret/index.m3u8")
        self.controller.authorize_external("/iptv/cast/access/id/secret/variant.m3u8")
        self.assertEqual(session.external_requests, {"manifest", "playlist", "media"})
        headers = {"X-Forwarded-Uri": "/iptv/cast/access/id/secret/part.ts"}
        self.assertEqual(self.request("GET", "/cast/internal/authorize", **headers)[0], 200)
        self.assertEqual(self.request("OPTIONS", "/cast/internal/authorize", **headers)[0], 204)
        for bad in ("/iptv/cast/access/id/other/part.ts", "/iptv/cast/access/id/secret/../part.ts",
                    "/iptv/cast/access/id/secret/part.ts?x=1"):
            with self.assertRaises(ServiceError):
                self.controller.authorize_external(bad)
        self.controller.release(session)
        self.assertEqual(self.request("OPTIONS", "/cast/internal/authorize", **headers)[0], 403)
        with self.assertRaises(ServiceError):
            self.controller.authorize_external("/iptv/cast/access/id/secret/part.ts")

    def test_concurrent_prepare_reserves_owner_source_before_grant(self):
        second = "00000000-0000-4000-8000-000000000002"
        self.devices.list = lambda: [{"id": DEVICE}, {"id": second}]
        entered, resume = threading.Event(), threading.Event()
        def source_for(*args):
            entered.set()
            resume.wait(3)
            return Source(MIME_HLS, external="/iptv/cast/access/id/secret/index.m3u8")
        self.controller.source_for = Mock(side_effect=source_for)
        def prepare(device):
            return self.controller.prepare(OWNER, {"device": device, "title": "Fixture",
                                     "source": {"kind": "relay", "id": "same"}}, {})
        with concurrent.futures.ThreadPoolExecutor() as pool:
            first = pool.submit(prepare, DEVICE)
            self.assertTrue(entered.wait(2))
            try:
                with self.assertRaises(ServiceError):
                    prepare(second)
            finally:
                resume.set()
            first.result(3)
        self.controller.source_for.assert_called_once()

    def test_active_receiver_keeps_session_with_suspended_browser(self):
        session, _ = self.local()
        self.controller.start(session, 0, True)
        self.devices.media.status.content_id = session.url
        self.devices.media.status.player_state = "PAUSED"
        session.touched = time.monotonic() - 301
        deadline = time.monotonic() + 4
        while session.expired() and time.monotonic() < deadline:
            time.sleep(.05)
        self.assertFalse(session.expired())

    def test_online_queue_advances_without_browser_poll(self):
        data = self.controller.prepare(OWNER, {"device": DEVICE, "title": "Fixture", "source": {"kind": "relay"}}, {})
        session = self.controller.owned(data["id"], OWNER)
        release = Mock()
        session.next_music = Mock(return_value=Source(MIME_HLS, entry="second.m3u8", release=release))
        session.queue = [("abcdefghijk", "Second")]
        self.controller.start(session, 0, True)
        original = session.url
        self.devices.media.status.content_id = original
        self.devices.media.status.player_state = "PLAYING"
        self.controller.status(session)
        self.devices.media.status.player_state = "IDLE"
        self.devices.media.status.idle_reason = "FINISHED"
        deadline = time.monotonic() + 4
        while session.queue_offset == 0 and time.monotonic() < deadline:
            time.sleep(.05)
        self.assertEqual(session.queue_offset, 1)
        self.assertNotEqual(session.url, original)
        session.next_music.assert_called_once_with("abcdefghijk")
        self.controller.release(session)
        release.assert_called_once()

    def test_large_online_queue_is_retained_before_playback(self):
        self.controller.source_for = lambda *_: Source(MIME_HLS, entry="index.m3u8", next_music=Mock())
        queue = [{"video": f"track{i:06}", "title": f"Track {i}: " + "Music " * 10} for i in range(100)]
        request = json.dumps({"profile": 1, "profileUuid": DEVICE, "device": DEVICE, "title": "Playlist", "source": {"kind": "music", "id": "fixture", "queue": queue}}).encode()
        self.assertGreater(len(request), 4096)
        status, _, body = self.request("POST", "/cast/web/prepare", request, **{"Content-Type": "application/json", "X-Nuvio-Cast-LAN": MARKER})
        self.assertEqual(status, 200)
        session = self.controller.owned(json.loads(body)["id"], OWNER)
        self.assertEqual(session.queue, [(item["video"], item["title"]) for item in queue])
        self.controller.release(session)

    def test_queue_load_failure_restores_original_grant_and_releases_new_source(self):
        data = self.controller.prepare(OWNER, {"device": DEVICE, "title": "Fixture", "source": {"kind": "relay"}}, {})
        session = self.controller.owned(data["id"], OWNER)
        release = Mock()
        session.next_music = Mock(return_value=Source(MIME_HLS, entry="next.m3u8", release=release))
        session.queue = [("abcdefghijk", "Second")]
        self.controller.start(session, 0, True)
        original = session.url
        self.devices.media.status.content_id = original
        self.devices.media.status.player_state = "IDLE"
        self.devices.media.status.idle_reason = "FINISHED"
        self.devices.media.play_media.side_effect = OSError("fixture")
        self.controller.status(session)
        deadline = time.monotonic() + 3
        while session.advancing and time.monotonic() < deadline:
            time.sleep(.05)
        self.assertEqual(session.url, original)
        self.assertEqual(session.queue_offset, 0)
        release.assert_called_once()

    def test_format_retry_only_before_confirmed_playback(self):
        data = self.controller.prepare(OWNER, {"device": DEVICE, "title": "Fixture", "source": {"kind": "relay"}}, {})
        session = self.controller.owned(data["id"], OWNER)
        session.source.fallback = lambda: Source(MIME_HLS, entry="audio.m3u8")
        self.controller.start(session, 2, True)
        original = session.url
        self.devices.receiver.status.app_id = "CC1AD845"
        self.devices.media.status.content_id = original
        self.devices.media.status.idle_reason = "ERROR"
        self.assertEqual(self.controller.status(session)["state"], "loading")
        self.assertNotEqual(session.url, original)
        self.assertEqual(self.devices.media.play_media.call_count, 2)

    def test_busy_receiver_remains_untouched(self):
        session, _ = self.local()
        self.devices.receiver.is_idle = False
        self.devices.receiver.status.app_id = "other"
        self.devices.media.status.player_state = "PLAYING"
        with self.assertRaises(ServiceError):
            self.controller.start(session, 0, True)
        self.devices.media.play_media.assert_not_called()
        self.devices.media.stop.assert_not_called()
        self.devices.receiver.socket_client.receiver_controller.send_message.assert_not_called()

    def test_takeover_stops_exact_foreign_app_then_loads(self):
        receiver = self.devices.receiver
        receiver.is_idle = False
        receiver.status.app_id = "other"
        data = self.controller.prepare(OWNER, {"device": DEVICE, "title": "Movie", "takeover": True,
            "source": {"kind": "relay"}}, {})
        session = self.controller.owned(data["id"], OWNER)
        self.controller.start(session, 12, True)
        self.assertTrue(session.started)
        self.assertFalse(session.takeover)
        self.assertFalse(self.devices.app_running)
        self.assertEqual(receiver.socket_client.receiver_controller.send_message.call_args.args[0], {"type":"STOP", "sessionId":"fixture-app"})
        self.devices.media.play_media.assert_called_once()

    def test_takeover_failure_does_not_load(self):
        receiver = self.devices.receiver
        receiver.is_idle = False
        receiver.status.app_id = "other"
        receiver.socket_client.receiver_controller.send_message.side_effect = lambda message, callback_function: callback_function(True, self.devices.receiver_status())
        data = self.controller.prepare(OWNER, {"device": DEVICE, "title": "Movie", "takeover": True,
            "source": {"kind": "relay"}}, {})
        with self.assertRaises(ServiceError) as error:
            self.controller.start(self.controller.owned(data["id"], OWNER), 0, True)
        self.assertEqual(error.exception.code, "cast_takeover_failed")
        self.devices.media.play_media.assert_not_called()

    def test_takeover_replaces_only_selected_session(self):
        old, _ = self.local()
        other_device = "00000000-0000-4000-8000-000000000002"
        self.devices.list = lambda: [{"id": device, "name": device, "kind":"cast"} for device in (DEVICE, other_device)]
        other = self.controller.prepare(OTHER, {"device": other_device, "title":"Other", "source":{"kind":"relay"}}, {})
        request = {"device":DEVICE,"title":"Movie","source":{"kind":"relay-vod"}}
        with self.assertRaises(ServiceError) as error:
            self.controller.prepare(OWNER, request, {})
        self.assertEqual(error.exception.code, "cast_receiver_busy")
        with self.assertRaises(ServiceError):
            self.controller.prepare(OWNER, {**request, "takeover":"true"}, {})
        self.assertFalse(old.closed)
        new = self.controller.prepare(OWNER, {**request,"takeover":True}, {})
        self.assertTrue(old.closed)
        self.assertNotEqual(new["id"],old.id)
        self.assertFalse(self.controller.owned(other["id"], OTHER).closed)

    def test_takeover_does_not_replace_inflight_reservation(self):
        self.controller.reservations[DEVICE] = None
        with self.assertRaises(ServiceError) as error:
            self.controller.prepare(OWNER, {"device": DEVICE, "title":"Movie", "takeover":True, "source":{"kind":"relay"}}, {})
        self.assertEqual(error.exception.code, "cast_receiver_preparing")


    def test_empty_default_receiver_accepts_relay_video(self):
        prepared = self.controller.prepare(OWNER, {"device": DEVICE, "title": "Movie",
            "source": {"kind": "relay", "id": "fixture"}}, {})
        session = self.controller.owned(prepared["id"], OWNER)
        self.devices.receiver.is_idle = False
        self.devices.receiver.status.app_id = "CC1AD845"
        self.devices.media.status.player_state = "UNKNOWN"
        self.devices.media.update_status.side_effect = lambda **kwargs: kwargs["callback_function"](
            True, {"type": "MEDIA_STATUS", "status": []})
        self.controller.start(session, 12, True)
        self.assertTrue(session.started)
        self.devices.media.play_media.assert_called_once()
        self.assertEqual(self.devices.media.play_media.call_args.args[:2], (session.url, MIME_HLS))

    def test_network_sources_allow_sixty_seconds_to_start(self):
        for kind in ("relay", "relay-vod", "onetube", "music"):
            with self.subTest(kind=kind):
                prepared = self.controller.prepare(OWNER, {"device": DEVICE, "title": "Remote media",
                    "source": {"kind": kind, "id": "fixture"}}, {})
                session = self.controller.owned(prepared["id"], OWNER)
                self.controller.start(session, 0, True)
                session.started_at = time.monotonic() - 30
                self.devices.media.status.content_id = None
                self.devices.media.status.player_state = "IDLE"
                self.assertEqual(self.controller.status(session)["state"], "loading")
                self.devices.media.status.content_id = session.url
                self.assertEqual(self.controller.status(session)["state"], "loading")
                session.started_at = time.monotonic() - 59
                self.devices.media.status.player_state = "BUFFERING"
                self.assertEqual(self.controller.status(session)["state"], "loading")
                session.started_at = time.monotonic() - 61
                self.assertEqual(self.controller.status(session)["state"], "disconnected")
                self.devices.media.status.player_state = "IDLE"
                self.assertEqual(self.controller.status(session)["state"], "disconnected")
                self.devices.media.status.content_id = None
                self.assertEqual(self.controller.status(session)["state"], "disconnected")
                self.controller.release(session)

    def test_onetube_load_uses_verified_segment_formats(self):
        sid="1"*32
        grant=f"/onetube/web/media/receiver/{sid}/{'2'*64}/master.m3u8"
        with patch("cast_sources.owner_call",return_value={"url":grant,"audioFormat":"aac","videoFormat":"mpeg2_ts","live":True}):
            source=factory(None,None)(OWNER,{"kind":"onetube","id":sid,"video":"aqz-KE-bpKQ","profile":1},{})
        self.assertEqual(source.external,grant)
        self.assertEqual(source.info,{"hlsSegmentFormat":"aac","hlsVideoSegmentFormat":"mpeg2_ts"})
        self.controller.source_for=lambda *_:source
        prepared=self.controller.prepare(OWNER,{"device":DEVICE,"title":"Fixture video","source":{"kind":"onetube","id":sid}}, {})
        session=self.controller.owned(prepared["id"],OWNER)
        self.controller.start(session,0,True)
        self.assertEqual(self.devices.media.play_media.call_args.kwargs["media_info"],source.info)

    def test_onetube_vod_uses_independent_relay_grant(self):
        sid="1"*32
        grant="/iptv/cast/access/r2-11111111-1111-1111-1111-111111111111/22222222-2222-2222-2222-222222222222/a0.m3u8"
        with patch("cast_sources.owner_call",return_value={"url":grant}) as call:
            source=factory(None,None)(OWNER,{"kind":"onetube","id":sid,"video":"aqz-KE-bpKQ","profile":1},{})
            self.assertEqual(call.call_args.args[0],"/iptv/cast/receiver")
            self.assertEqual(call.call_args.args[2]["sourceKind"],"onetube")
            self.assertEqual(call.call_args.args[2]["sessionId"],sid)
            self.assertEqual(source.external,grant)
            source.renew();source.release()
            self.assertEqual(call.call_args.args[2],{"action":"release","grant":grant})
            self.assertEqual(call.call_args.args[3],"r2")

    def test_network_startup_does_not_delay_confirmed_playback_or_explicit_error(self):
        prepared = self.controller.prepare(OWNER, {"device": DEVICE, "title": "Movie",
            "source": {"kind": "relay", "id": "fixture"}}, {})
        session = self.controller.owned(prepared["id"], OWNER)
        self.controller.start(session, 0, True)
        self.devices.media.status.content_id = session.url
        self.devices.media.status.player_state = "IDLE"
        self.devices.media.status.idle_reason = "ERROR"
        self.assertEqual(self.controller.status(session)["state"], "disconnected")
        self.devices.media.status.player_state = "PLAYING"
        self.devices.media.status.idle_reason = None
        self.assertEqual(self.controller.status(session)["state"], "playing")
        self.devices.media.status.player_state = "IDLE"
        self.assertEqual(self.controller.status(session)["state"], "disconnected")

    def test_device_file_keeps_existing_startup_window(self):
        session, _ = self.local()
        self.controller.start(session, 0, True)
        self.devices.media.status.content_id = None
        session.started_at = time.monotonic() - 26
        self.assertEqual(self.controller.status(session)["state"], "disconnected")

    def test_independent_relay_source_is_opened_and_released_with_its_own_grant(self):
        grant="/iptv/cast/access/r2-11111111-1111-1111-1111-111111111111/22222222-2222-2222-2222-222222222222/a1.m3u8"
        headers={"Authorization":"fixture","apikey":"fixture"}
        with patch("cast_sources.owner_call",return_value={"url":grant}) as call:
            source=factory(Mock(),Mock())(OWNER,{"kind":"relay-vod","url":"https://example.org/movie.mp4","profile":1,"track":1,"slot":"r2"},headers)
            self.assertEqual(source.external,grant)
            self.assertEqual(call.call_args.args[2]["action"],"open")
            self.assertEqual(call.call_args.kwargs["timeout"],45)
            source.renew()
            call.assert_called_with("/iptv/cast/receiver",{}, {"action":"renew","grant":grant},"r2")
            source.release()
            call.assert_called_with("/iptv/cast/receiver",{}, {"action":"release","grant":grant},"r2")

    def test_selected_cast_subtitle_is_validated_and_forwarded_to_the_owned_relay(self):
        grant="/iptv/cast/access/r2-11111111-1111-1111-1111-111111111111/22222222-2222-2222-2222-222222222222/a1.m3u8"
        subtitle={"kind":"text","cues":[{"startMs":1000,"endMs":3000,"text":"Example subtitle"}]}
        with patch("cast_sources.owner_call",return_value={"url":grant}) as call:
            factory(Mock(),Mock())(OWNER,{"kind":"relay-vod","url":"https://example.org/movie.mp4","profile":1,"subtitle":subtitle},{})
            self.assertEqual(call.call_args.args[2]["subtitle"],subtitle)
        self.assertEqual(cast_subtitle({"kind":"embedded","index":2}),{"kind":"embedded","index":2})
        for invalid in ({"kind":"embedded","index":2,"ordinal":0},{"kind":"text","cues":[{"startMs":3000,"endMs":1000,"text":"bad"}]},{"kind":"text","cues":[{"startMs":0,"endMs":1000,"text":"\x00"}]}):
            with self.assertRaises(ServiceError):cast_subtitle(invalid)

    def test_music_cast_detects_packed_aac_and_corrects_segment_mime(self):
        from media_service import PREFIX
        sid="a"*32
        entry="b"*32+".m3u8"
        child="c"*32+".ts"
        prefix=f"{PREFIX}/session/{sid}/"
        manifest=f"#EXTM3U\n#EXTINF:5,\n{prefix}{child}\n".encode()
        packed=b"ID3\x03\x00\x00\x00\x00\x00\x00\xff\xf1"+b"fixture"
        session=SimpleNamespace(key=sid,owner=OWNER,cookie="cookie",get_master=lambda:b"master")
        playback=SimpleNamespace(lock=threading.RLock(),prune=Mock(),clock=lambda:0,sessions={sid:session},media=Mock())
        def read(_sid,name,_cookie,range_header):
            if name==entry:
                return Upstream(200,MIME_HLS,manifest)
            assert name==child
            if range_header:
                return Upstream(206,"video/mp2t",packed[1:4],"bytes 1-3/19")
            return Upstream(200,"video/mp2t",packed)
        playback.media.side_effect=read
        source_for=factory(SimpleNamespace(playback=playback,download=SimpleNamespace(ffmpeg="ffmpeg")),lambda *_:(480,"variant",prefix+entry))
        source=source_for(OWNER,{"kind":"music","id":sid},{})
        self.assertEqual(source.info,{"hlsSegmentFormat":"aac"})
        receiver_prefix="/cast/media/fixture/"
        self.assertIn((receiver_prefix+child).encode(),source.read(entry,None,receiver_prefix).body)
        segment=source.read(child,None,receiver_prefix)
        self.assertEqual((segment.content_type,segment.body),("audio/aac",packed))
        partial=source.read(child,"bytes=1-3",receiver_prefix)
        self.assertEqual((partial.status,partial.content_type,partial.body),(206,"audio/aac",packed[1:4]))
        manifest+=b"#EXT-X-ENDLIST\n"
        session.duration_ms=5000
        finite=source_for(OWNER,{"kind":"music","id":sid},{})
        self.assertEqual(finite.info,{"hlsSegmentFormat":"ts","duration":5})
        self.assertEqual(finite.entry,"audio.m3u8")
        self.assertIn(b"audio-0.ts",finite.read(finite.entry,None,receiver_prefix).body)

    def test_radio_initial_source_survives_browser_release(self):
        from media_service import PREFIX
        browser_id,relay_id="a"*32,"b"*32
        video="abcdefghijk"
        entry="c"*32+".m3u8"
        child="d"*32+".ts"
        browser=SimpleNamespace(key=browser_id,owner=OWNER,video_id=video,profile=1)
        relay=SimpleNamespace(key=relay_id,owner=OWNER,video_id=video,profile=1,cookie="relay-cookie",get_master=lambda:b"master",duration_ms=5000)
        prefix=f"{PREFIX}/session/{relay_id}/"
        packed=b"ID3\x03\x00\x00\x00\x00\x00\x00\xff\xf1"+b"fixture"
        manifest=f"#EXTM3U\n#EXTINF:5,\n{prefix}{child}\n#EXT-X-ENDLIST\n".encode()
        playback=SimpleNamespace(lock=threading.RLock(),prune=Mock(),clock=lambda:0,sessions={browser_id:browser,relay_id:relay},
                                 open=Mock(return_value=({},relay)),close=Mock(),media=Mock())
        def read(sid,name,cookie,range_header):
            self.assertEqual((sid,cookie),(relay_id,"relay-cookie"))
            return Upstream(200,MIME_HLS,manifest) if name==entry else Upstream(200,"video/mp2t",packed)
        playback.media.side_effect=read
        source_for=factory(SimpleNamespace(playback=playback,download=SimpleNamespace(ffmpeg="ffmpeg")),lambda *_:(480,"variant",prefix+entry))
        descriptor={"kind":"music","id":browser_id,"queue":[],"title":"Radio","radio":{"current":{"video":video,"title":"First"}}}
        source=source_for(OWNER,descriptor,{})
        playback.open.assert_called_once_with(video,OWNER,profile=1)
        del playback.sessions[browser_id]
        self.assertIn(b"audio-0.ts",source.read("track0000/index.m3u8",None,"/fixture/").body)
        source.release()
        playback.close.assert_called_once_with(relay_id,video,OWNER)

    def test_voice_radio_owned_queue_and_sequential_fallback_release_grant(self):
        from media_service import PREFIX
        relay_id,video="b"*32,"abcdefghijk"
        entry,child="c"*32+".m3u8","d"*32+".ts"
        relay=SimpleNamespace(key=relay_id,owner=OWNER,video_id=video,profile=1,cookie="relay-cookie",get_master=lambda:b"master",duration_ms=5000)
        prefix=f"{PREFIX}/session/{relay_id}/"
        packed=b"ID3\x03\x00\x00\x00\x00\x00\x00\xff\xf1"+b"fixture"
        for finite in (True,False):
            with self.subTest(finite=finite):
                manifest=f"#EXTM3U\n#EXTINF:5,\n{prefix}{child}\n".encode()
                if finite:manifest+=b"#EXT-X-ENDLIST\n"
                playback=SimpleNamespace(lock=threading.RLock(),prune=Mock(),clock=lambda:0,sessions={relay_id:relay},
                                         open=Mock(return_value=({},relay)),close=Mock(),media=Mock())
                playback.media.side_effect=lambda sid,name,cookie,range_header: Upstream(200,MIME_HLS,manifest) if name==entry else Upstream(200,"video/mp2t",packed)
                source_for=factory(SimpleNamespace(playback=playback,download=SimpleNamespace(ffmpeg="ffmpeg")),lambda *_:(480,"variant",prefix+entry))
                descriptor={"kind":"music","id":"a"*32,"profile":1,"video":video,"queue":[],"radio":{"current":{"video":video,"title":"First"}}}
                source=source_for(OWNER,descriptor,{},voice=True,deadline=123.0)
                playback.open.assert_called_once_with(video,OWNER,profile=1,deadline=123.0)
                self.assertEqual(bool(source.online_queue),finite)
                self.assertIsNotNone(source.next_music)
                if finite:
                    with patch("cast_audio.AudioTransport.segment") as segment:
                        source.warm()
                        segment.assert_called_once_with(0)
                source.release()
                playback.close.assert_called_once_with(relay_id,video,OWNER)

    def test_direct_online_music_gets_independent_owner_scoped_grant(self):
        from media_service import PREFIX
        relay_id, video = "b"*32, "abcdefghijk"
        entry, child = "c"*32+".m3u8", "d"*32+".ts"
        relay = SimpleNamespace(key=relay_id, owner=OWNER, video_id=video, profile=2, cookie="fixture-cookie", get_master=lambda:b"master", duration_ms=5000)
        prefix = f"{PREFIX}/session/{relay_id}/"
        manifest = f"#EXTM3U\n#EXTINF:5,\n{prefix}{child}\n#EXT-X-ENDLIST\n".encode()
        packed = b"ID3\x03\x00\x00\x00\x00\x00\x00\xff\xf1"+b"fixture"
        playback = SimpleNamespace(lock=threading.RLock(), prune=Mock(), clock=lambda:0, sessions={relay_id:relay},
                                   open=Mock(return_value=({},relay)), close=Mock(), media=Mock())
        playback.media.side_effect = lambda sid,name,cookie,range_header: Upstream(200,MIME_HLS,manifest) if name==entry else Upstream(200,"video/mp2t",packed)
        self.controller.source_for = factory(SimpleNamespace(playback=playback,download=SimpleNamespace(ffmpeg="ffmpeg")),lambda *_:(480,"variant",prefix+entry))
        request = {"profile":2,"device":DEVICE,"title":"Song","source":{"kind":"music","video":video,"profile":5,
                    "queue":[{"video":"mnopqrstuvw","title":"Next"}]}}
        result = self.controller.prepare(OWNER, request, {})
        session = self.controller.owned(result["id"], OWNER)
        playback.open.assert_called_once_with(video, OWNER, profile=2, deadline=None)
        self.assertEqual(len(session.source.native_items), 2)
        self.controller.release(session)
        playback.close.assert_called_once_with(relay_id, video, OWNER)

    def test_independent_relay_retries_preserve_requested_position_and_are_bounded(self):
        prepared=self.controller.prepare(OWNER,{"device":DEVICE,"title":"Movie","source":{"kind":"relay-vod"}}, {})
        session=self.controller.owned(prepared["id"],OWNER)
        self.controller.start(session,94.2,True)
        self.devices.receiver.status.app_id="CC1AD845"
        self.devices.media.status.content_id=session.url
        self.devices.media.status.player_state="IDLE"
        self.devices.media.status.idle_reason="ERROR"
        for attempt in range(1,4):
            session.relay_retry_grace=0
            status=self.controller.status(session)
            self.assertEqual((status["state"],status["position"]),("loading",94.2))
            self.assertEqual(session.relay_retries,attempt)
            session.relay_retry_at=time.monotonic()-1
            self.assertEqual(self.controller.status(session)["state"],"loading")
            self.assertEqual(self.devices.media.play_media.call_args.kwargs["current_time"],94.2)
        session.relay_retry_grace=0
        self.assertEqual(self.controller.status(session)["state"],"disconnected")
        self.assertEqual(self.devices.media.play_media.call_count,4)
        self.devices.media.status.content_id="foreign media"
        self.devices.media.status.player_state="PLAYING"
        session.started_at-=3
        self.assertEqual(self.controller.status(session)["state"],"disconnected")

    def test_fresh_default_receiver_status_protects_active_playback(self):
        self.devices.receiver.is_idle = False
        self.devices.receiver.status.app_id = "CC1AD845"
        self.devices.media.status.player_state = "IDLE"
        for row in ({"playerState": "PLAYING"}, {"playerState": "PAUSED"},
                    {"playerState": "BUFFERING"},
                    {"playerState": "IDLE", "extendedStatus": {"playerState": "LOADING"}}):
            with self.subTest(row=row):
                session, _ = self.local()
                self.devices.media.update_status.side_effect = lambda **kwargs: kwargs["callback_function"](
                    True, {"type": "MEDIA_STATUS", "status": [row]})
                with self.assertRaises(ServiceError) as error:
                    self.controller.start(session, 0, True)
                self.assertEqual(error.exception.code, "cast_receiver_busy")
                self.assertTrue(session.closed)
        self.devices.media.play_media.assert_not_called()
        self.devices.media.stop.assert_not_called()

    def test_unacknowledged_default_receiver_status_is_unavailable(self):
        session, _ = self.local()
        self.devices.receiver.is_idle = False
        self.devices.receiver.status.app_id = "CC1AD845"
        self.devices.media.update_status.side_effect = lambda **kwargs: kwargs["callback_function"](False, None)
        with self.assertRaises(ServiceError) as error:
            self.controller.start(session, 0, True)
        self.assertEqual(error.exception.code, "cast_receiver_unavailable")
        self.assertTrue(session.closed)
        self.devices.media.play_media.assert_not_called()
        self.devices.media.stop.assert_not_called()


class RangeTests(unittest.TestCase):
    def test_ranges(self):
        self.assertEqual(byte_range(None, 100), (0, 99, False))
        self.assertEqual(byte_range("bytes=-25", 100), (75, 99, True))
        self.assertEqual(byte_range("bytes=50-150", 100), (50, 99, True))
        self.assertEqual(byte_range("bytes=50-", 100), (50, 99, True))
        for header in ("bytes=100-", "bytes=40-30", "bytes=-0", "bytes=0-1,4-5"):
            with self.assertRaises(ServiceError):
                byte_range(header, 100)

    def test_cache_is_bounded_and_same_chunk_is_shared(self):
        source = RangeSource(20 * CHUNK)
        self.addCleanup(source.close)
        with concurrent.futures.ThreadPoolExecutor() as pool:
            for i in range(20):
                first = pool.submit(source.read, i * CHUNK, 20)
                second = pool.submit(source.read, i * CHUNK + 1, 20)
                chunk = source.next()
                self.assertEqual(chunk["offset"], i * CHUNK)
                source.submit(chunk["id"], bytes([i]) * CHUNK)
                self.assertEqual(first.result(3), bytes([i]) * 20)
                self.assertEqual(second.result(3), bytes([i]) * 20)
                self.assertLessEqual(source.cached_bytes, CACHE_BYTES)

    def test_close_wakes_readers(self):
        source = RangeSource(CHUNK)
        with concurrent.futures.ThreadPoolExecutor() as pool:
            pending = pool.submit(source.read, 0, 1)
            self.assertIsNotNone(source.next())
            source.close()
            with self.assertRaises(ServiceError):
                pending.result(1)


class AudioTests(unittest.TestCase):
    @unittest.skipUnless(os.getenv("MUSIC_TEST_FFMPEG") and os.getenv("MUSIC_TEST_FFPROBE"), "FFmpeg fixture")
    def test_real_packed_aac_fallback_preserves_segment_timeline(self):
        ffmpeg=os.environ["MUSIC_TEST_FFMPEG"];ffprobe=os.environ["MUSIC_TEST_FFPROBE"]
        with tempfile.TemporaryDirectory() as work:
            root=Path(work)
            sample=subprocess.check_output([ffmpeg,"-v","error","-f","lavfi","-i","anullsrc=r=48000:cl=stereo",
                                            "-t","2","-c:a","aac","-f","adts","pipe:1"],timeout=20)
            sample=b"ID3\x03\x00\x00\x00\x00\x00\x00"+sample
            manifest=b"#EXTM3U\n#EXTINF:2,\n/fixture/a.ts\n#EXTINF:2,\n/fixture/b.ts\n#EXT-X-ENDLIST\n"
            transport=AudioTransport(manifest,lambda *_: Upstream(200,"audio/aac",sample),"/fixture/",ffmpeg,packed=True)
            for index in (1,0):
                data=transport.response(f"audio-{index}.ts",None,"/cast/").body
                self.assertEqual(data[0],0x47)
                target=root/f"packed-{index}.ts";target.write_bytes(data)
                result=json.loads(subprocess.check_output([ffprobe,"-v","error","-show_streams","-of","json",str(target)],timeout=10))
                stream=result["streams"][0]
                self.assertEqual(stream["codec_name"],"aac")
                self.assertAlmostEqual(float(stream["start_time"]),index*2,delta=.15)

    @unittest.skipUnless(os.getenv("MUSIC_TEST_FFMPEG") and os.getenv("MUSIC_TEST_FFPROBE"), "FFmpeg fixture")
    def test_real_fmp4_aac_to_ts_and_seek(self):
        ffmpeg = os.environ["MUSIC_TEST_FFMPEG"]
        ffprobe = os.environ["MUSIC_TEST_FFPROBE"]
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            subprocess.run([ffmpeg, "-v", "error", "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
                            "-t", "6", "-c:a", "aac", "-hls_time", "2", "-hls_segment_type", "fmp4",
                            "-hls_playlist_type", "vod", "source.m3u8"], cwd=root, check=True, timeout=20)
            manifest = (root / "source.m3u8").read_text()
            prefix = "/fixture/"
            manifest = manifest.replace('URI="', 'URI="' + prefix)
            manifest = "\n".join(line if line.startswith("#") or not line else prefix + line
                                 for line in manifest.splitlines())
            def read(child, byte_range):
                return Upstream(200, "audio/mp4", (root / child).read_bytes())
            transport = AudioTransport(manifest.encode(), read, prefix, ffmpeg)
            self.assertNotIn(b"EXT-X-MAP", transport.manifest)
            self.assertIn(b"audio-2.ts", transport.manifest)
            for index in (2, 0, 1):
                body = transport.response(f"audio-{index}.ts", None, "/cast/").body
                self.assertEqual(body[0], 0x47)
                target = root / f"test-{index}.ts"
                target.write_bytes(body)
                value = subprocess.check_output([ffprobe, "-v", "error", "-show_streams", "-of", "json", str(target)], timeout=10)
                stream = json.loads(value)["streams"][0]
                self.assertEqual(stream["codec_name"], "aac")
                self.assertGreaterEqual(float(stream["start_time"]), max(0, index * 2 - .2))
                partial = transport.response(f"audio-{index}.ts", "bytes=0-187", "/cast/")
                self.assertEqual(partial.status, 206)
                self.assertEqual(partial.body, body[:188])


class HaDlnaTests(unittest.TestCase):
    def setUp(self):
        playlist = patch("cast_service.movie_playlist", side_effect=lambda url: url)
        self.playlist = playlist.start()
        self.addCleanup(playlist.stop)
        self.renderer = Renderer("00000000-0000-4000-8000-000000000010", "media_player.test_dlna",
                                 "Fixture DLNA", DEVICE, "media_player.test_cast")
        self.url = ""
        self.state = "idle"
        self.position = 0
        self.duration = 0
        self.features = 1|2|4|8|4096|16384
        self.actions = []
        self.peer_state = "off"
        self.ha = Mock()
        self.ha.renderers = {self.renderer.id:self.renderer}
        self.ha.physical_id.side_effect = lambda device: DEVICE if device == self.renderer.id else device
        self.ha.list.return_value = [{"id":self.renderer.id,"name":self.renderer.name,"kind":"dlna","castId":DEVICE}]
        self.ha.state.side_effect = self.read_state
        self.ha.service.side_effect = self.service
        self.ha.stop_peer.side_effect = self.stop_peer
        self.ha.connect.side_effect = self.connect
        self.source = Source(MIME_HLS, external="/iptv/cast/access/example/master.m3u8", release=Mock())
        self.controller = Controller("http://10.54.8.15:58103", FakeDevices(), lambda *_: OWNER,
                                     lambda *_: self.source, dlna=self.ha)
        self.addCleanup(self.controller.close)

    def read_state(self, entity):
        peer = entity == self.renderer.peer
        return State.read({"state":self.peer_state if peer else self.state,"attributes":{
            "media_content_id":"" if peer else self.url,"media_duration":self.duration,
            "media_position":self.position,"media_position_updated_at":datetime.now(timezone.utc).isoformat(),
            "supported_features":self.features,"volume_level":.25,"is_volume_muted":False}})

    def service(self, renderer, action, **data):
        self.assertEqual(renderer, self.renderer)
        self.actions.append(action)
        if action == "play_media":
            self.url=data["media_content_id"]
            self.state="playing"
            offset=int(self.url.rsplit("-start",1)[-1].split(".")[0]) if "-start" in self.url else 0
            self.duration=60-offset
            self.position=1
        elif action == "media_stop":
            self.state="idle"
        elif action == "media_pause":
            self.state="paused"
        elif action == "media_seek":
            self.position=data["seek_position"]

    def stop_peer(self, renderer):
        self.assertEqual(renderer, self.renderer)
        self.actions.append("stop_peer")
        self.peer_state = "idle"

    def connect(self, device, takeover=False):
        self.assertEqual(device,self.renderer.id)
        receiver=DlnaReceiver(self.ha,self.renderer)
        if takeover:
            receiver.take_over()
        receiver.check_available()
        return receiver

    def prepare(self, kind="relay-vod"):
        result=self.controller.prepare(OWNER,{"device":self.renderer.id,"title":"Test","source":{"kind":kind}}, {})
        return self.controller.owned(result["id"],OWNER)

    def persistent_video(self, name, previous=None):
        source = Source(MIME_HLS, external=f"/iptv/cast/access/{name}/secret/a0.m3u8", release=Mock())
        self.controller.source_for = lambda *_: source
        data = {"device":self.renderer.id, "title":name, "source":{"kind":"relay-vod"}, "persistentVideo":True}
        if previous:
            data["replaceId"] = previous.id
        result = self.controller.prepare(OWNER, data, {})
        return self.controller.owned(result["id"], OWNER)

    def test_dlna_replaces_exact_owned_renderer_without_stop(self):
        old = self.persistent_video("first")
        self.controller.start(old, 0, True)
        self.assertEqual(self.controller.status(old)["state"], "playing")
        new = self.persistent_video("second", old)
        self.controller.start(new, 12, True)
        self.assertEqual(self.controller.status(new)["state"], "playing")
        self.assertEqual(self.actions, ["play_media", "play_media", "media_seek"])
        self.assertEqual(self.url, new.url)
        self.assertEqual(self.position, 12)
        self.assertEqual(self.ha.connect.call_count, 1)
        old.source.release.assert_called_once()
        self.controller.stop(new)
        self.assertEqual(self.actions[-1], "media_stop")
        new.source.release.assert_called_once()

    def test_dlna_does_not_replace_foreign_peer_or_receiver_media(self):
        old = self.persistent_video("first")
        self.controller.start(old, 0, True)
        self.controller.status(old)
        for peer, url in (("playing", old.url), ("off", "http://foreign/media.mp4")):
            with self.subTest(peer=peer,url=url):
                self.peer_state, self.url = peer, url
                new = self.persistent_video("second", old)
                with self.assertRaises(ServiceError):
                    self.controller.start(new, 0, True)
                self.assertEqual(self.actions, ["play_media"])
                old.source.release.assert_not_called()
                new.source.release.assert_called_once()

    def test_dlna_uncertain_replacement_preserves_prior_grant_until_disconnect(self):
        old = self.persistent_video("first")
        self.controller.start(old, 0, True)
        self.controller.status(old)
        new = self.persistent_video("second", old)
        self.ha.service.side_effect = OSError("uncertain playback response")
        self.controller.start(new, 0, True)
        self.assertEqual(self.controller.status(new)["state"], "loading")
        old.source.release.assert_not_called()
        self.ha.service.side_effect = self.service
        self.controller.stop(new)
        self.assertEqual(self.actions, ["play_media", "media_stop"])
        self.assertTrue(old.closed and new.closed)
        old.source.release.assert_called_once()
        new.source.release.assert_called_once()

    def test_dedicated_dlna_video_uses_same_source_lifecycle_and_disconnect(self):
        session=self.prepare()
        self.controller.start(session,0,True)
        status=self.controller.status(session)
        self.assertEqual(status["state"],"playing")
        self.assertTrue(status["seekable"])
        self.controller.command(session,"seek",20)
        self.assertEqual(self.position,20)
        self.controller.stop(session)
        self.assertEqual(self.state,"idle")
        self.source.release.assert_called_once()

    def stub_shifted_movie(self):
        self.playlist.side_effect=lambda url: url.rsplit("/",1)[0]+"/a0-v720.m3u8"
        def shift(url, position):
            offset=int(position//2)*2
            return url.removesuffix(".m3u8")+f"-start{offset}.m3u8",offset
        shifted=patch("cast_service.shifted_movie_playlist", side_effect=shift)
        shifted.start()
        self.addCleanup(shifted.stop)

    def test_nonseekable_movie_and_onetube_resume_and_stop_on_original_timeline(self):
        self.features &= ~2
        self.stub_shifted_movie()
        for kind in ("relay-vod", "onetube"):
            with self.subTest(kind=kind):
                session=self.prepare(kind)
                self.controller.start(session,12.9,True)
                session.cast.started_at-=9
                self.assertEqual(self.controller.status(session)["state"],"loading")
                status=self.controller.status(session)
                self.assertEqual(status["state"],"playing")
                self.assertEqual(status["position"],13)
                self.assertEqual(status["duration"],60)
                self.assertFalse(status["seekable"])
                self.assertTrue(self.url.endswith("a0-v720-start12.m3u8"))
                self.controller.authorize_external(self.url.removeprefix(self.controller.base))
                with self.assertRaises(ServiceError): self.controller.command(session,"seek",40)
                self.assertNotIn("media_seek",self.actions)
                self.controller.stop(session)
                self.assertEqual(self.actions[-1],"media_stop")
        self.assertEqual(self.actions,["play_media","play_media","media_stop","play_media","play_media","media_stop"])

    def test_dlna_idle_capability_mask_does_not_override_native_seek_after_load(self):
        self.features &= ~2
        self.stub_shifted_movie()
        def discover_seek(renderer,action,**data):
            self.service(renderer,action,**data)
            if action=="play_media": self.features |= 2
        self.ha.service.side_effect=discover_seek
        session=self.prepare()
        self.controller.start(session,24,True)
        self.assertEqual(self.controller.status(session)["state"],"playing")
        self.assertTrue(self.controller.status(session)["seekable"])
        self.assertTrue(self.url.endswith("a0-v720.m3u8"))
        self.assertEqual(self.actions,["play_media","media_seek"])
        self.assertEqual(self.position,24)
        self.controller.stop(session)

    def test_failed_initial_native_seek_falls_back_to_relay_resume(self):
        self.stub_shifted_movie()
        def fail_seek(renderer,action,**data):
            if action=="media_seek":
                self.actions.append(action)
                raise ServiceError(409,"cast_action_unsupported")
            self.service(renderer,action,**data)
        self.ha.service.side_effect=fail_seek
        session=self.prepare("onetube")
        self.controller.start(session,24,True)
        self.assertEqual(self.controller.status(session)["state"],"loading")
        status=self.controller.status(session)
        self.assertEqual(status["state"],"playing")
        self.assertEqual(status["position"],25)
        self.assertEqual(status["duration"],60)
        self.assertFalse(status["seekable"])
        self.assertEqual(self.actions,["play_media","media_seek","play_media"])
        self.controller.stop(session)
        self.assertEqual(self.actions[-1],"media_stop")

    def test_shifted_resume_waits_for_new_exact_url_while_old_url_is_playing(self):
        self.stub_shifted_movie()
        def delay_shift(renderer,action,**data):
            if action=="media_seek":
                raise ServiceError(409,"cast_action_unsupported")
            if action=="play_media" and "-start" in data["media_content_id"]:
                return
            self.service(renderer,action,**data)
        self.ha.service.side_effect=delay_shift
        session=self.prepare("onetube")
        self.controller.start(session,24,True)
        self.assertEqual(self.controller.status(session)["state"],"loading")
        session.started_at-=3
        self.assertNotEqual(self.url,session.url)
        self.assertEqual(self.state,"playing")
        self.assertEqual(self.controller.status(session)["state"],"loading")
        self.assertFalse(session.loaded)
        self.service(self.renderer,"play_media",media_content_id=session.url)
        session.cast.cached_at=0
        self.assertEqual(self.controller.status(session)["state"],"playing")
        self.assertEqual(self.controller.status(session)["position"],25)
        self.ha.service.side_effect=self.service
        self.controller.stop(session)
        self.assertEqual(self.actions[-1],"media_stop")

    def test_disconnect_confirms_either_exact_shifted_url_during_uncertain_reload(self):
        self.features &= ~2
        self.stub_shifted_movie()
        session=self.prepare()
        self.controller.start(session,12,True)
        session.cast.started_at-=9
        self.assertEqual(self.controller.status(session)["state"],"loading")
        old_url=session.url
        self.assertEqual(self.controller.status(session)["position"],13)
        # Successful recovery resumes from the latest absolute position.
        self.controller.load(session,26,True)
        self.assertNotEqual(session.url,old_url)
        self.assertEqual(self.controller.status(session)["position"],27)
        self.assertEqual(self.controller.status(session)["duration"],60)
        still_playing=session.url
        self.ha.service.side_effect=OSError("uncertain playback response")
        with self.assertRaises(OSError): self.controller.load(session,32,True)
        self.assertEqual(self.url,still_playing)
        self.assertNotEqual(session.url,self.url)
        self.ha.service.side_effect=self.service
        self.controller.disconnect_device(OWNER,self.renderer.id)
        self.assertEqual(self.state,"idle")
        self.assertEqual(self.actions,["play_media","play_media","play_media","media_stop"])
        self.source.release.assert_called_once()

    def test_shifted_playlist_is_same_grant_with_validation(self):
        base="http://10.54.8.15:58103/iptv/cast/access/session/secret/a0-v720.m3u8"
        with patch("ha_dlna.requests.Session") as mock:
            response=mock.return_value.__enter__.return_value.get.return_value.__enter__.return_value
            response.status_code=200
            response.raw.read.return_value=b"#EXTM3U\n#EXTINF:2.0,\na0-v720-296.ts\n"
            url,offset=shifted_movie_playlist(base,296.5)
            self.assertEqual(offset,296)
            self.assertEqual(url,base.removesuffix(".m3u8")+"-start296.m3u8")
            response.raw.read.return_value=b"#EXTM3U\n#EXTINF:2.0,\na0-v720-0.ts\n"
            with self.assertRaises(ServiceError): shifted_movie_playlist(base,296.5)
        with self.assertRaises(ServiceError): shifted_movie_playlist(base.replace("/cast/access/","/access/"),296)

    def test_foreign_media_is_never_stopped(self):
        session=self.prepare()
        self.controller.start(session,0,True)
        self.url="http://foreign/media.mp4"
        self.controller.stop(session)
        self.assertNotIn("media_stop",self.actions)

    def test_physical_cast_alias_and_unsupported_music_are_rejected(self):
        self.prepare()
        with self.assertRaises(ServiceError) as error:
            self.controller.prepare(OWNER,{"device":DEVICE,"title":"Other","source":{"kind":"relay-vod"}},{})
        self.assertEqual(error.exception.code,"cast_receiver_busy")
        with self.assertRaises(ServiceError) as error:
            self.prepare("music")
        self.assertEqual(error.exception.code,"cast_dlna_video_only")

    def test_peer_already_playing_is_protected(self):
        self.peer_state="playing"
        session=self.prepare()
        with self.assertRaises(ServiceError) as error:
            self.controller.start(session,0,True)
        self.assertEqual(error.exception.code,"cast_receiver_busy")
        self.assertFalse(self.actions)

    def test_dlna_takeover_stops_current_media_and_peer(self):
        self.peer_state="playing"
        self.state="paused"
        self.url="http://foreign/media.mp4"
        result=self.controller.prepare(OWNER,{"device":self.renderer.id,"title":"Test","takeover":True,"source":{"kind":"relay-vod"}}, {})
        session=self.controller.owned(result["id"],OWNER)
        self.controller.start(session,0,True)
        self.assertEqual(self.actions,["stop_peer","media_stop","play_media"])
        self.assertEqual(self.url,session.url)

    def test_dlna_uses_single_media_variant_in_same_relay_grant(self):
        base = "http://10.54.8.15:58103/iptv/cast/access/session/secret/a0.m3u8"
        manifest = "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1000000\na0-v720.m3u8\n"
        self.assertEqual(select_movie_playlist(base,manifest),base.rsplit('/',1)[0]+"/a0-v720.m3u8")
        with self.assertRaises(ServiceError):
            select_movie_playlist(base,manifest.replace("a0-v720.m3u8","https://foreign/a0-v720.m3u8"))


class AirPlayTests(unittest.TestCase):
    def setUp(self):
        self.api = Mock()
        self.renderer = Renderer("00000000-0000-4000-8000-000000000011", "media_player.airplay", "Fixture AirPlay", DEVICE,
                                 "media_player.dlna", "airplay", "10.54.8.14", "media_player.google_cast")
        self.info = {}
        self.load_started = threading.Event()
        self.release_load = threading.Event()
        self.api.state.return_value = State.read({"state":"idle", "attributes":{}})
        self.api.airplay_request.side_effect = self.request
        self.api.airplay_load.side_effect = self.load
        self.api.service.side_effect = self.service
        self.receiver = AirPlayReceiver(self.api, self.renderer)
        self.addCleanup(self.release_load.set)

    def request(self, renderer, action="info", value=None):
        self.assertEqual(renderer, self.renderer)
        if action == "info":
            return dict(self.info)
        if action == "rate":
            self.info["rate"] = value
        if action == "seek":
            self.info["position"] = value

    def load(self, renderer, url, title):
        self.info.update(uuid="fixture-owned-session", duration=60, readyToPlay=True, position=0, rate=1,
                         seekableTimeRanges=[{"start":0,"duration":60}])
        self.load_started.set()
        self.release_load.wait(10)

    def service(self, renderer, action, **kwargs):
        self.assertEqual(renderer, self.renderer)
        self.assertEqual(action, "media_stop")
        self.info.clear()
        self.release_load.set()

    def begin(self, position=0):
        self.receiver.media_controller.play_media("http://relay/cast/fixture", MIME_HLS, title="Fixture", current_time=position,
                                                  autoplay=True, stream_type="BUFFERED", media_info={})
        self.assertTrue(self.load_started.wait(2))

    def test_airplay_status_commands_and_confirmed_stop_use_playback_uuid(self):
        self.begin()
        self.receiver.cached_at = 0
        status = self.receiver.media_controller.status
        self.assertEqual(status.content_id, "http://relay/cast/fixture")
        self.assertEqual(status.player_state, "PLAYING")
        self.assertTrue(self.receiver.can_seek)
        self.receiver.media_controller.pause()
        self.assertEqual(self.receiver.media_controller.status.player_state, "PAUSED")
        self.receiver.media_controller.seek(12)
        self.receiver.media_controller.play()
        self.assertEqual(self.receiver.media_controller.status.adjusted_current_time, 12)
        self.receiver.stop_owned("http://relay/cast/fixture")
        self.assertTrue(self.receiver.finished.is_set())
        self.assertTrue(self.receiver.is_idle)

    def test_airplay_does_not_stop_or_command_foreign_uuid(self):
        self.begin()
        self.receiver.cached_at = 0
        self.receiver.media_controller.status
        self.info["uuid"] = "foreign-session"
        with self.assertRaises(ServiceError):
            self.receiver.media_controller.pause()
        self.receiver.stop_owned("http://relay/cast/fixture")
        self.api.service.assert_not_called()

    def test_airplay_resume_waits_for_confirmed_initial_seek(self):
        self.begin(24)
        self.receiver.cached_at = 0
        self.assertEqual(self.receiver.media_controller.status.player_state, "BUFFERING")
        self.receiver.cached_at = 0
        status = self.receiver.media_controller.status
        self.assertEqual(status.adjusted_current_time, 24)
        self.assertEqual(status.player_state, "PLAYING")
        self.receiver.stop_owned("http://relay/cast/fixture")

    def test_available_airplay_receivers_advertise_audio(self):
        rows = [
            {"entity": f"media_player.fixture_{index}", "name": name, "castId": DEVICE,
             "peer": "media_player.google_cast", "kind": kind,
             **({"address": f"10.54.8.{index + 10}"} if kind == "airplay" else {})}
            for index, (name, kind) in enumerate((
                ("First AirPlay", "airplay"), ("Second AirPlay", "airplay"),
                ("Offline AirPlay", "airplay"), ("DLNA", "dlna"),
            ))
        ]
        with patch.object(HomeAssistant, "poll"):
            api = HomeAssistant("http://10.54.8.2:8123", "fixture", rows)
        self.addCleanup(api.close)
        for renderer in api.renderers.values():
            state = "unavailable" if renderer.name == "Offline AirPlay" else "idle"
            api.cache[renderer.id] = (State.read({"state": state, "attributes": {}}), time.monotonic())

        devices = {row["name"]: row for row in api.list()}
        self.assertEqual(set(devices), {"First AirPlay", "Second AirPlay", "DLNA"})
        self.assertIs(devices["First AirPlay"]["audio"], True)
        self.assertIs(devices["Second AirPlay"]["audio"], True)
        self.assertNotIn("audio", devices["DLNA"])

    def test_airplay_audio_queue_advances_and_disconnects(self):
        airplay = Mock()
        renderer = {"id":self.renderer.id,"name":self.renderer.name,"kind":"airplay","castId":DEVICE}
        airplay.list.return_value = [renderer]
        airplay.physical_id.side_effect = lambda device: DEVICE if device == self.renderer.id else device
        airplay.renderers = {self.renderer.id:self.renderer}
        cast = Mock(can_seek=True)
        cast.status = SimpleNamespace(app_id=None, volume_level=None, volume_muted=None)
        airplay.connect.return_value = cast
        items = (("track0001.m4a","First","Artist",60), ("track0002.m4a","Second","Artist",60))
        source = Source("audio/mp4", entry=items[0][0], native_items=items, release=Mock())
        controller = Controller("http://10.54.8.3:8090", FakeDevices(), Mock(), Mock(return_value=source), dlna=airplay)
        self.addCleanup(controller.close)
        data = {"device":self.renderer.id, "title":"First", "source":{"kind":"music-retained","id":"fixture"},
                "persistentMusic":True}
        with self.assertRaises(ServiceError):
            controller.prepare(OWNER,data,{})
        renderer["audio"] = True
        grant = controller.prepare(OWNER,data,{})
        session = controller.owned(grant["id"], OWNER)
        media = cast.media_controller
        def report(url, state, reason=None, position=0):
            media.status = SimpleNamespace(content_id=url, player_state=state, idle_reason=reason,
                                           adjusted_current_time=position, duration=60)
        media.play_media.side_effect = lambda url, *args, **kwargs: report(url,"PLAYING")
        controller.start(session,0,True)
        first = session.url
        self.assertTrue(first.endswith("track0001.m4a"))
        self.assertEqual(controller.status(session)["state"],"playing")
        report(first,"IDLE","FINISHED",60)
        self.assertEqual(controller.status(session)["state"],"loading")
        second = session.url
        self.assertTrue(second.endswith("track0002.m4a"))
        self.assertEqual(controller.status(session)["queueOffset"],1)
        controller.command(session,"previous",None)
        self.assertEqual(session.url,first)
        controller.command(session,"next",None)
        self.assertEqual(session.url,second)
        controller.disconnect_device(OWNER,self.renderer.id)
        cast.stop_owned.assert_called_once_with(second)
        source.release.assert_called_once()
        media.queue_next.assert_not_called()

    def test_controller_routes_video_to_airplay_and_disconnects_by_device(self):
        self.api.list.return_value = [{"id":self.renderer.id,"name":self.renderer.name,"kind":"airplay","castId":DEVICE}]
        self.api.physical_id.side_effect = lambda device: DEVICE if device == self.renderer.id else device
        self.api.renderers = {self.renderer.id:self.renderer}
        self.api.connect.return_value = self.receiver
        source = Source(MIME_HLS, external="/iptv/cast/access/fixture/secret/a0.m3u8", release=Mock())
        controller = Controller("http://10.54.8.15:58103", FakeDevices(), lambda *_: OWNER, lambda *_: source, dlna=self.api)
        self.addCleanup(controller.close)
        with patch("cast_service.movie_playlist", side_effect=lambda url:url), patch("cast_service.prime_airplay_movie"):
            prepared = controller.prepare(OWNER, {"device":self.renderer.id,"title":"Fixture","source":{"kind":"relay-vod"},"persistentVideo":True}, {})
            session = controller.owned(prepared["id"], OWNER)
            controller.start(session, 0, True)
        self.assertTrue(self.load_started.wait(2))
        self.receiver.cached_at = 0
        self.assertEqual(controller.status(session)["state"], "playing")
        self.assertEqual(controller.active(OWNER)[0]["device"]["kind"], "airplay")
        controller.disconnect_device(OWNER,self.renderer.id)
        source.release.assert_called_once()

    def test_airplay_prebuffers_initial_and_resume_relay_segments(self):
        base = "http://10.54.8.15:58103/iptv/cast/access/id/secret/"
        with patch("ha_dlna.requests.Session") as factory:
            client=factory.return_value.__enter__.return_value
            response=client.get.return_value.__enter__.return_value
            response.status_code=200
            response.raw.read.return_value=b"G"
            prime_airplay_movie(base+"a0-v720.m3u8", 333)
            self.assertEqual([call.args[0] for call in client.get.call_args_list], [base+"a0-v720-0.ts",base+"a0-v720-332.ts"])
            client.get.reset_mock()
            prime_airplay_movie(base+"a0-v720-start332.m3u8",0)
            self.assertEqual([call.args[0] for call in client.get.call_args_list], [base+"a0-v720-332.ts"])



if __name__ == "__main__":
    unittest.main()
