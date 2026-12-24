import hashlib
from chapters import validated_chapters
from storyboard import descriptor, checked_descriptor
from media_service import jpeg_dimensions, webp_dimensions
import http.client
import io
import json
import os
import socket
import subprocess
import sys
from pathlib import Path
import threading
import unittest
from unittest.mock import MagicMock, patch
from urllib.parse import urljoin

from media_service import (
    BoundedServer, COMPACT_SEGMENT_PATH, Handler, HISTORY_PROOF_HEADER, HISTORY_PROOF_PATH,
    LONG_VOD_MANIFEST_LIMIT, MEDIA_LIMIT, MEDIA_MANIFEST_LIMIT, MASTER_MANIFEST_LIMIT,
    MEDIA_LINE_LIMIT, MIME_HLS, PREFIX, PROFILE_SESSION_LIMIT, SESSION_TTL,
    MediaService, PinnedHttps, ServiceError, Session, TargetBudget, Upstream, build_master,
    checked_url, configured_bind, configured_internal_key, fetch, home_account_connection, home_json,
    media_cookie, parse_segments, resolve_public, resolve_video, rewrite_compact_media, rewrite_media, validate_content_range,
    validate_profile, validate_range,
)


class HomeAccountConfigurationTests(unittest.TestCase):
    def test_configured_origin_uses_its_https_host_and_port(self):
        with (
            patch.dict(os.environ, NUVIO_HOME_ACCOUNT_URL="https://account.example.invalid:8443/"),
            patch("media_service.http.client.HTTPSConnection") as connection,
        ):
            self.assertIs(home_account_connection(3), connection.return_value)
            self.assertEqual(connection.call_args.args, ("account.example.invalid",))
            self.assertEqual(connection.call_args.kwargs["port"], 8443)

    def test_invalid_config_never_opens_a_connection(self):
        invalid = ("", "http://account.example.invalid", "https://user@account.example.invalid",
                   "https://account.example.invalid/path", "https://account.example.invalid:99999")
        with patch("media_service.http.client.HTTPSConnection") as connection:
            for origin in invalid:
                with self.subTest(origin=origin), patch.dict(os.environ, NUVIO_HOME_ACCOUNT_URL=origin):
                    with self.assertRaises(ServiceError):
                        home_json("/auth/v1/user", "Bearer fixture", "fixture-key")
            connection.assert_not_called()


VIDEO = "aqz-KE-bpKQ"
OWNER_ID = "4323eed7-4b2c-46bf-be4f-ce52a705d8c3"
PROFILE_ID = "d4aec8da-746c-41cc-8d4c-a2990571c656"
OWNER = (OWNER_ID, PROFILE_ID)
OTHER = ("c40433c4-0ac0-4cbc-a13e-e73b43ee87fd", PROFILE_ID)
MASTER_URL = "https://r1.googlevideo.com/hls/master.m3u8"
MASTER = b"""#EXTM3U
#EXT-X-VERSION:6
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="a1",NAME="English, original",DEFAULT=YES,URI="audio/index.m3u8"
#EXT-X-STREAM-INF:BANDWIDTH=700000,CODECS="avc1.64001f,mp4a.40.2",RESOLUTION=854x480,AUDIO="a1"
v480/index.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=3000000,CODECS="avc1.640028,mp4a.40.2",RESOLUTION=1920x1080,AUDIO="a1"
https://r2.googlevideo.com/video/index.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=2000000,CODECS="vp09.00.10.08,opus",RESOLUTION=1920x1080
vp9/index.m3u8
"""
MEDIA = b"""#EXTM3U
#EXT-X-VERSION:6
#EXT-X-MAP:URI="init.mp4"
#EXTINF:5.0,unused upstream description
one.m4s
#EXTINF:5.0,
https://r3.googlevideo.com/two.m4s
#EXT-X-ENDLIST
"""


def resolver(video, timeout=40):
    assert video == VIDEO
    return {"masters": [MASTER_URL], "durationMs": 10000, "isLive": False}


def fetcher(url, limit, **kwargs):
    if kwargs.get("sponsor"):
        prefix = hashlib.sha256(VIDEO.encode()).hexdigest()[:4]
        assert f"/{prefix}?" in url and VIDEO not in url
        return Upstream(200, "application/json", json.dumps([
            {"videoID": "01234567890", "segments": [{"category": "sponsor", "segment": [0, 100], "actionType": "skip"}]},
            {"videoID": VIDEO, "segments": [
                {"category": "sponsor", "segment": [2.5, 4.0], "actionType": "skip"},
                {"category": "intro", "segment": [2, 1], "actionType": "skip"},
                {"category": "sponsor", "segment": [0, 5], "actionType": "mute"},
            ]},
        ]).encode())
    if url == MASTER_URL:
        return Upstream(200, MIME_HLS, MASTER)
    if url.endswith("index.m3u8"):
        return Upstream(200, MIME_HLS, MEDIA)
    if kwargs.get("byte_range") == "bytes=2-3":
        return Upstream(206, "video/mp4", b"23", "bytes 2-3/10")
    return Upstream(200, "video/mp4", b"0123456789")


class SecurityTests(unittest.TestCase):
    def test_bind_defaults_to_loopback_and_overlay_is_explicit(self):
        with patch.dict("os.environ", {}, clear=True):
            self.assertEqual(configured_bind(), "127.0.0.1")
        with patch.dict("os.environ", {"ONETUBE_MEDIA_BIND": "0.0.0.0"}):
            self.assertEqual(configured_bind(), "0.0.0.0")
        with patch.dict("os.environ", {"ONETUBE_MEDIA_BIND": "unexpected"}):
            with self.assertRaises(ValueError):
                configured_bind()

    def test_internal_key_file_is_optional_bounded_and_ascii(self):
        with patch.dict("os.environ", {}, clear=True):
            self.assertIsNone(configured_internal_key())
        with patch.dict("os.environ", {"ONETUBE_MEDIA_INTERNAL_KEY_FILE": "fixture"}):
            with patch("media_service.Path.open", return_value=io.BytesIO(b"a" * 64 + b"\r\n")):
                self.assertEqual(configured_internal_key(), "a" * 64)
            for invalid in (b"short", b"x" * 131, b"\xff" * 40, b" " * 64):
                with patch("media_service.Path.open", return_value=io.BytesIO(invalid)):
                    with self.assertRaises(ValueError):
                        configured_internal_key()

    def test_allowlist_and_authority(self):
        checked_url("https://r1.googlevideo.com/path?signature=opaque")
        checked_url("https://sponsor.ajay.app/api/skipSegments/abcd", sponsor=True)
        for url in [
            "http://r1.googlevideo.com/foo",
            "https://googlevideo.com.evil.example/foo",
            "https://evilgooglevideo.com/foo",
            "https://googlevideo.com:444/foo",
            "https://test@googlevideo.com/foo",
            "https://googlevideo.com@127.0.0.1/foo",
            "https://googlevideo.com\\@evil.example/foo",
            "https://googlevideo.com/foo#fragment",
            "https://googlevideo.com/foo\n",
            "https://127.0.0.1/foo",
        ]:
            with self.subTest(url=url), self.assertRaises(ServiceError):
                checked_url(url)

    def test_reject_mixed_dns_responses(self):
        good = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443))
        for address in ["127.0.0.1", "10.54.8.13", "169.254.169.254", "224.0.0.1", "100.64.0.1"]:
            bad = (socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 443))
            with self.subTest(address=address), patch("socket.getaddrinfo", return_value=[good, bad]):
                with self.assertRaises(ServiceError):
                    resolve_public("r1.googlevideo.com")
        with patch("socket.getaddrinfo", return_value=[good]):
            self.assertEqual(resolve_public("r1.googlevideo.com"), ["8.8.8.8"])
        mapped = (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::ffff:127.0.0.1", 443, 0, 0))
        with patch("socket.getaddrinfo", return_value=[mapped]), self.assertRaises(ServiceError):
            resolve_public("r1.googlevideo.com")

    def test_tls_connect_pins_address_and_checks_original_hostname(self):
        raw_socket, wrapped_socket = MagicMock(), MagicMock()
        with patch("media_service.resolve_public", return_value=["8.8.8.8"]), \
             patch("socket.create_connection", return_value=raw_socket) as connect, \
             patch("media_service.TLS") as tls:
            tls.wrap_socket.return_value = wrapped_socket
            client = PinnedHttps("r1.googlevideo.com", timeout=5)
            client.connect()
            self.assertEqual(connect.call_args.args[0], ("8.8.8.8", 443))
            tls.wrap_socket.assert_called_once_with(raw_socket, server_hostname="r1.googlevideo.com")
            self.assertIs(client.sock, wrapped_socket)
            client.close()

    def test_upstream_redirect_is_not_followed(self):
        with patch("media_service.PinnedHttps") as connection:
            response = connection.return_value.getresponse.return_value.__enter__.return_value
            response.status = 302
            response.getheader.return_value = "https://127.0.0.1/private"
            with self.assertRaises(ServiceError):
                fetch("https://r1.googlevideo.com/path", 1024)
            connection.assert_called_once_with("r1.googlevideo.com", timeout=12)
            connection.return_value.request.assert_called_once()

    def test_sprite_redirect_is_never_followed(self):
        with patch("media_service.PinnedHttps") as connection:
            response = connection.return_value.getresponse.return_value.__enter__.return_value
            response.status = 302
            response.getheader.return_value = "https://127.0.0.1/private"
            with self.assertRaises(ServiceError):
                fetch(f"https://i.ytimg.com/sb/{VIDEO}/storyboard3_L2/M0.jpg?sqp=x", 1024, sprite=True, media_redirects=2)
            connection.assert_called_once()

    def test_media_segment_redirects_preserve_range_and_revalidate_destination(self):
        first, second = MagicMock(), MagicMock()
        redirected = first.getresponse.return_value.__enter__.return_value
        redirected.status = 302
        redirected.headers.get_all.return_value = ["https://r2.googlevideo.com/videoplayback?fixture=redirected"]
        final = second.getresponse.return_value.__enter__.return_value
        final.status = 206
        final.getheader.side_effect = lambda name, default=None: {
            "Content-Length": "4", "Content-Range": "bytes 3-6/12", "Content-Type": "audio/mp4",
        }.get(name, default)
        final.read1.side_effect = [b"test", b""]
        with patch("media_service.PinnedHttps", side_effect=[first, second]) as connection:
            result = fetch("https://r1.googlevideo.com/segment", 1024, byte_range="bytes=3-6", media_redirects=2)
        self.assertEqual(result.body, b"test")
        self.assertEqual(result.content_range, "bytes 3-6/12")
        self.assertEqual([call.args[0] for call in connection.call_args_list], ["r1.googlevideo.com", "r2.googlevideo.com"])
        for client in (first, second):
            self.assertEqual(client.request.call_args.kwargs["headers"]["Range"], "bytes=3-6")
            self.assertNotIn("Authorization", client.request.call_args.kwargs["headers"])
            self.assertNotIn("Cookie", client.request.call_args.kwargs["headers"])
            client.close.assert_called_once()

    def test_media_redirects_reject_unapproved_or_ambiguous_destinations(self):
        for locations in (["http://r2.googlevideo.com/segment"], ["https://127.0.0.1/private"],
                          ["https://r2.googlevideo.com.example/segment"], ["https://r2.googlevideo.com:444/segment"],
                          ["https://r2.googlevideo.com/segment\r\nX-Test: yes"], ["https://r2.googlevideo.com\\segment"], [],
                          ["https://r2.googlevideo.com/a", "https://r2.googlevideo.com/b"]):
            with self.subTest(locations=locations), patch("media_service.PinnedHttps") as connection:
                response = connection.return_value.getresponse.return_value.__enter__.return_value
                response.status = 302
                response.headers.get_all.return_value = locations
                with self.assertRaises(ServiceError):
                    fetch("https://r1.googlevideo.com/segment", 1024, media_redirects=2)
                connection.assert_called_once()

    def test_media_redirects_share_the_original_request_deadline(self):
        first = MagicMock()
        response = first.getresponse.return_value.__enter__.return_value
        response.status = 302
        response.headers.get_all.return_value = ["/redirected-segment"]
        clock = [0.0]
        first.close.side_effect = lambda: clock.__setitem__(0, 26.0)
        with patch("media_service.time.monotonic", side_effect=lambda: clock[0]), \
             patch("media_service.PinnedHttps", return_value=first) as connection:
            with self.assertRaisesRegex(ServiceError, "upstream_timeout"):
                fetch("https://r1.googlevideo.com/segment", 1024, media_redirects=2)
            connection.assert_called_once()

    def test_only_segment_delivery_opts_in_without_attributing_redirects_as_media(self):
        fetcher = MagicMock(side_effect=[Upstream(200, MIME_HLS, MASTER),
            Upstream(200, "audio/mp4", b"audio"), Upstream(200, "text/html", b"not media")])
        service = MediaService(lambda *args, **kwargs: {"masters": [MASTER_URL]}, fetcher)
        service.open(VIDEO, OWNER)
        self.assertNotIn("media_redirects", fetcher.call_args.kwargs)
        url = "https://r1.googlevideo.com/segment.m4a"
        response = service.segment_response(url, "m4a", None, history_delivery=True)
        fetcher.assert_called_with(url, MEDIA_LIMIT, byte_range=None, media_redirects=2)
        self.assertTrue(response.history_delivery)
        with self.assertRaisesRegex(ServiceError, "unsupported_media_type"):
            service.segment_response(url, "m4a", None, history_delivery=True)

    def test_media_redirect_budget_does_not_apply_to_manifests_or_sponsorblock(self):
        clients = [MagicMock() for _ in range(3)]
        for index, client in enumerate(clients):
            response = client.getresponse.return_value.__enter__.return_value
            response.status = 302
            response.headers.get_all.return_value = [f"https://r{index+2}.googlevideo.com/segment"]
        with patch("media_service.PinnedHttps", side_effect=clients) as connection:
            with self.assertRaises(ServiceError):
                fetch("https://r1.googlevideo.com/segment", 1024, media_redirects=2)
            self.assertEqual(connection.call_count, 3)
        for url, options in (("https://r1.googlevideo.com/master.m3u8", {}),
                             ("https://sponsor.ajay.app/api/skipSegments/abcd", {"sponsor": True, "media_redirects": 2})):
            with self.subTest(url=url), patch("media_service.PinnedHttps", return_value=clients[0]) as connection:
                with self.assertRaises(ServiceError):
                    fetch(url, 1024, **options)
                connection.assert_called_once()

    def test_cookie_parser_ignores_unrelated_malformed_fields(self):
        token = "a" * 64
        cookie = "onetube_media=" + token
        self.assertEqual(media_cookie(["broken; theme=; " + cookie + "; valueless"]), token)
        self.assertEqual(media_cookie(["other=1", cookie]), token)
        for headers in [[cookie, cookie], ["onetube_media; " + cookie], ["onetube_media=bogus"]]:
            self.assertIsNone(media_cookie(headers))

    def test_resolver_subprocess_disables_plugins_and_caps_timeout(self):
        with patch("media_service.subprocess.run") as run:
            run.return_value.returncode = 0
            run.return_value.stdout = json.dumps({"masters": [MASTER_URL]}).encode()
            self.assertEqual(resolve_video(VIDEO, timeout=80), {"masters": [MASTER_URL]})
            options = run.call_args.kwargs
            self.assertEqual(options["env"]["YTDLP_NO_PLUGINS"], "1")
            self.assertEqual(options["timeout"], 40)
            self.assertEqual(run.call_args.args[0][-1], VIDEO)

    def test_range_validation(self):
        for value in ["bytes=1-", "bytes=1-2", "bytes=-4"]:
            self.assertEqual(validate_range(value), value)
        for value in ["bytes=-", "bytes=-0", "bytes=3-2", "bytes=0-2,5-8", f"bytes=0-{MEDIA_LIMIT}", "bytes=1-2\n"]:
            with self.subTest(value=value), self.assertRaises(ServiceError):
                validate_range(value)
        self.assertEqual(validate_content_range("bytes 2-3/10", 2), "bytes 2-3/10")
        self.assertEqual(validate_content_range("bytes 8-9/10", 2, "bytes=-2"), "bytes 8-9/10")
        with self.assertRaises(ServiceError):
            validate_content_range("bytes 2-3/10", 2, "bytes=3-4")
        with self.assertRaises(ServiceError):
            validate_content_range("bytes 2-3/10", 2, "bytes=-2")
        for value in ["bytes 3-2/10", "bytes 2-3/3", "bytes 2-8/10", None]:
            with self.assertRaises(ServiceError):
                validate_content_range(value, 2)

    def test_profile_verification_and_pin(self):
        user = {"id": OWNER_ID}
        row = {"id": PROFILE_ID, "user_id": OWNER_ID, "profile_index": 1, "pin_enabled": False}
        self.assertEqual(validate_profile(user, [row], 1, PROFILE_ID), OWNER)
        for update in [
            {"id": OTHER[0]}, {"user_id": OTHER[0]}, {"profile_index": 2},
            {"pin_enabled": True}, {"pin_enabled": 0}, {"pinEnabled": True},
            {"profileIndex": 2},
        ]:
            with self.subTest(update=update), self.assertRaises(ServiceError):
                validate_profile(user, [row | update], 1, PROFILE_ID)
        with self.assertRaises(ServiceError):
            validate_profile(user, [row, row], 1, PROFILE_ID)
        with self.assertRaises(ServiceError):
            validate_profile(user, [{key: value for key, value in row.items() if key != "pin_enabled"}], 1, PROFILE_ID)


class ManifestTests(unittest.TestCase):
    def setUp(self):
        self.session = Session(VIDEO, OWNER, MASTER_URL, 1000)

    def test_master_preserves_audio_and_filters_unsupported_codecs(self):
        playlist = build_master(MASTER, MASTER_URL, self.session)
        self.assertEqual(playlist.count(b"#EXT-X-STREAM-INF:"), 2)
        self.assertIn(b'NAME="English, original"', playlist)
        self.assertIn(b'AUDIO="a1"', playlist)
        self.assertNotIn(b"googlevideo.com", playlist)
        self.assertNotIn(b"vp9", playlist)
        self.assertEqual(len(self.session.targets), 3)
        self.assertIn("https://r1.googlevideo.com/hls/audio/index.m3u8", [target.url for target in self.session.targets.values()])

    def test_master_drops_unapproved_optional_captions_but_preserves_playback(self):
        captions = b'#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="s1",NAME="English",URI="https://example.invalid/captions"\n'
        with_captions = MASTER.replace(b"#EXT-X-VERSION:6\n", b"#EXT-X-VERSION:6\n" + captions)
        with_captions = with_captions.replace(b'AUDIO="a1"\n', b'AUDIO="a1",SUBTITLES="s1"\n')
        result = build_master(with_captions, MASTER_URL, self.session)
        self.assertEqual(result.count(b"#EXT-X-STREAM-INF:"), 2)
        self.assertNotIn(b"SUBTITLES", result)
        self.assertNotIn(b"example.invalid", result)

    def test_manifest_rewrite_stable_and_session_scoped(self):
        first = rewrite_media(MEDIA, MASTER_URL, self.session)
        second = rewrite_media(MEDIA, MASTER_URL, self.session)
        self.assertEqual(first, second)
        self.assertEqual(first.count(self.session.key.encode()), 3)
        self.assertIn(b".m4s", first)
        self.assertIn(b".mp4", first)
        self.assertNotIn(b"googlevideo.com", first)
        self.assertNotIn(b"upstream description", first)
        other = Session(VIDEO, OWNER, MASTER_URL, 1000)
        different = rewrite_media(MEDIA, MASTER_URL, other)
        self.assertNotEqual(first, different)
        self.assertTrue(set(self.session.targets).isdisjoint(other.targets))

    def test_reject_external_or_unsupported_manifest_links(self):
        for line in [
            b"https://evil.example/segment",
            b"//127.0.0.1/path",
            b'#EXT-X-MAP:URI="https://127.0.0.1/secret"',
            b'#EXT-X-MAP:URI="init",URI=/rest/v1',
            b'#EXT-X-MAP:URI="init",X-ASSET-URI="/rest/v1"',
            b'#EXT-X-KEY:METHOD=AES-128,URI="key"',
            b'#EXT-X-DATERANGE:ID="test",X-ASSET-URI="https://evil.example/asset"',
            b'#EXT-X-DEFINE:NAME="a",VALUE="https://evil.example/"',
            b"#EXTINF:https://r1.googlevideo.com/signed,",
            b"{$secret}/segment.ts",
        ]:
            with self.subTest(line=line), self.assertRaises(ServiceError):
                rewrite_media(b"#EXTM3U\n" + line, MASTER_URL, self.session)

    def test_expiry_uses_signed_root_and_children(self):
        session = Session(VIDEO, OWNER, MASTER_URL + "?expire=2200", 1000)
        self.assertEqual(session.expires_at, 2200)
        session.handle(MASTER_URL, "https://r1.googlevideo.com/expire/1900/test", True)
        self.assertEqual(session.expires_at, 1900)

    def test_long_vod_across_nine_renditions_keeps_stable_handles(self):
        # 2,520 five-second segments = 3.5 hours. Long signed URLs produce
        # media playlists larger than the previous one-MiB limit.
        count = 2520
        signature = "x" * 500
        playlist = (
            "#EXTM3U\n#EXT-X-VERSION:6\n"
            + "".join(f"#EXTINF:5,\nsegment-{index}.ts?signature={signature}\n" for index in range(count))
            + "#EXT-X-ENDLIST\n"
        ).encode()
        self.assertGreater(len(playlist), MASTER_MANIFEST_LIMIT)
        budget = TargetBudget()
        session = Session(VIDEO, OWNER, MASTER_URL, 1000, budget)
        first = None
        for index in range(9):
            rewritten = rewrite_media(playlist, f"https://r1.googlevideo.com/rendition-{index}/index.m3u8", session)
            self.assertEqual(rewritten.count(b"#EXTINF:"), count)
            self.assertNotIn(b"signature", rewritten)
            if index == 0:
                first = rewritten
        self.assertEqual(len(session.targets), 9 * count)
        self.assertEqual(budget.used, session.target_bytes)
        self.assertEqual(
            rewrite_media(playlist, "https://r1.googlevideo.com/rendition-0/index.m3u8", session), first
        )
        self.assertEqual(len(session.targets), 9 * count)
        session.close()
        self.assertEqual(budget.used, 0)

    def test_manifest_limits_distinguish_master_and_media(self):
        with self.assertRaises(ServiceError):
            build_master(b"#EXTM3U\n" + b"#" * MASTER_MANIFEST_LIMIT, MASTER_URL, self.session)
        with self.assertRaises(ServiceError):
            rewrite_media(b"#EXTM3U\n" + b"#" * MEDIA_MANIFEST_LIMIT, MASTER_URL, self.session)
        with self.assertRaises(ServiceError):
            rewrite_media(b"#EXTM3U\n" + b"#x\n" * MEDIA_LINE_LIMIT, MASTER_URL, self.session)
        self.assertEqual(len(self.session.targets), 0)

    def test_target_count_and_memory_limits_and_global_release(self):
        with patch("media_service.TARGET_LIMIT", 1):
            self.session.handle(MASTER_URL, "one.ts", False)
            with self.assertRaises(ServiceError):
                self.session.handle(MASTER_URL, "two.ts", False)
        self.session.close()
        with patch("media_service.SESSION_TARGET_BYTES", 700):
            session = Session(VIDEO, OWNER, MASTER_URL, 1000)
            session.handle(MASTER_URL, "one.ts", False)
            with self.assertRaises(ServiceError):
                session.handle(MASTER_URL, "two.ts", False)
        budget = TargetBudget(limit=700)
        first = Session(VIDEO, OWNER, MASTER_URL, 1000, budget)
        second = Session(VIDEO, OTHER, MASTER_URL, 1000, budget)
        first.handle(MASTER_URL, "one.ts", False)
        with self.assertRaises(ServiceError) as error:
            second.handle(MASTER_URL, "two.ts", False)
        self.assertEqual(error.exception.status, 429)
        first.close()
        second.handle(MASTER_URL, "two.ts", False)
        second.close()
        second.close()
        self.assertEqual(budget.used, 0)


class MediaTests(unittest.TestCase):
    def setUp(self):
        self.now = 1000
        self.service = MediaService(resolver, fetcher, lambda: self.now)
        self.payload, self.session = self.service.open(VIDEO, OWNER)

    def test_media_cookie_range_and_cross_session(self):
        root = self.service.media(self.session.key, "master.m3u8", self.session.cookie)
        self.assertTrue(root.body.startswith(b"#EXTM3U"))
        for cookie in (None, "fake"):
            with self.assertRaises(ServiceError) as error:
                self.service.media(self.session.key, "master.m3u8", cookie)
            self.assertEqual(error.exception.status, 403)
        other = self.service.open(VIDEO, OTHER)[1]
        playlist_child = next(iter(self.session.targets))
        with self.assertRaises(ServiceError) as error:
            self.service.media(other.key, playlist_child, other.cookie)
        self.assertEqual(error.exception.status, 404)
        self.service.media(self.session.key, playlist_child, self.session.cookie)
        media_child = next(key for key, target in self.session.targets.items() if not target.playlist)
        fragment = self.service.media(self.session.key, media_child, self.session.cookie, "bytes=2-3")
        self.assertEqual((fragment.status, fragment.body, fragment.content_range), (206, b"23", "bytes 2-3/10"))

    def test_cast_receiver_capability_owner_rotation_and_expiry(self):
        with self.assertRaises(ServiceError):
            self.service.receiver_url(self.session.key, VIDEO, OTHER)
        first = self.service.receiver_url(self.session.key, VIDEO, OWNER)
        path = self.service.receiver_url(self.session.key, VIDEO, OWNER)
        key, secret, child = path.removeprefix(PREFIX + "/receiver/").split("/", 2)
        self.assertNotEqual(first, path)
        with self.assertRaises(ServiceError):
            self.service.receiver_media(key, first.split("/")[-2], child, None)
        root = self.service.receiver_media(key, secret, child, None)
        self.assertIn(path.rsplit("/", 1)[0].encode(), root.body)
        self.assertNotIn((PREFIX + "/session/").encode(), root.body)
        self.now += 301
        with self.assertRaises(ServiceError):
            self.service.receiver_media(key, secret, child, None)

    def test_cast_receiver_probes_ts_video_and_id3_packed_aac(self):
        plain = b"#EXTM3U\n#EXT-X-TARGETDURATION:5\n#EXTINF:5,\nfragment.ts\n#EXT-X-ENDLIST\n"
        packed = b"ID3\x04\x00\x00\x00\x00\x00\x01\x00\xff\xf1" + b"\x00"*300
        def transport_fetch(url, limit, **kwargs):
            if url == MASTER_URL:
                return Upstream(200, MIME_HLS, MASTER)
            if url.endswith("index.m3u8"):
                return Upstream(200, MIME_HLS, plain)
            return Upstream(200, "video/mp2t", packed if "/audio/" in url else (b"\x47"+b"\x00"*187)*3)
        service=MediaService(resolver,transport_fetch,lambda:self.now)
        _,session=service.open(VIDEO,OWNER)
        master_before=session.get_master()
        grant=service.receiver_grant(session.key,VIDEO,OWNER)
        self.assertEqual((grant["videoFormat"],grant["audioFormat"]),("mpeg2_ts","aac"))
        key,secret,child=grant["url"].removeprefix(PREFIX+"/receiver/").split("/",2)
        root=service.receiver_media(key,secret,child,None).body.decode()
        self.assertEqual(root.count("#EXT-X-STREAM-INF:"),1)
        self.assertIn("854x480",root)
        self.assertEqual(session.get_master(),master_before)
        audio_uri=next(line.split('URI="')[1].split('"')[0] for line in root.splitlines() if line.startswith("#EXT-X-MEDIA:"))
        audio=service.receiver_media(key,secret,audio_uri.rsplit("/",1)[-1],None).body.decode()
        fragment=next(line.rsplit("/",1)[-1] for line in audio.splitlines() if line and not line.startswith("#"))
        self.assertEqual(service.receiver_media(key,secret,fragment,None).content_type,"audio/aac")

    def test_cast_receiver_detects_fragmented_mp4(self):
        grant=self.service.receiver_grant(self.session.key,VIDEO,OWNER)
        self.assertEqual((grant["videoFormat"],grant["audioFormat"]),("fmp4","fmp4"))

    def test_detached_parent_keeps_only_exact_receiver_until_release(self):
        grant = self.service.receiver_grant(self.session.key, VIDEO, OWNER)["url"]
        key, secret, child = grant.removeprefix(PREFIX + "/receiver/").split("/", 2)
        with self.assertRaises(ServiceError):
            self.service.close(key, VIDEO, OTHER)
        self.service.close(key, VIDEO, OWNER)
        with self.assertRaises(ServiceError):
            self.service.media(key, "master.m3u8", self.session.cookie)
        self.assertEqual(self.service.receiver_media(key, secret, child, None).status, 200)
        with self.assertRaises(ServiceError):
            self.service.receiver_media(key, "f" * 64, child, None)
        with self.assertRaises(ServiceError):
            self.service.release_receiver_grant(grant.replace(secret, "f" * 64))
        self.service.release_receiver_grant(grant)
        self.assertNotIn(key, self.service.sessions)
        self.assertEqual(self.service.target_budget.used, 0)

    def test_detached_parent_expires_at_receiver_idle_and_parent_deadline(self):
        grant = self.service.receiver_grant(self.session.key, VIDEO, OWNER)["url"]
        key, secret, child = grant.removeprefix(PREFIX + "/receiver/").split("/", 2)
        self.service.close(key, VIDEO, OWNER)
        self.now += 119
        self.service.receiver_media(key, secret, child, None)
        self.now += 299
        self.assertEqual(self.service.receiver_media(key, secret, child, None).status, 200)
        self.now = self.session.expires_at
        with self.assertRaises(ServiceError):
            self.service.receiver_media(key, secret, child, None)
        self.assertNotIn(key, self.service.sessions)

    def test_detached_parent_initial_grant_expires_after_120_seconds(self):
        grant = self.service.receiver_grant(self.session.key, VIDEO, OWNER)["url"]
        key, secret, child = grant.removeprefix(PREFIX + "/receiver/").split("/", 2)
        self.service.close(key, VIDEO, OWNER)
        self.now += 120
        with self.assertRaises(ServiceError):
            self.service.receiver_media(key, secret, child, None)
        self.assertNotIn(key, self.service.sessions)

    def test_close_during_receiver_preparation_does_not_publish_grant(self):
        started, resume = threading.Event(), threading.Event()
        original = self.service.receiver_source
        def blocked(*args):
            started.set()
            self.assertTrue(resume.wait(5))
            return original(*args)
        self.service.receiver_source = blocked
        errors = []
        def grant():
            try:
                self.service.receiver_grant(self.session.key, VIDEO, OWNER)
            except ServiceError as error:
                errors.append(error)
        thread = threading.Thread(target=grant)
        thread.start()
        self.assertTrue(started.wait(5))
        self.service.close(self.session.key, VIDEO, OWNER)
        resume.set()
        thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(errors), 1)
        self.assertNotIn(self.session.key, self.service.sessions)

    def test_open_includes_only_valid_resolved_channel_id(self):
        self.assertNotIn("channelId", self.payload)
        channel_id = "UC" + "A" * 22
        self.service.resolver = lambda video, timeout: {
            "masters": [MASTER_URL], "channelId": channel_id,
        }
        payload, valid = self.service.open(VIDEO, OWNER)
        self.assertEqual(payload["channelId"], channel_id)
        self.service.close(valid.key, VIDEO, OWNER)
        for invalid in ("@channel", "https://invalid.example", 123, None):
            self.service.resolver = lambda video, timeout: {
                "masters": [MASTER_URL], "channelId": invalid,
            }
            payload, session = self.service.open(VIDEO, OWNER)
            self.assertNotIn("channelId", payload)
            self.service.close(session.key, VIDEO, OWNER)

    def test_expired_session_and_owner_close(self):
        self.assertEqual(self.payload["expiresAt"], (1000 + SESSION_TTL) * 1000)
        with self.assertRaises(ServiceError):
            self.service.close(self.session.key, VIDEO, OTHER)
        self.service.close(self.session.key, VIDEO, OWNER)
        self.assertEqual(self.service.target_budget.used, 0)
        with self.assertRaises(ServiceError) as error:
            self.service.media(self.session.key, "master.m3u8", self.session.cookie)
        self.assertEqual(error.exception.status, 410)
        _, session = self.service.open(VIDEO, OWNER)
        self.now += SESSION_TTL + 1
        with self.assertRaises(ServiceError) as error:
            self.service.media(session.key, "master.m3u8", session.cookie)
        self.assertEqual(error.exception.status, 410)
        self.assertEqual(self.service.target_budget.used, 0)

    def test_failed_new_resolver_keeps_previous_session(self):
        def unavailable(video, timeout=40):
            raise ServiceError(502, "no_browser_hls")
        self.service.resolver = unavailable
        with self.assertRaises(ServiceError):
            self.service.open(VIDEO, OWNER)
        root = self.service.media(self.session.key, "master.m3u8", self.session.cookie)
        self.assertEqual(root.status, 200)

    def test_session_quota_is_bound_to_verified_profile(self):
        for _ in range(PROFILE_SESSION_LIMIT - 1):
            self.service.open(VIDEO, OWNER)
        with self.assertRaises(ServiceError) as error:
            self.service.open(VIDEO, OWNER)
        self.assertEqual(error.exception.status, 429)
        self.assertEqual(self.service.open(VIDEO, OTHER)[1].owner, OTHER)

    def test_open_deadline_prevents_extra_upstream_attempts(self):
        monotonic = [0]
        def slow_resolver(video, timeout):
            self.assertEqual(timeout, 12)
            monotonic[0] = 13
            return {"masters": [MASTER_URL]}
        service = MediaService(slow_resolver, lambda *args, **kwargs: self.fail("expired deadline fetched upstream"))
        with patch("media_service.time.monotonic", side_effect=lambda: monotonic[0]):
            with self.assertRaises(ServiceError) as error:
                service.open(VIDEO, OWNER, deadline=12)
        self.assertEqual(error.exception.status, 504)

    def test_open_deadline_stops_retrying_masters(self):
        monotonic = [0]
        calls = []
        def two_masters(video, timeout):
            return {"masters": [MASTER_URL, "https://r2.googlevideo.com/master.m3u8"]}
        def slow_fetch(url, limit, **kwargs):
            calls.append(url)
            self.assertEqual(kwargs["deadline"], 12)
            monotonic[0] = 13
            raise ServiceError(502, "upstream_timeout")
        service = MediaService(two_masters, slow_fetch)
        with patch("media_service.time.monotonic", side_effect=lambda: monotonic[0]):
            with self.assertRaises(ServiceError) as error:
                service.open(VIDEO, OWNER, deadline=12)
        self.assertEqual(error.exception.status, 504)
        self.assertEqual(calls, [MASTER_URL])

    def test_rejected_root_releases_budget_before_trying_another(self):
        malformed = MASTER.replace(b'URI="audio/index.m3u8"', b'URI="audio/index.m3u8",URI=bad')
        second_url = "https://r2.googlevideo.com/another/master.m3u8"
        def two_masters(video, timeout=40):
            return {"masters": [MASTER_URL, second_url]}
        def get_master(url, limit, **kwargs):
            return Upstream(200, MIME_HLS, malformed if url == MASTER_URL else MASTER)
        service = MediaService(two_masters, get_master)
        _, session = service.open(VIDEO, OWNER)
        self.assertEqual(service.target_budget.used, session.target_bytes)
        service.close(session.key, VIDEO, OWNER)
        self.assertEqual(service.target_budget.used, 0)

    def test_sponsorblock_exact_match_and_cache(self):
        expected = [{"startMs": 2500, "endMs": 4000, "category": "sponsor"}]
        self.assertEqual(self.service.segments(VIDEO), expected)
        self.service.fetcher = lambda *args, **kwargs: self.fail("cache miss")
        self.assertEqual(self.service.segments(VIDEO), expected)
        self.assertEqual(parse_segments([{"videoID": VIDEO, "segments": [
            {"segment": [0, float("nan")], "category": "sponsor", "actionType": "skip"},
            {"segment": [True, 2], "category": "sponsor", "actionType": "skip"},
            {"segment": [0, 2], "category": "unknown", "actionType": "skip"},
        ]}], VIDEO), [])

    def test_sponsorblock_not_found_does_not_require_media_resolution(self):
        def forbidden_resolver(video, timeout=40):
            self.fail("SponsorBlock unexpectedly invoked the media resolver")
        service = MediaService(forbidden_resolver, lambda *args, **kwargs: Upstream(404, "", b""))
        self.assertEqual(service.segments(VIDEO), [])


class CompactVodTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.source_playlist = MEDIA
        self.service = MediaService(resolver, self.fetch)
        self.payload, self.session = self.service.open(VIDEO, OWNER)

    def fetch(self, url, limit, **kwargs):
        if url == MASTER_URL:
            return Upstream(200, MIME_HLS, MASTER)
        self.calls.append((url, kwargs.get("byte_range"), limit))
        if url.endswith("index.m3u8"):
            return Upstream(200, MIME_HLS, self.source_playlist)
        if kwargs.get("byte_range") == "bytes=2-3":
            return Upstream(206, "video/mp4", b"23", "bytes 2-3/10")
        return Upstream(200, "video/mp4", b"0123456789")

    def path_groups(self, child, relative):
        base = f"{PREFIX}/session/{self.session.key}/{child}"
        return COMPACT_SEGMENT_PATH.fullmatch(urljoin(base, relative)).groups()

    def test_44_hour_vod_three_renditions_uses_compact_exact_tables(self):
        # Approximately 44 hours at seven seconds per segment, with signed
        # URLs longer than 1,200 characters as observed in a public long VOD.
        count = 22664
        sig = "x" * 1200
        self.source_playlist = (
            "#EXTM3U\n#EXT-X-VERSION:6\n"
            + "".join(f"#EXTINF:7,\nsegment-{index}.ts?signature={sig}\n" for index in range(count))
            + "#EXT-X-ENDLIST\n"
        ).encode()
        self.assertGreater(len(self.source_playlist), MEDIA_MANIFEST_LIMIT)
        self.service.close(self.session.key, VIDEO, OWNER)
        self.service.resolver = lambda video, timeout: {"masters": [MASTER_URL], "durationMs": 158645000}
        _, self.session = self.service.open(VIDEO, OWNER)
        self.assertTrue(self.session.long_vod_hint)
        roots = list(self.session.targets.items())
        for child, target in roots:
            reply = self.service.media(self.session.key, child, self.session.cookie)
            self.assertEqual(self.calls[-1][2], LONG_VOD_MANIFEST_LIMIT)
            table = self.session.compact(child)
            self.assertEqual(table.count, count)
            self.assertLess(len(reply.body), MEDIA_MANIFEST_LIMIT)
            self.assertNotIn(b"signature", reply.body)
            expected = urljoin(target.url, f"segment-{count // 2}.ts?signature={sig}")
            self.assertEqual(table.lookup(count // 2), expected)
            paths = [line for line in reply.body.decode().splitlines() if line and not line.startswith("#")]
            for index in (0, count // 2, count - 1):
                before = len(self.calls)
                result = self.service.compact_segment(*self.path_groups(child, paths[index]), self.session.cookie, "bytes=2-3")
                self.assertEqual((result.status, result.body, result.content_range), (206, b"23", "bytes 2-3/10"))
                self.assertEqual(self.calls[before][0], table.lookup(index))
            before = len(self.calls)
            self.assertEqual(self.service.media(self.session.key, child, self.session.cookie).body, reply.body)
            self.assertEqual(len(self.calls), before)
        self.assertEqual(len(self.session.targets), len(roots))
        self.assertGreater(sum(table.count for table in self.session.compact_playlists.values()), 65536)
        self.assertLess(self.service.target_budget.used, 16 * 1024 * 1024)
        self.service.close(self.session.key, VIDEO, OWNER)
        self.assertEqual(self.service.target_budget.used, 0)

    def test_compact_cache_immutable_handles_cookie_and_revision(self):
        child = next(iter(self.session.targets))
        with patch("media_service.COMPACT_THRESHOLD_BYTES", 1):
            first = self.service.media(self.session.key, child, self.session.cookie)
            first_path = next(line for line in first.body.decode().splitlines() if line.startswith("segment/"))
            groups = self.path_groups(child, first_path)
            old_url = self.session.compact(child).lookup(0)
            self.source_playlist = MEDIA.replace(b"one.m4s", b"changed.m4s")
            self.assertEqual(self.service.media(self.session.key, child, self.session.cookie).body, first.body)
            self.assertEqual(self.session.compact(child).lookup(0), old_url)
            with self.assertRaises(ServiceError) as error:
                self.service.compact_segment(*groups, "fake")
            self.assertEqual(error.exception.status, 403)
            with self.assertRaises(ServiceError) as error:
                self.service.compact_segment(*groups[:3], "0" * 24, groups[4], self.session.cookie)
            self.assertEqual(error.exception.status, 404)
            other = self.service.open(VIDEO, OTHER)[1]
            other_child = next(iter(other.targets))
            self.service.media(other.key, other_child, other.cookie)
            self.assertNotEqual(other.compact(other_child).lookup(0), old_url)
            with self.assertRaises(ServiceError) as error:
                self.service.compact_segment(other.key, *groups[1:], other.cookie)
            self.assertEqual(error.exception.status, 404)

    def test_compact_byte_range_and_uri_attributes(self):
        child, target = next(iter(self.session.targets.items()))
        fixture = b"""#EXTM3U
#EXT-X-MAP:URI="init.mp4"
#EXTINF:5,
#EXT-X-BYTERANGE:4@0
whole.mp4
#EXTINF:5,
#EXT-X-BYTERANGE:4
whole.mp4
#EXT-X-ENDLIST
"""
        table = rewrite_compact_media(fixture, target.url, self.session, child)
        paths = [line for line in table.body.decode().splitlines() if line and not line.startswith("#")]
        self.assertEqual(paths[0], paths[1])
        self.assertEqual(table.count, 1)
        self.assertIn(b"#EXT-X-BYTERANGE:4\n", table.body)
        self.assertIn(b'#EXT-X-MAP:URI="' + PREFIX.encode(), table.body)
        initial = self.service.target_budget.used
        self.assertEqual(len(self.session.targets), 3)
        self.session.install_compact(child, table)
        self.assertEqual(len(self.session.targets), 4)
        self.assertGreater(self.service.target_budget.used, initial)

    def test_compact_rejects_overlimit_live_and_untrusted_urls(self):
        child, target = next(iter(self.session.targets.items()))
        self.source_playlist = b"#EXTM3U\n" + b"#" * MEDIA_MANIFEST_LIMIT
        with self.assertRaises(ServiceError):
            self.service.media(self.session.key, child, self.session.cookie)
        self.assertIsNone(self.session.compact(child))
        initial = self.service.target_budget.used
        for fixture in [
            b"#EXTM3U\n#EXTINF:5,\nhttps://127.0.0.1/private\n#EXT-X-ENDLIST\n",
            b"#EXTM3U\n#EXTINF:5,\nseg.ts\n",
        ]:
            with self.assertRaises(ServiceError):
                rewrite_compact_media(fixture, target.url, self.session, child)
        with patch("media_service.COMPACT_URL_LIMIT", 1):
            with self.assertRaises(ServiceError):
                rewrite_compact_media(MEDIA, target.url, self.session, child)
        with patch("media_service.COMPACT_BYTES_LIMIT", 100):
            with self.assertRaises(ServiceError):
                rewrite_compact_media(MEDIA, target.url, self.session, child)
        self.assertEqual(self.service.target_budget.used, initial)
        self.assertEqual(len(self.session.targets), 3)

    def test_short_and_live_playlists_bypass_long_semaphore_and_keep_eight_mib_limit(self):
        self.assertTrue(self.service.playlist_requests.acquire(blocking=False))
        self.assertTrue(self.service.playlist_requests.acquire(blocking=False))
        try:
            child = next(iter(self.session.targets))
            self.assertEqual(self.service.media(self.session.key, child, self.session.cookie).status, 200)
            self.assertEqual(self.calls[-1][2], MEDIA_MANIFEST_LIMIT)
            self.service.resolver = lambda video, timeout: {
                "masters": [MASTER_URL], "durationMs": 158645000, "isLive": True,
            }
            _, live = self.service.open(VIDEO, OTHER)
            self.assertFalse(live.long_vod_hint)
            child = next(iter(live.targets))
            self.assertEqual(self.service.media(live.key, child, live.cookie).status, 200)
            self.assertEqual(self.calls[-1][2], MEDIA_MANIFEST_LIMIT)
        finally:
            self.service.playlist_requests.release()
            self.service.playlist_requests.release()

    def test_unknown_duration_can_escalate_ordinary_overflow_under_long_limit(self):
        limits = []
        def fixture(url, limit, **kwargs):
            if url == MASTER_URL:
                return Upstream(200, MIME_HLS, MASTER)
            limits.append(limit)
            if limit == MEDIA_MANIFEST_LIMIT:
                raise ServiceError(502, "response_too_large")
            return Upstream(200, MIME_HLS, MEDIA)
        service = MediaService(lambda video, timeout: {"masters": [MASTER_URL]}, fixture)
        _, session = service.open(VIDEO, OWNER)
        child = next(iter(session.targets))
        with patch("media_service.COMPACT_THRESHOLD_BYTES", 1):
            self.assertEqual(service.media(session.key, child, session.cookie).status, 200)
        self.assertEqual(limits, [MEDIA_MANIFEST_LIMIT, LONG_VOD_MANIFEST_LIMIT])
        self.assertIsNotNone(session.compact(child))


class HttpTests(unittest.TestCase):
    def setUp(self):
        def verify(bearer, api_key, slot, profile_uuid):
            if (bearer, api_key, slot, profile_uuid) != ("Bearer fixture", "fixture", 1, PROFILE_ID):
                raise ServiceError(401, "sign_in_required")
            return OWNER
        self.server = BoundedServer(("127.0.0.1", 0), MediaService(resolver, fetcher, owner_verifier=verify))
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.conn = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        self.headers = {"Content-Type": "application/json", "Authorization": "Bearer fixture", "apikey": "fixture"}
        self.body = {"videoId": VIDEO, "guest": "guest1", "profile": 1, "profileUuid": PROFILE_ID}

    def tearDown(self):
        self.conn.close()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(5)

    def request(self, path, data=None, headers=None):
        self.conn.request("GET" if data is None else "POST", path,
                          None if data is None else json.dumps(data), headers or {})
        with self.conn.getresponse() as response:
            return response.status, response.getheaders(), response.read()

    def test_open_requires_auth_and_cookie(self):
        status, _, _ = self.request(PREFIX + "/open", self.body, {"Content-Type": "application/json"})
        self.assertEqual(status, 401)
        status, headers, body = self.request(PREFIX + "/open", self.body, self.headers)
        self.assertEqual(status, 200)
        url = json.loads(body)["url"]
        cookie = dict(headers)["Set-Cookie"]
        self.assertIn("HttpOnly; SameSite=Strict", cookie)
        self.assertIn("Path=" + url.removesuffix("master.m3u8"), cookie)
        self.assertEqual(self.request(url)[0], 403)
        cookie_pair = cookie.split(";")[0]
        self.assertEqual(self.request(url, headers={"Cookie": "malformed; " + cookie_pair + "; another"})[0], 200)
        self.assertEqual(self.request(url, headers={"Cookie": cookie_pair + "; " + cookie_pair})[0], 403)
        self.assertEqual(self.request(PREFIX + "/segments", self.body, self.headers)[0], 200)
        session_id = url.split("/")[-2]
        close_body = self.body | {"sessionId": session_id}
        self.assertEqual(self.request(PREFIX + "/close", close_body, self.headers)[0], 200)
        self.assertEqual(self.request(url, headers={"Cookie": cookie.split(";")[0]})[0], 410)

    def test_bad_requests_and_https_cookie(self):
        for body in [
            self.body | {"videoId": "https://evil.example/"},
            self.body | {"profile": True},
            self.body | {"profileUuid": "not-uuid"},
        ]:
            self.assertIn(self.request(PREFIX + "/open", body, self.headers)[0], (400, 403))
        self.assertEqual(self.request(PREFIX + "/open", self.body,
                                      self.headers | {"Sec-Fetch-Site": "cross-site"})[0], 403)
        self.assertEqual(self.request(PREFIX + "/open", self.body,
                                      self.headers | {"Origin": "http://lan.example"})[0], 403)
        status, headers, _ = self.request(PREFIX + "/open", self.body,
                                         self.headers | {"X-Forwarded-Proto": "https"})
        self.assertEqual(status, 200)
        self.assertTrue(dict(headers)["Set-Cookie"].endswith("; Secure"))


class HistoryProofTests(unittest.TestCase):
    KEY = "fixture-history-proof-service-key-" + "x" * 32
    FIXTURE = b"""#EXTM3U
#EXT-X-VERSION:6
#EXT-X-MAP:URI="init.mp4"
#EXTINF:5,
caption.vtt
#EXTINF:5,
one.m4s
#EXTINF:5,
two.m4s
#EXT-X-ENDLIST
"""

    def setUp(self):
        self.now = 1000
        def verify(bearer, api_key, slot, profile_uuid):
            if (bearer, api_key, slot, profile_uuid) != ("Bearer fixture", "fixture", 1, PROFILE_ID):
                raise ServiceError(401, "sign_in_required")
            return OWNER
        def media_fetch(url, limit, **kwargs):
            if url == MASTER_URL:
                return Upstream(200, MIME_HLS, MASTER)
            if url.endswith("index.m3u8"):
                return Upstream(200, MIME_HLS, self.FIXTURE)
            if url.endswith("caption.vtt"):
                return Upstream(200, "text/vtt", b"WEBVTT")
            return fetcher(url, limit, **kwargs)
        self.service = MediaService(
            resolver, media_fetch, lambda: self.now, verify, internal_key=self.KEY
        )
        self.server = BoundedServer(("127.0.0.1", 0), self.service)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.conn = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        self.auth = {"Content-Type": "application/json", "Authorization": "Bearer fixture", "apikey": "fixture"}
        self.media_body = {"videoId": VIDEO, "guest": "guest1", "profile": 1, "profileUuid": PROFILE_ID}
        self.proof_headers = {"Content-Type": "application/json", HISTORY_PROOF_HEADER: self.KEY}
        self.open()

    def tearDown(self):
        self.conn.close()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(5)

    def request(self, path, data=None, headers=None):
        self.conn.request("GET" if data is None else "POST", path,
                          None if data is None else json.dumps(data), headers or {})
        with self.conn.getresponse() as response:
            return response.status, response.getheaders(), response.read()

    def open(self):
        status, headers, body = self.request(PREFIX + "/open", self.media_body, self.auth)
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.root = payload["url"]
        self.cookie = dict(headers)["Set-Cookie"].split(";")[0]
        self.session_id = self.root.split("/")[-2]
        self.proof_body = {
            "userId": OWNER_ID, "profile": 1, "profileUuid": PROFILE_ID,
            "mediaSessionId": self.session_id, "videoId": VIDEO,
        }

    def proof(self, body=None, headers=None):
        return self.request(
            HISTORY_PROOF_PATH, self.proof_body if body is None else body,
            self.proof_headers if headers is None else headers,
        )

    def media_get(self, url, **headers):
        return self.request(url, headers={"Cookie": self.cookie, **headers})

    def playlist(self):
        status, _, body = self.media_get(self.root)
        self.assertEqual(status, 200)
        variant = next(line for line in body.decode().splitlines() if not line.startswith("#"))
        status, _, body = self.media_get(variant)
        self.assertEqual(status, 200)
        return variant, body.decode().splitlines()

    def segment_urls(self):
        variant, lines = self.playlist()
        return [
            urljoin(variant, line) for line in lines if line and not line.startswith("#")
        ]

    def test_proof_requires_internal_key_and_exact_scope_after_delivery(self):
        self.assertEqual(self.proof(headers={"Content-Type": "application/json"})[0], 404)
        self.assertEqual(self.proof(headers=self.proof_headers | {HISTORY_PROOF_HEADER: "x" * 64})[0], 404)
        self.assertEqual(self.proof(headers=self.proof_headers | {"Origin": "https://browser.invalid"})[0], 404)
        self.assertEqual(self.request(PREFIX + "/history-proof", self.proof_body, self.proof_headers)[0], 404)
        self.assertEqual(self.request(HISTORY_PROOF_PATH, headers=self.proof_headers)[0], 404)
        self.assertEqual(self.proof()[0], 404)

        variant, lines = self.playlist()
        self.assertEqual(self.proof()[0], 404)
        init = next(line.split('"')[1] for line in lines if line.startswith("#EXT-X-MAP:"))
        self.assertEqual(self.media_get(init)[0], 200)
        self.assertEqual(self.proof()[0], 404)
        segments = [urljoin(variant, line) for line in lines if line and not line.startswith("#")]
        self.assertEqual(self.media_get(segments[0])[0], 200)  # caption bytes
        self.assertEqual(self.proof()[0], 404)
        self.assertEqual(self.media_get(segments[1], Range="bytes=2-3")[0], 206)
        status, _, body = self.proof()
        self.assertEqual(status, 200)
        evidence = json.loads(body)
        self.assertEqual(evidence, self.proof_body | {
            "durationMs": 10000, "expiresAt": (1000 + SESSION_TTL) * 1000,
            "lastMediaDeliveryAt": 1000000, "active": True, "live": False,
        })
        for wrong in (
            {"userId": OTHER[0]}, {"profileUuid": OTHER[0]}, {"profile": 2},
            {"videoId": "01234567890"}, {"mediaSessionId": "0" * 32},
        ):
            self.assertEqual(self.proof(self.proof_body | wrong)[0], 404)
        self.now += 10
        self.assertEqual(self.media_get(segments[2])[0], 200)
        self.assertEqual(json.loads(self.proof()[2])["lastMediaDeliveryAt"], 1010000)

    def test_closed_stale_and_expired_proof_denied(self):
        self.assertEqual(self.media_get(self.segment_urls()[1])[0], 200)
        self.assertEqual(self.proof()[0], 200)
        self.now += 121
        self.assertEqual(self.media_get(self.root)[0], 200)
        self.assertEqual(self.proof()[0], 404)
        self.assertEqual(self.media_get(self.segment_urls()[1])[0], 200)
        self.assertEqual(self.proof()[0], 200)
        self.assertEqual(self.request(PREFIX + "/close", self.media_body | {"sessionId": self.session_id}, self.auth)[0], 200)
        self.assertEqual(self.proof()[0], 404)
        self.open()
        self.assertEqual(self.media_get(self.segment_urls()[1])[0], 200)
        self.now += SESSION_TTL + 1
        self.assertEqual(self.proof()[0], 404)

    def test_compact_44_hour_segment_delivery_and_duration(self):
        self.service.resolver = lambda video, timeout: {
            "masters": [MASTER_URL], "durationMs": 158645000, "isLive": False,
        }
        self.open()
        with patch("media_service.COMPACT_THRESHOLD_BYTES", 1):
            segments = self.segment_urls()
        self.assertIn("/segment/", segments[1])
        self.assertEqual(self.proof()[0], 404)
        self.assertEqual(self.media_get(segments[1])[0], 200)
        status, _, body = self.proof()
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["durationMs"], 158645000)

    def test_proof_disabled_or_unknown_duration_or_live_state(self):
        self.service.internal_key = None
        self.assertEqual(self.proof()[0], 404)
        self.service.internal_key = self.KEY
        for metadata in ({"isLive": False}, {"durationMs": 10000}):
            self.service.resolver = lambda video, timeout: {"masters": [MASTER_URL], **metadata}
            self.open()
            self.assertEqual(self.media_get(self.segment_urls()[1])[0], 200)
            self.assertEqual(self.proof()[0], 404)

    def test_failed_downstream_write_does_not_record_media(self):
        segment = self.segment_urls()[1]
        handler = Handler.__new__(Handler)
        handler.path = segment
        handler.headers = MagicMock()
        handler.headers.get_all.return_value = [self.cookie]
        handler.headers.get.return_value = None
        handler.server = self.server
        handler.reply = MagicMock(side_effect=BrokenPipeError())
        with self.assertRaises(BrokenPipeError):
            handler.get_media()
        self.assertEqual(self.proof()[0], 404)


class ResponseWriteTests(unittest.TestCase):
    def test_chunked_response_has_total_write_deadline(self):
        handler = Handler.__new__(Handler)
        handler.connection = MagicMock()
        handler.connection.gettimeout.return_value = 12
        handler.send_response = MagicMock()
        handler.send_header = MagicMock()
        handler.end_headers = MagicMock()
        handler.wfile = MagicMock()
        with patch("media_service.time.monotonic", side_effect=[0, 1, 16]):
            with self.assertRaises(TimeoutError):
                handler.reply(Upstream(200, "video/mp4", b"x" * 131073))
        self.assertEqual(handler.wfile.write.call_count, 1)
        self.assertEqual(handler.connection.settimeout.call_args.args, (12,))


class ChapterMetadataTest(unittest.TestCase):
    def test_isolated_resolver_imports_bundled_modules(self):
        script = Path(__file__).with_name("resolve.py")
        source = "import runpy,sys,types; sys.modules['yt_dlp']=types.ModuleType('yt_dlp'); runpy.run_path(" + repr(str(script)) + ",run_name='resolver_fixture')"
        completed = subprocess.run([sys.executable, "-I", "-c", source], capture_output=True, timeout=10)
        self.assertEqual(completed.returncode, 0, completed.stderr.decode(errors="replace"))

    def test_bounded_valid_chapters_and_missing_metadata(self):
        raw = [{"start_time": 0, "title": " Intro "}, {"start_time": 50, "title": "Next"},
               {"start_time": 50, "title": "Duplicate"}, {"start_time": float("nan"), "title": "Bad"},
               {"start_time": 100, "title": "At end"}, {"start_time": 70, "title": "x" * 201}]
        self.assertEqual(validated_chapters(raw, 100000, False), [
            {"start_time": 0, "title": "Intro"}, {"start_time": 50, "title": "Next"}])
        for duration, live in [(None, False), (100000, True), (100000, None)]:
            self.assertEqual(validated_chapters(raw, duration, live), [])
        self.assertEqual(len(validated_chapters([
            {"start_time": i, "title": str(i)} for i in range(200)], 200000, False)), 100)


class StoryboardTests(unittest.TestCase):
    def format(self):
        return {"format_note": "storyboard", "width": 160, "height": 90, "rows": 5, "columns": 5,
                "fps": .5, "fragments": [{"url": f"https://i.ytimg.com/sb/{VIDEO}/storyboard3_L2/M{i}.jpg?sqp=fixture&sigh=fixture"} for i in range(2)]}

    def test_descriptor_requires_exact_contiguous_session_video_and_query(self):
        fmt = self.format()
        data = descriptor(VIDEO, 100000, False, [fmt])
        self.assertIsNotNone(data)
        self.assertEqual(checked_descriptor(data, VIDEO, 100000, False), data)
        for bad in ("https://evil.invalid/sb/", "https://i.ytimg.com/sb/other/storyboard3_L2/M1.jpg?sqp=fixture&sigh=fixture",
                    f"https://i.ytimg.com/sb/{VIDEO}/storyboard3_L2/M2.jpg?sqp=fixture&sigh=fixture",
                    f"https://i.ytimg.com/sb/{VIDEO}/storyboard3_L2/M1.jpg?changed=1"):
            fmt = self.format()
            fmt["fragments"][1]["url"] = bad
            self.assertIsNone(descriptor(VIDEO, 100000, False, [fmt]))
        self.assertIsNone(descriptor(VIDEO, 100000, True, [self.format()]))

    def test_jpeg_header_limits(self):
        image = b"\xff\xd8\xff\xc0\x00\x0b\x08\x01\xc2\x03\x20\x01\x01\x11\x00\xff\xda\x00\x02\xff\xd9"
        self.assertEqual(jpeg_dimensions(image), (800, 450))
        self.assertIsNone(jpeg_dimensions(image[:-2]))
        self.assertIsNone(jpeg_dimensions(b"x" * (2 * 1024 * 1024 + 1)))
        webp = b"RIFF" + (22).to_bytes(4, "little") + b"WEBPVP8 " + (10).to_bytes(4, "little") + b"\x00\x00\x00\x9d\x01\x2a\x20\x03\xc2\x01"
        self.assertEqual(webp_dimensions(webp), (800, 450))
        self.assertIsNone(webp_dimensions(webp[:-1]))

    def test_sprite_cookie_no_touch_expiry_and_receiver_denial(self):
        now = [1000]
        fmt = self.format()
        data = descriptor(VIDEO, 100000, False, [fmt])
        image = b"\xff\xd8\xff\xc0\x00\x0b\x08\x01\xc2\x03\x20\x01\x01\x11\x00\xff\xda\x00\x02\xff\xd9"
        def image_fetch(url, limit, **kwargs):
            if kwargs.get("sprite"):
                self.assertEqual(limit, 2 * 1024 * 1024)
                return Upstream(200, "image/jpeg", image)
            return fetcher(url, limit, **kwargs)
        service = MediaService(lambda video, timeout: {"masters": [MASTER_URL], "durationMs": 100000,
            "isLive": False, "storyboard": data}, image_fetch, lambda: now[0])
        payload, session = service.open(VIDEO, OWNER)
        self.assertNotIn("query", payload["storyboard"])
        now[0] += 100
        self.assertEqual(service.sprite(session.key, "0", session.cookie).body, image)
        self.assertEqual(session.last_used, 1000)
        for index, cookie in [("2", session.cookie), ("0", "f" * 64)]:
            with self.assertRaises(ServiceError): service.sprite(session.key, index, cookie)
        grant = service.receiver_grant(session.key, VIDEO, OWNER)["url"]
        key, secret, _ = grant.removeprefix(PREFIX + "/receiver/").split("/", 2)
        idle, used = session.receiver_idle, session.last_used
        for child in ("sprite/0.jpg", "unknown.jpg"):
            with self.assertRaises(ServiceError): service.receiver_media(key, secret, child, None)
            self.assertEqual((session.receiver_idle, session.last_used), (idle, used))
        now[0] += 301
        with self.assertRaises(ServiceError): service.sprite(key, "0", session.cookie)


if __name__ == "__main__":
    unittest.main()
