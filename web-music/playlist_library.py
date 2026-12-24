"""Bounded Home playlist authority. JWTs are used only for the current RPC."""
import http.client
import json
import os
from pathlib import Path
import re

import media_service as media

MAX_REQUEST = 2 * 1024 * 1024
MAX_RESPONSE = 4 * 1024 * 1024
ACTIONS = frozenset(("read", "detail", "create", "rename", "delete", "save", "add",
                     "remove", "reorder", "edit", "like", "artist", "migrate", "retry", "access", "voice", "share-link"))
ERRORS = {
    "playlist_duplicate": 409, "playlist_conflict": 409, "playlist_busy": 409,
    "playlist_operation_conflict": 409, "playlist_alias_conflict": 409,
    "playlist_permission_denied": 403, "profile_unverified": 403,
    "playlist_entry_authorization_revoked": 403,
    "playlist_not_found": 404, "playlist_capacity": 422, "invalid_playlist_request": 400,
    "playlist_entry_not_ready": 409, "playlist_shared_unavailable": 503,
    "playlist_worker_unauthorized": 403, "playlist_worker_lease": 409,
}
TOKEN = re.compile("[a-f0-9]{64}")


def rpc(function, body, key, bearer=None):
    if (not isinstance(key, str) or not 1 <= len(key) <= 8192
            or any(not 33 <= ord(char) <= 126 for char in key)):
        raise media.ServiceError(401, "sign_in_required")
    headers = {"Content-Type": "application/json", "apikey": key, "Accept": "application/json"}
    if bearer is not None:
        if (not isinstance(bearer, str) or not bearer.startswith("Bearer ")
                or not 7 < len(bearer) <= 8192
                or any(not 32 <= ord(char) <= 126 for char in bearer)):
            raise media.ServiceError(401, "sign_in_required")
        headers["Authorization"] = bearer
    try:
        data = json.dumps(body, ensure_ascii=True, allow_nan=False).encode()
    except (ValueError, TypeError, OverflowError):
        raise media.ServiceError(400, "invalid_playlist_request") from None
    if len(data) > MAX_REQUEST:
        raise media.ServiceError(413, "body_too_large")
    conn = None
    try:
        conn = media.home_account_connection(15)
        conn.request("POST", "/rest/v1/rpc/" + function, data, headers)
        with conn.getresponse() as response:
            raw = response.read(MAX_RESPONSE + 1)
            if len(raw) > MAX_RESPONSE:
                raise ValueError()
            result = json.loads(raw)
            if response.status == 200:
                if isinstance(result, dict):
                    return result
                raise ValueError()
            if isinstance(result, dict) and result.get("message") in ERRORS:
                code = result["message"]
                raise media.ServiceError(ERRORS[code], code)
            if response.status in (401, 403):
                raise media.ServiceError(403 if response.status == 403 else 401,
                                         "playlist_permission_denied" if response.status == 403 else "sign_in_required")
            # Invalid argument/cast failures in the authoritative SQL parser.
            if isinstance(result, dict) and str(result.get("code")).startswith("22"):
                raise media.ServiceError(400, "invalid_playlist_request")
            raise media.ServiceError(503, "playlist_authority_unavailable")
    except (OSError, ValueError, http.client.HTTPException):
        raise media.ServiceError(503, "playlist_authority_unavailable") from None
    finally:
        if conn is not None:
            conn.close()


class PlaylistLibrary:
    def __init__(self, transport=rpc, provider_token=None):
        self.transport = transport
        self.provider_token = provider_token

    def _request(self, bearer, key, profile, profile_uuid, data, provider_token=None):
        payload = {"p_profile_index": profile, "p_profile_uuid": profile_uuid,
                   "p_request": data}
        if provider_token is not None:
            payload["p_provider_token"] = provider_token
        return self.transport("nuvio_music_library", payload, key, bearer)

    def _provider_token(self):
        if self.provider_token is not None:
            token = self.provider_token
        else:
            path = os.environ.get("MUSIC_PLAYLIST_WORKER_TOKEN_FILE")
            try:
                token = Path(path).read_text(encoding="ascii").strip() if path else ""
            except (OSError, UnicodeError):
                token = ""
        if not isinstance(token, str) or not TOKEN.fullmatch(token):
            raise media.ServiceError(503, "playlist_shared_unavailable")
        return token

    def request(self, bearer, key, profile, profile_uuid, data):
        # Internal playback resolution never returns media-server identifiers
        # through the browser library endpoint.
        if not isinstance(data.get("action"), str) or data["action"] not in ACTIONS:
            raise media.ServiceError(400, "invalid_playlist_request")
        return self._request(bearer, key, profile, profile_uuid,
                             {k: v for k, v in data.items() if k not in ("profile", "profileUuid")})

    def snapshot(self, bearer, key, profile, profile_uuid, list_id):
        return self._request(bearer, key, profile, profile_uuid,
                             {"action": "snapshot", "listId": list_id}, self._provider_token())

    def resolve(self, bearer, key, profile, profile_uuid, playlist_id, entry_id):
        return self.resolve_many(bearer, key, profile, profile_uuid,
                                 [{"listId": playlist_id, "entryId": entry_id}])[0]

    def resolve_many(self, bearer, key, profile, profile_uuid, entries):
        result = self._request(bearer, key, profile, profile_uuid,
                               {"action": "resolve-many", "entries": entries}, self._provider_token())
        if not isinstance(result.get("entries"), list) or len(result["entries"]) != len(entries):
            raise media.ServiceError(503, "playlist_authority_unavailable")
        return result["entries"]


class WorkerAuthority:
    """Dedicated revocable worker capability; never stores a browser session."""
    def __init__(self, api_key, token, transport=rpc):
        if not isinstance(token, str) or not TOKEN.fullmatch(token):
            raise ValueError("Invalid playlist worker capability")
        self.api_key, self.token, self.transport = api_key, token, transport

    def __call__(self, request):
        return self.transport("nuvio_music_worker",
                              {"p_token": self.token, "p_request": request}, self.api_key)
