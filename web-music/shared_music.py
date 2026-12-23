"""Private, scoped Emby audio storage and restartable playlist publication."""
from dataclasses import dataclass, field
import hashlib
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

import media_service as media
from cast_range import byte_range


MAX_ITEMS = 500
MAX_BYTES = 640 * 1024**2
ID = re.compile(r"[A-Za-z0-9-]{1,128}")


def fail(status, code):
    return media.ServiceError(status, code)


def identifier(value):
    if not isinstance(value, str) or not ID.fullmatch(value):
        raise fail(422, "shared_backend_identity_invalid")
    return value


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


@dataclass
class Audio:
    item: str
    bytes: int
    duration: float
    title: str
    artist: str
    path: str
    cancelled: threading.Event = field(default_factory=threading.Event)


class Emby:
    def __init__(self, base, token, user, library, server_folder, ingest_root):
        parsed = urllib.parse.urlsplit(base)
        if (parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password
                or parsed.query or parsed.fragment or parsed.path.rstrip("/") not in ("", "/emby")
                or not token or any(not 33 <= ord(char) <= 126 for char in token)):
            raise ValueError("Invalid shared media configuration")
        self.base = base.rstrip("/") + ("/emby" if not parsed.path.rstrip("/") else "")
        self.token = token
        self.user = identifier(user)
        self.library = identifier(library)
        self.server_folder = PurePosixPath(server_folder)
        self.root = Path(ingest_root).resolve(strict=True)
        if not self.server_folder.is_absolute() or ".." in self.server_folder.parts or not self.root.is_dir():
            raise ValueError("Invalid shared media folder")
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())

    @classmethod
    def configured(cls, env):
        if env.get("MUSIC_SHARED_ENABLED") != "1":
            return None
        return cls(env["MUSIC_SHARED_EMBY_URL"], Path(env["MUSIC_SHARED_EMBY_TOKEN_FILE"]).read_text(encoding="ascii").strip(),
                   env["MUSIC_SHARED_EMBY_USER"], env["MUSIC_SHARED_EMBY_LIBRARY"],
                   env["MUSIC_SHARED_EMBY_FOLDER"], env["MUSIC_SHARED_INGEST_ROOT"])

    def request(self, path, fields=None, method="GET", body=None, headers=None):
        url = self.base + path + ("?" + urllib.parse.urlencode(fields) if fields else "")
        request = urllib.request.Request(url, method=method, data=json.dumps(body).encode() if body is not None else None,
                                         headers={"X-Emby-Token": self.token, "Accept": "application/json",
                                                  **({"Content-Type": "application/json"} if body is not None else {}),
                                                  **(headers or {})})
        try:
            return self.opener.open(request, timeout=12)
        except urllib.error.HTTPError as error:
            error.close()
            if error.code in (401, 403):
                raise fail(error.code, "shared_backend_permission_denied") from None
            raise fail(error.code if error.code in (404, 416) else 503, "shared_backend_unavailable") from None
        except (OSError, ValueError):
            raise fail(503, "shared_backend_unavailable") from None

    def json(self, path, fields=None, method="GET", body=None):
        with self.request(path, fields, method, body) as response:
            raw = response.read(2 * 1024**2 + 1)
            try:
                if len(raw) > 2 * 1024**2:
                    raise ValueError()
                return json.loads(raw) if raw else None
            except (ValueError, TypeError):
                raise fail(503, "shared_backend_invalid_response") from None

    def items(self, **fields):
        # Always scope library queries to the configured Emby user. Never use
        # a client-provided URL or path to access media.
        data = self.json(f"/Users/{self.user}/Items", {"Recursive": "true", "Limit": MAX_ITEMS + 1, **fields})
        return self.result_items(data)

    @staticmethod
    def result_items(data):
        if (not isinstance(data, dict) or not isinstance(data.get("Items"), list)
                or len(data["Items"]) > MAX_ITEMS or data.get("TotalRecordCount", len(data["Items"])) != len(data["Items"])):
            raise fail(422, "shared_backend_list_limit")
        return data["Items"]

    def item(self, item_id):
        return self.json(f"/Users/{self.user}/Items/{identifier(item_id)}")

    def exact_audio(self, item_id, item=None):
        if item is None:
            matching = self.items(ParentId=self.library, IncludeItemTypes="Audio", Ids=item_id, Fields="Path,MediaSources")
            if len(matching) != 1:
                raise fail(422, "shared_audio_unavailable")
            item = matching[0]
        try:
            if item["Id"] != item_id or item["Type"] != "Audio":
                raise ValueError()
            path = PurePosixPath(item["Path"])
            if ".." in path.parts or not path.is_relative_to(self.server_folder):
                raise ValueError()
            file = self.root.joinpath(*path.relative_to(self.server_folder).parts)
            if file.suffix.lower() != ".m4a" or file.is_symlink() or not file.is_file() or not file.resolve().is_relative_to(self.root):
                raise ValueError()
            size = file.stat().st_size
            duration = item["RunTimeTicks"] / 10_000_000
            if not 0 < size <= MAX_BYTES or not math.isfinite(duration) or not 0 < duration <= 14400:
                raise ValueError()
            return Audio(item_id, size, duration, str(item.get("Name") or "Music")[:200],
                         ", ".join(item.get("Artists") or [])[:200], str(path))
        except (ValueError, TypeError, KeyError, OSError):
            raise fail(422, "shared_audio_unavailable") from None

    def exact_index(self, relative):
        path = str(self.server_folder / PurePosixPath(relative))
        # Emby 4.8.10 exposes a Path query parameter in its public Swagger.
        # Verify the returned path as well, including its exact case and scope.
        rows = self.items(ParentId=self.library, IncludeItemTypes="Audio", Fields="Path", Path=path)
        exact = [item for item in rows if item.get("Path") == path and item.get("Type") == "Audio"]
        if len(exact) > 1:
            raise fail(409, "shared_index_ambiguous")
        return self.exact_audio(identifier(exact[0]["Id"])) if exact else None

    def refresh(self):
        self.json(f"/Items/{self.library}/Refresh", {"Recursive": "true", "MetadataRefreshMode": "Default",
                                                     "ImageRefreshMode": "Default"}, "POST")

    def playlist(self, playlist_id):
        data = self.item(playlist_id)
        # Emby 4.8.10 omits MediaType on playlists, even when all of their
        # members are audio. The membership read verifies the actual type of
        # every item before an ordered audio playlist can be used.
        if (not isinstance(data, dict) or data.get("Id") != playlist_id or data.get("Type") != "Playlist"
                or data.get("MediaType") not in (None, "Audio")):
            raise fail(422, "shared_backend_identity_invalid")
        return data

    def members(self, playlist_id):
        self.playlist(playlist_id)
        data = self.json(f"/Playlists/{identifier(playlist_id)}/Items", {"UserId": self.user, "Limit": MAX_ITEMS + 1})
        rows = self.result_items(data)
        if any(not isinstance(row,dict) or row.get("Type") != "Audio" or row.get("MediaType") not in (None,"Audio") for row in rows):
            raise fail(422,"shared_backend_identity_invalid")
        members = [(identifier(row.get("PlaylistItemId")), identifier(row.get("Id"))) for row in rows]
        if len(set(entry for entry, _ in members)) != len(members):
            raise fail(409, "shared_backend_conflict")
        return members

    def create(self, logical_id):
        marker = "Nuvio " + str(uuid.UUID(logical_id))
        found = [item for item in self.items(IncludeItemTypes="Playlist", SearchTerm=marker)
                 if item.get("Name") == marker]
        if len(found) > 1:
            raise fail(409, "shared_backend_conflict")
        if found:
            playlist_id = identifier(found[0].get("Id"))
            self.playlist(playlist_id)
            return playlist_id
        result = self.json("/Playlists", {"Name": marker, "UserId": self.user, "MediaType": "Audio"}, "POST")
        return identifier(result.get("Id") if isinstance(result, dict) else None)

    def rename(self, playlist_id, name):
        item = self.playlist(playlist_id)
        if item.get("Name") != name:
            try:
                self.json(f"/Items/{playlist_id}", method="POST", body={**item, "Name": name})
            except media.ServiceError as error:
                if error.status != 403:
                    raise
                # Emby 4.8.10 permits the playlist owner to manage ordered
                # membership and delete its own playlist, while restricting
                # generic metadata updates. Home owns the displayed name;
                # retain the existing backend identity without admin access.
                self.playlist(playlist_id)
                return False
        if self.playlist(playlist_id).get("Name") != name:
            raise fail(503, "shared_playlist_update_failed")
        return True

    def delete(self, playlist_id):
        try:
            self.playlist(playlist_id)
        except media.ServiceError as error:
            if error.status == 404:
                return
            raise
        self.json(f"/Items/{playlist_id}", method="DELETE")
        try:
            self.playlist(playlist_id)
        except media.ServiceError as error:
            if error.status == 404:
                return
            raise
        raise fail(503, "shared_playlist_update_failed")

    def append(self, playlist_id, item):
        self.json(f"/Playlists/{identifier(playlist_id)}/Items", {"Ids": identifier(item), "UserId": self.user}, "POST")

    def remove(self, playlist_id, entry):
        self.json(f"/Playlists/{identifier(playlist_id)}/Items", {"EntryIds": identifier(entry), "UserId": self.user}, "DELETE")

    def move(self, playlist_id, entry, index):
        self.json(f"/Playlists/{identifier(playlist_id)}/Items/{identifier(entry)}/Move/{index}", {"UserId": self.user}, "POST")

    def open_audio(self, audio, range_header):
        start, end, partial = byte_range(range_header, audio.bytes)
        headers = {"Accept": "audio/mp4", "Accept-Encoding": "identity"}
        if partial:
            headers["Range"] = f"bytes={start}-{end}"
        response = self.request(f"/Audio/{audio.item}/stream", {"Static": "true"}, headers=headers)
        try:
            if (response.status != (206 if partial else 200)
                    or response.headers.get("Content-Type", "").split(";")[0] not in ("audio/mp4", "audio/m4a", "audio/x-m4a", "video/mp4", "application/octet-stream")
                    or int(response.headers["Content-Length"]) != end - start + 1
                    or partial and response.headers.get("Content-Range") != f"bytes {start}-{end}/{audio.bytes}"):
                raise ValueError()
        except (ValueError, KeyError, TypeError):
            response.close()
            raise fail(502, "shared_audio_range_invalid") from None
        return audio, response, start, end, partial, lambda _: None

    def resolved(self, rows):
        # The Home authorities authorize logical IDs. The backend must still
        # verify actual membership before opening any item.
        playlists = {}
        ids = []
        for row in rows:
            playlist = identifier(row.get("backendId"))
            if playlist not in playlists:
                playlists[playlist] = set(self.members(playlist))
            pair = (identifier(row.get("backendEntryId")), identifier(row.get("backendItemId")))
            if pair not in playlists[playlist]:
                raise fail(409, "shared_backend_conflict")
            ids.append(pair[1])
        loaded = {}
        unique = list(dict.fromkeys(ids))
        for index in range(0, len(unique), 50):
            batch = unique[index:index + 50]
            for item in self.items(ParentId=self.library, IncludeItemTypes="Audio", Ids=",".join(batch), Fields="Path,MediaSources"):
                item_id = item.get("Id")
                if item_id not in batch or item_id in loaded:
                    raise fail(503, "shared_backend_invalid_response")
                loaded[item_id] = self.exact_audio(item_id, item)
        if set(loaded) != set(unique):
            raise fail(422, "shared_audio_unavailable")
        return [loaded[item_id] for item_id in ids]


def digest_file(path):
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


class Ingest:
    def __init__(self, backend, download, local_accounts):
        self.backend, self.download, self.local_accounts = backend, download, local_accounts

    def prepare(self, owner, track, heartbeat):
        provider, source = track.get("provider"), track.get("id")
        if (provider not in ("youtube", "local") or not isinstance(source, str)
                or not (media.VIDEO_ID.fullmatch(source) if provider == "youtube" else re.fullmatch(r"[a-f0-9]{32}", source))
                or provider == "local" and owner[0] not in self.local_accounts):
            raise fail(403, "shared_source_not_permitted")
        root = self.backend.root
        destination = root / "Nuvio" / provider / source
        relative = (destination / "audio.m4a").relative_to(root).as_posix()
        audio = destination / "audio.m4a"
        manifest = destination / "identity.json"
        if destination.exists():
            try:
                saved = json.loads(manifest.read_text(encoding="utf-8"))
                if (destination.is_symlink() or not destination.resolve().is_relative_to(root) or audio.is_symlink() or manifest.is_symlink()
                        or saved != {"provider": provider, "id": source, "sha256": digest_file(audio)}):
                    raise ValueError()
            except (OSError, ValueError, KeyError):
                raise fail(409, "shared_file_conflict") from None
        else:
            heartbeat()
            if shutil.disk_usage(root).free < MAX_BYTES + 128 * 1024**2:
                raise fail(507, "shared_storage_full")
            job = self.download.start(owner, {"requestId": str(uuid.uuid4()), "provider": provider, "id": source,
                                              "kind": "music", "quality": "high", "purpose": "download"})
            try:
                next_check = time.monotonic()
                while job.state == "preparing":
                    if time.monotonic() >= next_check:
                        heartbeat()
                        self.download.status(owner, job.id)
                        next_check = time.monotonic() + 15
                    time.sleep(.5)
                if job.state != "ready":
                    raise fail(503 if job.retryable else 422, "shared_preparation_failed")
                for directory in (root / "Nuvio", destination.parent):
                    if not directory.exists():
                        directory.mkdir(mode=0o2750)
                        directory.chmod(0o2750)
                    if directory.is_symlink() or not directory.resolve().is_relative_to(root):
                        raise fail(409, "shared_file_conflict")
                if not destination.parent.resolve().is_relative_to(root):
                    raise fail(409, "shared_file_conflict")
                with tempfile.TemporaryDirectory(prefix=".nuvio-", dir=destination.parent) as temp:
                    folder = Path(temp) / "recording"
                    folder.mkdir(mode=0o2750)
                    folder.chmod(0o2750)
                    output = folder / "audio.m4a"
                    tags = []
                    for key, tag in (("title", "title"), ("artist", "artist"), ("album", "album"),
                                     ("albumArtist", "album_artist"), ("trackNumber", "track"),
                                     ("discNumber", "disc"), ("year", "date")):
                        value = track.get(key)
                        if isinstance(value, (str, int)) and "\x00" not in str(value):
                            tags.extend(["-metadata", f"{tag}={str(value)[:200]}"])
                    command = [self.download.ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-protocol_whitelist", "file",
                               "-i", str(job.file), "-map", "0:a:0", "-c:a", "copy", *tags, "-movflags", "+faststart", str(output)]
                    try:
                        subprocess.run(command, check=True, timeout=60, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    except (OSError, subprocess.SubprocessError):
                        raise fail(422, "shared_preparation_failed") from None
                    from music_service import run_probe, duration_of
                    probe = run_probe(output, self.download.ffprobe)
                    if (not 0 < output.stat().st_size <= MAX_BYTES or abs(duration_of(probe) - job.duration) > max(2, job.duration * .015)
                            or [row.get("codec_name") for row in probe["streams"]] != ["aac"]):
                        raise fail(422, "shared_preparation_failed")
                    identity = {"provider": provider, "id": source, "sha256": digest_file(output)}
                    output.chmod(0o640)
                    receipt = folder / "identity.json"
                    receipt.write_text(json.dumps(identity), encoding="utf-8")
                    receipt.chmod(0o600)
                    heartbeat()
                    folder.rename(destination)
            finally:
                self.download.release(owner, job.id)
        indexed = self.backend.exact_index(relative)
        if indexed:
            return indexed
        heartbeat()
        try:
            self.backend.refresh()
        except media.ServiceError as error:
            if error.status not in (401, 403):
                raise
            # A least-privilege playlist account may not start a scan. The
            # configured library's own indexer can still discover the file.
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            heartbeat()
            indexed = self.backend.exact_index(relative)
            if indexed:
                return indexed
            time.sleep(5)
        raise fail(503, "shared_index_pending")


class Worker:
    """Durable intent/checkpoint protocol. The Home lease is the mutation fence."""
    def __init__(self, backend, authority, ingest):
        self.backend, self.authority, self.ingest = backend, authority, ingest
        self.closed = threading.Event()

    def checkpoint(self, job, **fields):
        self.authority({"action": "checkpoint", "jobId": job["id"], "leaseId": job["leaseId"], **fields})
        job.update(fields)

    def members(self, job):
        return list(zip(job["expectedBackendEntryIds"], job["expectedBackendItems"], strict=True))

    def check_requester(self, job, row):
        # Job ownership authorizes the list operation. Each addition retains
        # its original requester independently of later coalesced edits.
        requester = row.get("requester")
        if (not isinstance(requester, list) or len(requester) != 2
                or type(row.get("requesterProfile")) is not int
                or not 1 <= row["requesterProfile"] <= 6):
            raise fail(422, "shared_job_invalid")
        owner = tuple(media.canonical_uuid(value) for value in requester)
        self.checkpoint(job, requesterEntryId=row["id"])
        return owner

    def cancel_append(self, job, old, actual, after):
        # A revoked author may have lost access during the remote mutation.
        # Compensate only the exact still-pending member, never its audio file.
        if actual != old:
            if not after(actual):
                raise fail(409, "shared_backend_conflict")
            self.checkpoint(job)
            self.backend.remove(job["backendId"], actual[-1][0])
            if self.backend.members(job["backendId"]) != old:
                raise fail(409, "shared_backend_conflict")
        self.checkpoint(job, intent=None)

    def apply_intent(self, job):
        intent = job["intent"]
        op = intent["op"]
        self.checkpoint(job)
        if op == "create":
            playlist = self.backend.create(job["listId"])
            if self.backend.members(playlist):
                raise fail(409, "shared_backend_conflict")
            self.checkpoint(job, backendId=playlist, intent=None)
            return
        playlist = job["backendId"]
        if op == "delete":
            self.backend.delete(playlist)
            self.checkpoint(job, intent=None)
            return
        old = self.members(job)
        actual = self.backend.members(playlist)
        if op == "rename":
            if actual != old:
                raise fail(409, "shared_backend_conflict")
            self.backend.rename(playlist, intent["name"])
            self.checkpoint(job, intent=None)
            return
        if op == "append":
            after = lambda rows: (len(rows) == len(old) + 1 and rows[:-1] == old and rows[-1][1] == intent["itemId"])
            try:
                self.checkpoint(job, requesterEntryId=intent["logicalEntryId"])
            except media.ServiceError as error:
                if error.code == "playlist_entry_authorization_revoked":
                    self.cancel_append(job, old, actual, after)
                raise
            mutate = lambda: self.backend.append(playlist, intent["itemId"])
        else:
            desired = [row for row in old if row[0] != intent["entryId"]]
            if len(desired) != len(old) - 1:
                raise fail(409, "shared_backend_conflict")
            if op == "move":
                desired.insert(intent["index"], next(row for row in old if row[0] == intent["entryId"]))
                mutate = lambda: self.backend.move(playlist, intent["entryId"], intent["index"])
            elif op == "remove":
                mutate = lambda: self.backend.remove(playlist, intent["entryId"])
            else:
                raise fail(422, "shared_job_invalid")
            after = lambda rows: rows == desired
        if actual == old:
            mutate()
            actual = self.backend.members(playlist)
        if not after(actual):
            raise fail(409, "shared_backend_conflict")
        fields = {"expectedBackendEntryIds": [row[0] for row in actual], "expectedBackendItems": [row[1] for row in actual], "intent": None}
        if op == "append":
            mapping = {"id": intent["logicalEntryId"], "backendEntryId": actual[-1][0], "backendItemId": actual[-1][1]}
            fields["entryMappings"] = [mapping]
            fields["requesterEntryId"] = mapping["id"]
            try:
                self.checkpoint(job, **fields)
            except media.ServiceError as error:
                if error.code == "playlist_entry_authorization_revoked":
                    self.cancel_append(job, old, actual, after)
                raise
            for row in job["entries"]:
                if row["id"] == mapping["id"]:
                    row.update(mapping)
        else:
            self.checkpoint(job, **fields)

    def mutate(self, job, **intent):
        self.checkpoint(job, intent=intent)
        self.apply_intent(job)

    def run_job(self, job):
        results = []
        try:
            if job.get("intent"):
                self.apply_intent(job)
            if job["action"] == "delete":
                if job.get("backendId"):
                    self.mutate(job, op="delete")
            else:
                if not job.get("backendId"):
                    self.mutate(job, op="create")
                if self.backend.members(job["backendId"]) != self.members(job):
                    raise fail(409, "shared_backend_conflict")
                self.mutate(job, op="rename", name=job["name"])
                desired = {row.get("backendEntryId") for row in job["entries"]}
                for entry, _ in self.members(job):
                    if entry not in desired:
                        self.mutate(job, op="remove", entryId=entry)
                position = 0
                for row in job["entries"]:
                    entry = row.get("backendEntryId")
                    if entry is not None and row.get("state") != "ready":
                        # A crash may have removed a revoked pending member
                        # before its mapping was cleared. Resume that cleanup.
                        if (entry, row.get("backendItemId")) not in self.members(job):
                            self.checkpoint(job, entryUnmappings=[row["id"]])
                            row.pop("backendEntryId", None)
                            row.pop("backendItemId", None)
                            entry = None
                        else:
                            try:
                                self.check_requester(job, row)
                            except media.ServiceError as error:
                                if error.code != "playlist_entry_authorization_revoked":
                                    raise
                                self.mutate(job, op="remove", entryId=entry)
                                self.checkpoint(job, entryUnmappings=[row["id"]])
                                row.pop("backendEntryId", None)
                                row.pop("backendItemId", None)
                                results.append({"id":row["id"],"state":"failed","error":error.code})
                                continue
                    if entry is None:
                        try:
                            requester = self.check_requester(job, row)
                            audio = self.ingest.prepare(requester, row["track"],
                                                        lambda: self.check_requester(job, row))
                        except media.ServiceError as error:
                            results.append({"id": row["id"], "state": "failed", "error": error.code})
                            continue
                        try:
                            self.mutate(job, op="append", itemId=audio.item, logicalEntryId=row["id"])
                        except media.ServiceError as error:
                            if error.code != "playlist_entry_authorization_revoked":
                                raise
                            results.append({"id": row["id"], "state": "failed", "error": error.code})
                            continue
                    entry = row["backendEntryId"]
                    members = self.members(job)
                    current = next((i for i, pair in enumerate(members) if pair == (entry, row["backendItemId"])), None)
                    if current is None:
                        raise fail(409, "shared_backend_conflict")
                    if current != position:
                        self.mutate(job, op="move", entryId=entry, index=position)
                    results.append({"id": row["id"], "state": "ready", "backendEntryId": entry, "backendItemId": row["backendItemId"]})
                    position += 1
                self.checkpoint(job)
                if self.backend.members(job["backendId"]) != self.members(job):
                    raise fail(409, "shared_backend_conflict")
            self.authority({"action": "commit", "jobId": job["id"], "leaseId": job["leaseId"],
                            "backendId": job.get("backendId"), "entries": results})
        except media.ServiceError as error:
            # A final requester revocation can race the last backend
            # checkpoint. Do not publish any uncommitted mappings in that
            # transaction; the failed job retains them for safe cleanup.
            failed_results = [] if error.code == "playlist_entry_authorization_revoked" else results
            self.authority({"action": "commit", "jobId": job["id"], "leaseId": job["leaseId"],
                            "backendId": job.get("backendId"), "entries": failed_results, "error": error.code})

    def run(self):
        while not self.closed.is_set():
            try:
                result = self.authority({"action": "claim"})
                if result.get("job"):
                    self.run_job(result["job"])
                    continue
            except Exception:
                # Backend URLs, file paths, access tokens and catalog metadata
                # may occur in exceptions. Only a fixed message reaches logs.
                print("Shared music worker waiting", flush=True)
            self.closed.wait(5)
