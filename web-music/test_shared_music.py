"""Fixture coverage of real HTTP playlist/range requests and worker recovery."""
import copy
import http.server
import json
from pathlib import Path
import tempfile
import threading
import unittest
from urllib.parse import parse_qs, urlsplit
import uuid

from media_service import ServiceError
from shared_music import Emby, Worker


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
            store["lists"]["playlist1"] = {"Id": "playlist1", "Name": query["Name"], "Type": "Playlist", "MediaType": "Audio"}
            store["members"] = []
            store["creates"] += 1
            return self.reply({"Id": "playlist1"})
        if parts == ["Items", "playlist1"] and self.command == "POST":
            store["lists"]["playlist1"].update(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            return self.reply()
        if parts == ["Items", "playlist1"] and self.command == "DELETE":
            store["lists"].pop("playlist1", None)
            return self.reply()
        if parts[:3] == ["Playlists", "playlist1", "Items"]:
            members = store["members"]
            if self.command == "GET":
                return self.reply({"Items": [{"PlaylistItemId": e, "Id": i} for e, i in members], "TotalRecordCount": len(members)})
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

    def __call__(self, data):
        if data["action"] == "checkpoint":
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
                else:
                    self.job[key] = copy.deepcopy(value)
            return {"ok": True}
        self.commits.append(copy.deepcopy(data))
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
                "name": "Family", "entries": [{"id": str(uuid.uuid4()), "track": {"id": item}} for item in ("a", "missing", "b", "a")],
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


if __name__ == "__main__":
    unittest.main()
