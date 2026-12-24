import json
import os
import unittest
from unittest.mock import patch
from types import SimpleNamespace

import media_service as media
from playlist_library import PlaylistLibrary, WorkerAuthority, rpc
from music_service import Handler
from catalog import Catalog

PROFILE = "00000000-0000-4000-8000-000000000001"
LIST = "00000000-0000-4000-8000-000000000002"
ENTRY = "00000000-0000-4000-8000-000000000003"


class PlaylistTests(unittest.TestCase):
    def test_request_and_internal_resolve(self):
        calls = []
        def transport(*args):
            calls.append(args)
            return {"entries": [{"id": ENTRY}]} if args[1]["p_request"]["action"] == "resolve-many" else {"ok": True}
        library = PlaylistLibrary(transport, "a" * 64)
        self.assertEqual(library.request("Bearer fixture", "key", 1, PROFILE,
                         {"action": "read", "profile": 1, "profileUuid": PROFILE}), {"ok": True})
        self.assertEqual(calls[-1], ("nuvio_music_library", {"p_profile_index": 1,
                         "p_profile_uuid": PROFILE, "p_request": {"action": "read"}}, "key", "Bearer fixture"))
        library.request("Bearer fixture", "key", 1, PROFILE, {"action":"access","profile":1,"profileUuid":PROFILE,
            "targetProfileUuid":ENTRY,"accountId":LIST,"listId":LIST,"role":"viewer"})
        self.assertEqual(calls[-1][1]["p_request"]["targetProfileUuid"], ENTRY)
        self.assertNotIn("profileUuid", calls[-1][1]["p_request"])
        library.request("Bearer fixture", "key", 1, PROFILE, {"action":"edit","listId":LIST,
            "name":"Revised","entryIds":[ENTRY],"expectedRevision":3,"operationId":"edit"})
        self.assertEqual(calls[-1][1]["p_request"]["entryIds"], [ENTRY])
        collection = {"provider": "youtube", "kind": "playlist", "id": "VLPLfixture", "title": "Fixture Mix"}
        library.request("Bearer fixture", "key", 1, PROFILE,
                        {"action": "share-link", "collection": collection, "operationId": "share"})
        self.assertEqual(calls[-1][1]["p_request"],
                         {"action": "share-link", "collection": collection, "operationId": "share"})
        with self.assertRaises(media.ServiceError) as denied:
            library.request("Bearer fixture", "key", 1, PROFILE, {"action": "resolve-many"})
        self.assertEqual(denied.exception.code, "invalid_playlist_request")
        library.snapshot("Bearer fixture", "key", 1, PROFILE, LIST)
        self.assertEqual(calls[-1][1]["p_request"], {"action": "snapshot", "listId": LIST})
        self.assertEqual(calls[-1][1]["p_provider_token"], "a" * 64)
        self.assertEqual(library.resolve("Bearer fixture", "key", 1, PROFILE, LIST, ENTRY), {"id": ENTRY})
        self.assertEqual(calls[-1][1]["p_provider_token"], "a" * 64)
        self.assertEqual(calls[-1][1]["p_request"]["entries"], [{"listId": LIST, "entryId": ENTRY}])

    def test_worker_token_separate_from_browser_jwt(self):
        calls = []
        worker = WorkerAuthority("public-key", "b" * 64, lambda *args: calls.append(args) or {"job": None})
        self.assertEqual(worker({"action": "claim"}), {"job": None})
        self.assertEqual(calls, [("nuvio_music_worker", {"p_token": "b" * 64,
                                                        "p_request": {"action": "claim"}}, "public-key")])
        with self.assertRaises(ValueError):
            WorkerAuthority("public-key", "malformed")

    def test_authority_errors_are_bounded_and_sanitized(self):
        response = SimpleNamespace(status=400, read=lambda size: json.dumps({
            "message": "playlist_conflict", "details": "sensitive fixture only"}).encode())
        class Context:
            def __enter__(self): return response
            def __exit__(self, *args): return False
        class Connection:
            def __init__(self, host, **kwargs):
                self.host = host
            def request(self, method, route, data, headers):
                self.route = route
            def getresponse(self): return Context()
            def close(self): pass
        with (
            patch.dict(os.environ, NUVIO_HOME_ACCOUNT_URL="https://account.example.invalid"),
            patch("media_service.http.client.HTTPSConnection", Connection),
        ):
            with self.assertRaises(media.ServiceError) as denied:
                rpc("nuvio_music_library", {}, "key", "Bearer fixture")
            self.assertEqual(denied.exception.status, 409)
            self.assertEqual(denied.exception.code, "playlist_conflict")

    def test_handler_verifies_profile_before_library(self):
        calls = []
        class Headers(dict):
            pass
        class Fixture:
            path = "/music/web/library"
            headers = Headers(Authorization="Bearer browser", apikey="public")
            def json_body(self):
                return {"action": "read", "profile": 1, "profileUuid": PROFILE}
            def reply_json(self, status, response):
                calls.append(("reply", status, response))
        fixture = Fixture()
        def verifier(*args):
            calls.append(("verify", args))
            return (PROFILE, PROFILE)
        fixture.server = SimpleNamespace(service=SimpleNamespace(
            owner_verifier=verifier,
            playlists=SimpleNamespace(request=lambda *args: calls.append(("rpc", args)) or {"lists": []})))
        Handler.post(fixture)
        self.assertEqual([x[0] for x in calls], ["verify", "rpc", "reply"])
        calls.clear()
        def denied(*args):
            raise media.ServiceError(403, "profile_unverified")
        fixture.server.service.owner_verifier = denied
        with self.assertRaises(media.ServiceError):
            Handler.post(fixture)
        self.assertEqual(calls, [])

    def test_catalog_playlist_is_bounded_and_preserves_duplicate_positions(self):
        class Client:
            def get_playlist(self, identifier, limit):
                self.received = (identifier, limit)
                row = {"videoId": "abcdefghijk", "title": "Synthetic"}
                return {"title": "Large fixture", "tracks": [row, row, {}] + [row] * 498,
                        "trackCount": 600}
        client = Client()
        catalog = Catalog(SimpleNamespace(ref=lambda url: None), client_factory=lambda: client)
        result = catalog.page({"action": "detail", "kind": "playlist", "id": "VLPLfixture"})
        self.assertEqual(client.received, ("PLfixture", 501))
        self.assertEqual(result["sourceCount"], 600)
        self.assertTrue(result["truncated"])
        self.assertEqual(result["unavailableCount"], 1)
        self.assertEqual(len(result["rows"][0]["items"]), 499)
        self.assertEqual([row["id"] for row in result["rows"][0]["items"][:2]], ["abcdefghijk"] * 2)
