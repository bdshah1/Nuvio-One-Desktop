"""Fixture coverage of real HTTP playlist/range requests and worker recovery."""
import copy
import http.server
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import unittest
from urllib.parse import parse_qs, urlsplit
import uuid

from media_service import ServiceError
from shared_music import Emby, Ingest, Worker


class FakeEmby(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, data=None, status=200, mime="application/json", headers=None):
        raw = data if isinstance(data, bytes) else json.dumps(data).encode() if data is not None else b""
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(raw)))
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(raw)

    def dispatch(self):
        store = self.server.store
        if self.headers.get("X-Emby-Token") != "fixture-token":
            return self.reply(status=401)
        url = urlsplit(self.path)
        parts = url.path.removeprefix("/emby/").split("/")
        query = {key: values[0] for key, values in parse_qs(url.query).items()}
        if parts == ["Users", "user", "Items"]:
            if query.get("IncludeItemTypes") == "Playlist":
                items = [row for row in store["lists"].values() if row["Name"] == query.get("SearchTerm")]
            else:
                if query.get("ParentId") != "lib":
                    return self.reply(status=403)
                ids = query.get("Ids")
                items = [row for row in store["audio"].values() if not ids or row["Id"] in ids.split(",")]
            return self.reply({"Items": items, "TotalRecordCount": len(items)})
        if parts[:3] == ["Users", "user", "Items"]:
            row = store["lists"].get(parts[3]) or store["audio"].get(parts[3])
            return self.reply(row, status=200 if row else 404)
        if parts == ["Playlists"] and self.command == "POST":
            store["lists"]["playlist1"] = {"Id": "playlist1", "Name": query["Name"], "Type": "Playlist", "IsFolder": True}
            store["members"] = []
            store["creates"] += 1
            return self.reply({"Id": "playlist1"})
        if parts == ["Items", "playlist1"] and self.command == "POST":
            if store.get("deny_rename"):
                return self.reply(status=403)
            store["lists"]["playlist1"].update(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            return self.reply()
        if parts == ["Items", "playlist1"] and self.command == "DELETE":
            store["lists"].pop("playlist1", None)
            return self.reply()
        if parts == ["Items", "lib", "Refresh"] and self.command == "POST":
            for file in self.server.root.glob("Nuvio/*/*/audio.m4a"):
                store["audio"]["indexed"] = {"Id":"indexed", "Type":"Audio", "Name":"Fixture",
                                                "Path":"/music/"+file.relative_to(self.server.root).as_posix(),
                                                "RunTimeTicks": 20_000_000}
                store["payload"] = file.read_bytes()
            return self.reply()
        if parts[:3] == ["Playlists", "playlist1", "Items"]:
            members = store["members"]
            if self.command == "GET":
                return self.reply({"Items": [{"PlaylistItemId": e, "Id": i, "Type":store["audio"].get(i,{}).get("Type","Audio"),
                                              "MediaType":store["audio"].get(i,{}).get("MediaType","Audio")} for e, i in members],
                                   "TotalRecordCount": len(members)})
            if self.command == "DELETE":
                store["members"] = [row for row in members if row[0] != query["EntryIds"]]
                return self.reply()
            if len(parts) == 6:
                row = next(row for row in members if row[0] == parts[3])
                members.remove(row)
                members.insert(int(parts[5]), row)
            else:
                store["adds"] += 1
                members.append(("entry" + str(store["adds"]), query["Ids"]))
            return self.reply()
        if parts[:1] == ["Audio"] and parts[2] == "stream":
            raw = store["payload"]
            if query.get("Static") != "true":
                return self.reply(status=403)
            if rng := self.headers.get("Range"):
                start, end = map(int, rng.removeprefix("bytes=").split("-"))
                return self.reply(raw[start:end + 1], 206, "audio/mp4", {"Content-Range": f"bytes {start}-{end}/{len(raw)}"})
            return self.reply(raw, mime="audio/mp4")
        return self.reply(status=404)

    do_GET = do_POST = do_DELETE = dispatch


class Authority:
    def __init__(self, job):
        self.job = copy.deepcopy(job)
        self.commits = []
        self.lose_append_checkpoint = False
        self.revoked = set()
        self.revoke_on_mapping = False

    def __call__(self, data):
        if data["action"] == "checkpoint":
            if self.revoke_on_mapping and data.get("entryMappings"):
                self.revoke_on_mapping = False
                self.revoked.add(data["entryMappings"][0]["id"])
            requester_id = data.get("requesterEntryId") or (data.get("intent") or {}).get("logicalEntryId")
            if requester_id in self.revoked:
                raise ServiceError(403, "playlist_entry_authorization_revoked")
            if self.lose_append_checkpoint and data.get("entryMappings"):
                self.lose_append_checkpoint = False
                # Crash after the remote mutation and before durable checkpoint.
                raise RuntimeError("fixture crash")
            for key, value in data.items():
                if key in ("action", "jobId", "leaseId"):
                    continue
                if key == "entryMappings":
                    for mapping in value:
                        for row in self.job["entries"]:
                            if row["id"] == mapping["id"]:
                                row.update(mapping)
                elif key == "entryUnmappings":
                    for row in self.job["entries"]:
                        if row["id"] in value:
                            row.pop("backendEntryId", None)
                            row.pop("backendItemId", None)
                else:
                    self.job[key] = copy.deepcopy(value)
            return {"ok": True}
        self.commits.append(copy.deepcopy(data))
        for result in data.get("entries", []):
            for row in self.job["entries"]:
                if row["id"] == result["id"]:
                    row.update(result)
        return {"ok": True}


class FixtureIngest:
    def __init__(self, backend):
        self.backend = backend

    def prepare(self, owner, track, heartbeat):
        heartbeat()
        if track["id"] == "missing":
            raise ServiceError(422, "shared_preparation_failed")
        return self.backend.exact_audio(track["id"])


class SharedMusicTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        payload = b"recording-bytes"
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeEmby)
        self.server.root = self.root
        self.store = self.server.store = {"lists": {}, "members": [], "audio": {}, "payload": payload, "creates": 0, "adds": 0}
        for item in ("a", "b"):
            (self.root / f"{item}.m4a").write_bytes(payload)
            self.store["audio"][item] = {"Id": item, "Name": item, "Type": "Audio", "Path": f"/music/{item}.m4a", "RunTimeTicks": 20000000}
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.backend = Emby(f"http://127.0.0.1:{self.server.server_port}", "fixture-token", "user", "lib", "/music", self.root)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def job(self):
        return {"id": "job1", "leaseId": "lease1", "action": "create", "listId": str(uuid.uuid4()), "owner": ["account", "profile"],
                "name": "Family", "entries": [{"id":str(uuid.uuid4()), "track":{"id":item}, "state":"pending",
                    "requester":["00000000-0000-4000-8000-000000000001","00000000-0000-4000-8000-000000000002"],
                    "requesterProfile":1} for item in ("a", "missing", "b", "a")],
                "expectedBackendEntryIds": [], "expectedBackendItems": [], "intent": None}

    def test_crash_recovery_partial_duplicate_order_and_delete(self):
        authority = Authority(self.job())
        worker = Worker(self.backend, authority, FixtureIngest(self.backend))
        authority.lose_append_checkpoint = True
        with self.assertRaises(RuntimeError):
            worker.run_job(copy.deepcopy(authority.job))
        self.assertEqual(self.store["adds"], 1)
        worker.run_job(copy.deepcopy(authority.job))
        self.assertEqual(self.store["creates"], 1)
        self.assertEqual(self.store["adds"], 3)
        self.assertEqual([item for _, item in self.store["members"]], ["a", "b", "a"])
        self.assertEqual([row["state"] for row in authority.commits[-1]["entries"]], ["ready", "failed", "ready", "ready"])
        self.assertEqual(self.store["lists"]["playlist1"]["Name"], "Family")
        authority.job["entries"] = [authority.job["entries"][2], authority.job["entries"][0]]
        authority.job["action"] = "sync"
        worker.run_job(copy.deepcopy(authority.job))
        self.assertEqual([item for _, item in self.store["members"]], ["b", "a"])
        authority.job["action"] = "delete"
        worker.run_job(copy.deepcopy(authority.job))
        self.assertFalse(self.store["lists"])
        self.assertTrue((self.root / "a.m4a").is_file())

    def test_emby_4_8_playlist_without_mediatype_and_metadata_denial(self):
        self.store["deny_rename"] = True
        job = self.job()
        logical = job["listId"]
        playlist = self.backend.create(logical)
        # A lost creation acknowledgement must recover the same empty playlist
        # from its unique marker despite the absent MediaType in the DTO.
        self.assertEqual(self.backend.create(logical),playlist)
        self.assertEqual(self.store["creates"],1)
        self.assertEqual(self.backend.members(playlist),[])
        authority = Authority(job)
        worker = Worker(self.backend,authority,FixtureIngest(self.backend))
        worker.run_job(copy.deepcopy(job))
        self.assertIsNone(authority.commits[-1].get("error"))
        self.assertEqual(self.store["lists"][playlist]["Name"],"Nuvio "+logical)
        self.assertEqual([item for _,item in self.backend.members(playlist)],["a","b","a"])
        # Null playlist MediaType must never authorize a video membership.
        self.store["audio"]["b"]["Type"]="Video"
        with self.assertRaises(ServiceError) as raised:
            self.backend.members(playlist)
        self.assertEqual(raised.exception.code,"shared_backend_identity_invalid")
        self.store["audio"]["b"]["Type"]="Audio"
        self.backend.delete(playlist)
        self.assertFalse(self.store["lists"])

    def test_later_owner_edit_cannot_widen_original_requester(self):
        from unittest.mock import Mock
        job = self.job()
        job["entries"] = job["entries"][:1]
        row = job["entries"][0]
        permitted = ["00000000-0000-4000-8000-000000000010","00000000-0000-4000-8000-000000000011"]
        job["owner"] = permitted
        row["track"]["provider"] = "local"
        ingest = Mock()
        def prepare(owner, track, heartbeat):
            heartbeat()
            if owner != tuple(permitted):
                raise ServiceError(403, "shared_source_not_permitted")
            return self.backend.exact_audio(track["id"])
        ingest.prepare.side_effect = prepare
        authority = Authority(job)
        worker = Worker(self.backend, authority, ingest)
        worker.run_job(copy.deepcopy(job))
        self.assertEqual(ingest.prepare.call_args.args[0], tuple(row["requester"]))
        self.assertEqual(authority.commits[-1]["entries"][0]["error"], "shared_source_not_permitted")
        self.assertEqual(self.store["members"], [])

    def test_requester_revoked_during_append_removes_only_pending_membership(self):
        job = self.job()
        job["entries"] = job["entries"][:1]
        authority = Authority(job)
        authority.revoke_on_mapping = True
        worker = Worker(self.backend, authority, FixtureIngest(self.backend))
        worker.run_job(copy.deepcopy(job))
        self.assertEqual(authority.commits[-1]["entries"][0]["error"], "playlist_entry_authorization_revoked")
        self.assertEqual(self.store["members"], [])
        self.assertIsNone(authority.job["intent"])
        self.assertTrue((self.root / "a.m4a").is_file())

    def test_lost_append_checkpoint_then_revocation_cannot_publish(self):
        job = self.job()
        job["entries"] = job["entries"][:1]
        authority = Authority(job)
        authority.lose_append_checkpoint = True
        worker = Worker(self.backend, authority, FixtureIngest(self.backend))
        with self.assertRaises(RuntimeError):
            worker.run_job(copy.deepcopy(job))
        self.assertEqual(len(self.store["members"]), 1)
        authority.revoked.add(job["entries"][0]["id"])
        worker.run_job(copy.deepcopy(authority.job))
        self.assertEqual(authority.commits[-1]["error"], "playlist_entry_authorization_revoked")
        self.assertEqual(self.store["members"], [])
        self.assertIsNone(authority.job["intent"])
        self.assertTrue((self.root / "a.m4a").is_file())

    def test_scope_range_and_outside_edit(self):
        authority = Authority(self.job())
        worker = Worker(self.backend, authority, FixtureIngest(self.backend))
        worker.run_job(copy.deepcopy(authority.job))
        mapped = authority.job["entries"][0]
        row = {**mapped, "backendId": "playlist1"}
        audio = self.backend.resolved([row])[0]
        with self.backend.open_audio(audio, "bytes=2-5")[1] as response:
            self.assertEqual(response.read(), self.store["payload"][2:6])
        self.store["members"].reverse()
        worker.run_job(copy.deepcopy(authority.job))
        self.assertEqual(authority.commits[-1]["error"], "shared_backend_conflict")
        self.store["members"] = []
        with self.assertRaises(ServiceError):
            self.backend.resolved([row])
        self.store["audio"]["a"]["Path"] = "/outside/a.m4a"
        with self.assertRaises(ServiceError):
            self.backend.exact_audio("a")

    def test_detail_refresh_sends_actual_order_for_reconciliation(self):
        from music_service import MusicService
        from types import SimpleNamespace
        from unittest.mock import Mock
        logical=self.job()["listId"]
        backend_id=self.backend.create(logical)
        self.backend.append(backend_id,"a")
        self.backend.append(backend_id,"b")
        original=self.backend.members(backend_id)
        self.backend.move(backend_id,original[1][0],0)
        authority=Mock()
        snapshot={"backendId":backend_id,"canReconcile":True,"expectedBackendEntryIds":[row[0] for row in original],
                  "expectedBackendItems":[row[1] for row in original],"revision":5,"accountId":"account",
                  "profileUuid":"profile","profile":1}
        playlists=Mock()
        playlists.snapshot.return_value=snapshot
        service=SimpleNamespace(shared=self.backend,shared_worker=SimpleNamespace(authority=authority),playlists=playlists)
        MusicService.refresh_shared(service,"Bearer fixture","key",1,"profile",logical)
        request=authority.call_args.args[0]
        self.assertEqual(request["expectedBackendItems"],["b","a"])
        self.assertEqual(request["expectedBackendEntryIds"],[original[1][0],original[0][0]])
        snapshot["canReconcile"]=False
        authority.reset_mock()
        MusicService.refresh_shared(service,"Bearer fixture","key",1,"profile",logical)
        authority.assert_not_called()

    def test_local_recording_ingest_static_playback_and_download(self):
        from music_service import DownloadService, LocalLibrary, run_probe
        from cast_sources import factory
        from types import SimpleNamespace
        from unittest.mock import Mock
        ffmpeg = os.environ.get("MUSIC_TEST_FFMPEG") or shutil.which("ffmpeg")
        ffprobe = os.environ.get("MUSIC_TEST_FFPROBE") or shutil.which("ffprobe")
        if not ffmpeg or not ffprobe:
            self.skipTest("FFmpeg unavailable")
        owned = self.root / "owned"
        owned.mkdir()
        subprocess.run([ffmpeg,"-hide_banner","-loglevel","error","-f","lavfi","-i","sine=frequency=440:duration=2",
                        "-c:a","pcm_s16le",str(owned/"tone.wav")], check=True)
        library = LocalLibrary(owned, ffprobe)
        download = DownloadService(self.root / "stage", library, ffmpeg, ffprobe)
        self.addCleanup(download.closed.set)
        owner = ("account", str(uuid.uuid4()))
        track = {"provider":"local", "id":next(iter(library.files())), "title":"Tagged fixture", "artist":"Fixture artist", "year":"2026"}
        ingest = Ingest(self.backend, download, {owner[0]})
        with self.assertRaises(ServiceError):
            ingest.prepare(("outsider", owner[1]), track, lambda:None)
        audio = ingest.prepare(owner, track, lambda:None)
        self.assertEqual(audio.item, "indexed")
        file = self.root / "Nuvio" / "local" / track["id"] / "audio.m4a"
        self.assertEqual(run_probe(file, ffprobe)["format"]["tags"]["title"], track["title"])
        self.assertEqual(ingest.prepare(owner, track, lambda:None).item, "indexed")
        logical = str(uuid.uuid4())
        backend_id = self.backend.create(logical)
        self.backend.append(backend_id, audio.item)
        entry_id = str(uuid.uuid4())
        row = {"id":entry_id, "listId":logical, "backendId":backend_id, "backendItemId":audio.item,
               "backendEntryId":self.backend.members(backend_id)[0][0]}
        playlists = Mock()
        playlists.resolve_many.return_value = [row]
        source_for = factory(SimpleNamespace(shared=self.backend, playlists=playlists), None)
        descriptor = {"kind":"music-shared","id":entry_id,"playlistId":logical,"profile":1,
                      "sharedQueue":[{"id":entry_id,"playlistId":logical}]}
        source = source_for(owner, descriptor, {"Authorization":"Bearer fixture", "apikey":"fixture"})
        self.assertEqual(len(source.native_items), 1)
        with source.prepared_items[source.entry]("bytes=2-5")[1] as response:
            self.assertEqual(response.read(), file.read_bytes()[2:6])
        job = download.start(owner, {"provider":"shared","id":entry_id,"playlistId":logical,"kind":"music",
                                    "quality":"standard","purpose":"play","requestId":str(uuid.uuid4())}, (self.backend,audio))
        import time
        deadline = time.monotonic()+30
        while job.state == "preparing" and time.monotonic()<deadline:
            time.sleep(.1)
        self.assertEqual(job.state, "ready", job.error)
        download.status(owner, job.id)
        _,handle,start,end,partial = download.read(job.id,job.filename,job.secret,"bytes=2-5")
        with handle:
            self.assertEqual(len(handle.read(end-start+1)),4)
        download.done(job)
        download.release(owner,job.id)


if __name__ == "__main__":
    unittest.main()
