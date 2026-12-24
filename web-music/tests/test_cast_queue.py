"""Synthetic unit tests for auth-scoped read-only Cast music queue snapshots."""
import sys
from pathlib import Path
from types import SimpleNamespace
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import cast_service  # noqa: E402
import media_service as media  # noqa: E402


class FakeMediaController:
    def __init__(self, content_id="", player_state="PLAYING", duration=200, position=42):
        self.status = SimpleNamespace(
            content_id=content_id,
            player_state=player_state,
            idle_reason=None,
            duration=duration,
            adjusted_current_time=position,
        )


class FakeDevices:
    def __init__(self):
        self.items = [{"id": "11111111-1111-1111-1111-111111111111", "name": "Living Room", "kind": "audio"}]

    def list(self):
        return list(self.items)

    def release(self, *args, **kwargs):
        pass

    def close(self):
        pass


class FakeOnlineQueue:
    def __init__(self, tracks):
        self.tracks = list(tracks)

    def activate(self, index, remaining):
        return False


class CastQueueTests(unittest.TestCase):
    def setUp(self):
        self.owner = ("user-1", 1, "prof-1")
        self.other_owner = ("user-2", 1, "prof-2")
        self.devices = FakeDevices()
        self.controller = cast_service.Controller(
            "http://192.168.1.10:8103",
            self.devices,
            lambda *args: self.owner,
            lambda owner, desc, headers: cast_service.Source("audio/mp4"),
            radio_tracks=lambda *args, **kwargs: [],
        )

    def tearDown(self):
        self.controller.close()

    def _add_session(self, *, persistent_music=True, playlist=None, source=None, radio=None, queue_offset=0):
        src = source or cast_service.Source("audio/mp4")
        session = cast_service.Session(
            self.owner,
            self.devices.items[0]["id"],
            "Test Track",
            src,
            kind="music",
            persistent_music=persistent_music,
            playlist=playlist,
            radio=radio,
            queue_offset=queue_offset,
        )
        session.started = True
        session.url = f"http://192.168.1.10:8103{session.prefix}{src.entry}"
        with self.controller.lock:
            self.controller.sessions[session.id] = session
        return session

    def test_music_playlist_validation(self):
        valid = cast_service.music_playlist({"kind": "library", "id": "list_1-abc", "title": "Evening Drive"})
        self.assertEqual(valid, {"kind": "library", "id": "list_1-abc", "title": "Evening Drive"})
        yt = cast_service.music_playlist({"kind": "youtube", "id": "PL123456", "title": "Mix"})
        self.assertEqual(yt["kind"], "youtube")
        for bad in (
            None,
            {"kind": "other", "id": "abc", "title": "Mix"},
            {"kind": "library", "id": "../etc", "title": "Mix"},
            {"kind": "library", "id": "abc", "title": ""},
        ):
            with self.assertRaises(media.ServiceError) as ctx:
                cast_service.music_playlist(bad)
            self.assertEqual(ctx.exception.status, 400)

    def test_prepare_accepts_none_playlist_and_rejects_invalid(self):
        headers = {}
        prepared = self.controller.prepare(
            self.owner,
            {
                "device": self.devices.items[0]["id"],
                "title": "Song",
                "persistentMusic": True,
                "playlist": None,
                "source": {"kind": "music", "video": "dQw4w9WgXcQ"},
            },
            headers,
        )
        session = self.controller.lookup(prepared["id"])
        self.assertIsNone(session.playlist)

    def test_queue_auth_scoping_and_non_music_rejection(self):
        session = self._add_session(persistent_music=True)
        with self.assertRaises(media.ServiceError) as wrong_owner:
            self.controller.owned(session.id, self.other_owner)
        self.assertEqual(wrong_owner.exception.status, 403)

        video_session = self._add_session(persistent_music=False)
        with self.assertRaises(media.ServiceError) as not_music:
            self.controller.music_queue(video_session)
        self.assertEqual(not_music.exception.status, 410)

    def test_queue_online_snapshot_updates_native_offset_and_preserves_playlist(self):
        tracks = [
            {"video": "aaaaaaaaaaa", "title": "Track 1", "artist": "Artist A", "duration": 180},
            {"video": "bbbbbbbbbbb", "title": "Track 2", "artist": "Artist B", "duration": 210},
            {"video": "ccccccccccc", "title": "Track 3", "artist": "Artist C", "duration": 240},
        ]
        native = tuple((f"track{i:04}.m4a", t["title"], t["artist"], t["duration"]) for i, t in enumerate(tracks))
        source = cast_service.Source("audio/mp4", entry=native[0][0], native_items=native, online_queue=FakeOnlineQueue(tracks))
        playlist = {"kind": "library", "id": "pl-evening", "title": "Evening Drive"}
        session = self._add_session(source=source, playlist=playlist, queue_offset=0)
        session.cast = SimpleNamespace(
            media_controller=FakeMediaController(content_id=f"http://192.168.1.10:8103{session.prefix}track0001.m4a"),
            status=SimpleNamespace(volume_level=0.5, volume_muted=False),
        )
        snapshot = self.controller.music_queue(session)
        self.assertEqual(snapshot["current"], 1)
        self.assertEqual(snapshot["offset"], 0)
        self.assertEqual(snapshot["length"], 3)
        self.assertEqual(snapshot["playlist"], playlist)
        self.assertEqual([t["title"] for t in snapshot["tracks"]], ["Track 1", "Track 2", "Track 3"])

    def test_active_includes_playlist_metadata(self):
        playlist = {"kind": "youtube", "id": "PL_99", "title": "Late Night"}
        session = self._add_session(playlist=playlist)
        session.cast = SimpleNamespace(
            media_controller=FakeMediaController(content_id=session.url),
            status=SimpleNamespace(volume_level=0.7, volume_muted=False, app_id="CC1AD845", session_id="app-session-1"),
        )
        active = self.controller.active(self.owner)
        self.assertEqual(len(active), 1)
        self.assertTrue(active[0]["persistentMusic"])
        self.assertEqual(active[0]["playlist"], playlist)


if __name__ == "__main__":
    unittest.main()
