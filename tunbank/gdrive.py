"""A small Google Drive client for backups and archives: resumable uploads, checksum verification, retries, quota. Standard library only (no Google SDK,
no extra dependency; blocking calls run in a worker thread).

Authorisation: an OAuth refresh token for a DEDICATED Google account (see docs/29_STORAGE_SETUP.md). The scope is `drive.file`, so the bot can
only see files and folders it created itself. Nothing here ever logs a token, a secret or a file's contents.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import time
from pathlib import Path

import http.client
import urllib.parse

from .credentials import register_secret

log = logging.getLogger("tunbank.gdrive")

TOKEN_URL = "https://oauth2.googleapis.com/token"
API = "https://www.googleapis.com/drive/v3"
UPLOAD = "https://www.googleapis.com/upload/drive/v3"
FOLDER = "application/vnd.google-apps.folder"
CHUNK = 8 * 1024 * 1024                    # a multiple of 256 KiB, as the resumable protocol requires
RETRY_STATUS = {429, 500, 502, 503, 504}


class DriveError(Exception):
    """Safe to show to administrators (never contains a token)."""


class DriveAuthError(DriveError):
    """The refresh token was revoked or expired: an administrator must authorise again. Retrying will not help."""


class DriveQuotaError(DriveError):
    """The Drive account is full. Retrying will not help."""


class DriveClient:
    def __init__(self, client_id: str, client_secret: str, refresh_token: str, *, token_url: str = TOKEN_URL, api: str = API, upload: str = UPLOAD,
                 sleep=asyncio.sleep, max_retries: int = 6, timeout: float = 120.0):
        self.client_id, self.client_secret, self.refresh_token = client_id, client_secret, refresh_token
        self.token_url, self.api, self.upload = token_url, api.rstrip("/"), upload.rstrip("/")
        self._sleep, self.max_retries, self.timeout = sleep, max_retries, timeout
        self._token, self._expires = "", 0.0
        self._folders: dict = {}
        for s in (client_secret, refresh_token):
            register_secret(s)

    @classmethod
    def from_env(cls, **kw) -> "DriveClient | None":
        e = os.environ
        if not (e.get("GDRIVE_CLIENT_ID") and e.get("GDRIVE_CLIENT_SECRET") and e.get("GDRIVE_REFRESH_TOKEN")):
            return None
        return cls(e["GDRIVE_CLIENT_ID"], e["GDRIVE_CLIENT_SECRET"], e["GDRIVE_REFRESH_TOKEN"], **kw)

    # ---------------------------------------------------------------- transport (blocking http.client, run in a thread)
    def _http(self, method: str, url: str, headers: dict | None = None, data: bytes | None = None, stream_to: Path | None = None):
        """One HTTP exchange. No redirects are followed (Drive's resumable protocol answers 308 itself). Returns (status, headers, body)."""
        u = urllib.parse.urlsplit(url)
        conn_cls = http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection
        conn = conn_cls(u.netloc, timeout=self.timeout)
        try:
            path = u.path + (f"?{u.query}" if u.query else "")
            conn.request(method, path, body=data, headers=headers or {})
            r = conn.getresponse()
            hdrs = {k.lower(): v for k, v in r.getheaders()}
            if stream_to is not None and r.status == 200:
                n = 0
                with open(stream_to, "wb") as f:
                    while True:
                        part = r.read(1024 * 1024)
                        if not part:
                            break
                        f.write(part)
                        n += len(part)
                return r.status, hdrs, str(n).encode()
            return r.status, hdrs, r.read()
        finally:
            conn.close()

    async def _send(self, *a, **kw):
        return await asyncio.to_thread(self._http, *a, **kw)

    @staticmethod
    def _json(body: bytes) -> dict:
        try:
            return json.loads(body.decode() or "{}")
        except ValueError:
            return {}

    async def _access_token(self, force: bool = False) -> str:
        if self._token and not force and time.monotonic() < self._expires - 60:
            return self._token
        form = urllib.parse.urlencode({"client_id": self.client_id, "client_secret": self.client_secret,
                                       "refresh_token": self.refresh_token, "grant_type": "refresh_token"}).encode()
        try:
            status, _, body = await self._send("POST", self.token_url, {"Content-Type": "application/x-www-form-urlencoded"}, form)
        except (OSError, http.client.HTTPException):
            raise DriveError("could not reach Google to refresh the access") from None
        data = self._json(body)
        if status == 400 and str(data.get("error")) == "invalid_grant":
            raise DriveAuthError("Google rejected the refresh token (revoked or expired). An administrator must authorise Drive again "
                                 "(scripts/gdrive_authorize.py). Backups are NOT reaching Drive until then.")
        if status != 200 or "access_token" not in data:
            raise DriveError(f"Google would not issue an access token (HTTP {status}, {str(data.get('error', ''))[:60]})")
        self._token = data["access_token"]
        self._expires = time.monotonic() + int(data.get("expires_in", 3600))
        register_secret(self._token)
        return self._token

    async def _backoff(self, attempt: int, retry_after: str | None = None):
        wait = min(2 ** attempt, 60) + random.random()
        if retry_after and retry_after.replace(".", "", 1).isdigit():
            wait = max(wait, min(float(retry_after), 120))
        await self._sleep(wait)

    async def _call(self, method: str, url: str, *, params: dict | None = None, json_body: dict | None = None, expect=(200,), headers: dict | None = None, raw=False):
        """One API call with retries on rate limits, server errors and connection trouble. Returns decoded JSON (or (status, headers, body) if raw)."""
        if params:
            url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
        data = json.dumps(json_body).encode() if json_body is not None else None
        refreshed = False
        for attempt in range(self.max_retries + 1):
            hdrs = {**(headers or {}), "Authorization": f"Bearer {await self._access_token()}"}
            if data is not None:
                hdrs["Content-Type"] = "application/json; charset=UTF-8"
            try:
                status, rh, body = await self._send(method, url, hdrs, data)
            except (OSError, http.client.HTTPException):
                if attempt >= self.max_retries:
                    raise DriveError(f"could not reach Google Drive after {attempt + 1} tries") from None
                await self._backoff(attempt)
                continue
            if status in expect:
                return (status, rh, body) if raw else self._json(body)
            if status == 401 and not refreshed:
                refreshed = True
                await self._access_token(force=True)
                continue
            reason = ""
            try:
                reason = self._json(body)["error"]["errors"][0]["reason"]
            except (KeyError, IndexError, TypeError):
                pass
            if reason == "storageQuotaExceeded":
                raise DriveQuotaError("the Google Drive account is full: free space or use another account")
            if status in RETRY_STATUS or (status == 403 and reason in ("rateLimitExceeded", "userRateLimitExceeded", "backendError")):
                if attempt >= self.max_retries:
                    raise DriveError(f"Google Drive kept refusing (HTTP {status}) after {attempt + 1} tries")
                await self._backoff(attempt, rh.get("retry-after"))
                continue
            raise DriveError(f"Google Drive returned HTTP {status} ({reason or 'no reason given'})")
        raise DriveError("Google Drive did not answer")

    # ---------------------------------------------------------------- folders and files
    @staticmethod
    def _q(s: str) -> str:
        return s.replace("\\", "\\\\").replace("'", "\\'")

    async def ensure_folder(self, parts: list, parent: str = "root") -> str:
        """Create (or find) folders like ["TUN Bank Records", "home", "backups", "2026", "11"] and return the last id."""
        for name in parts:
            key = (parent, name)
            if key in self._folders:
                parent = self._folders[key]
                continue
            q = f"name='{self._q(name)}' and '{parent}' in parents and mimeType='{FOLDER}' and trashed=false"
            found = await self._call("GET", f"{self.api}/files", params={"q": q, "fields": "files(id,name)", "spaces": "drive", "pageSize": 5})
            if found.get("files"):
                fid = found["files"][0]["id"]
            else:
                made = await self._call("POST", f"{self.api}/files", params={"fields": "id"}, json_body={"name": name, "mimeType": FOLDER, "parents": [parent]})
                fid = made["id"]
            self._folders[key] = fid
            parent = fid
        return parent

    async def find(self, name: str, parent: str) -> dict | None:
        q = f"name='{self._q(name)}' and '{parent}' in parents and trashed=false"
        r = await self._call("GET", f"{self.api}/files", params={"q": q, "fields": "files(id,name,size,md5Checksum,appProperties)", "pageSize": 5})
        return (r.get("files") or [None])[0]

    async def list_children(self, parent: str) -> list:
        out, token = [], None
        while True:
            params = {"q": f"'{parent}' in parents and trashed=false", "fields": "nextPageToken,files(id,name,size,mimeType,md5Checksum,appProperties,createdTime)", "pageSize": 200}
            if token:
                params["pageToken"] = token
            r = await self._call("GET", f"{self.api}/files", params=params)
            out += r.get("files", [])
            token = r.get("nextPageToken")
            if not token:
                return out

    async def upload_file(self, path: Path, name: str, parent: str, app_properties: dict | None = None) -> dict:
        """Resumable upload. A dropped connection or a 5xx continues from where Google got to; nothing is re-sent from the start."""
        total = path.stat().st_size
        meta = {"name": name, "parents": [parent], "appProperties": {k: str(v) for k, v in (app_properties or {}).items()}}
        _, headers, _ = await self._call("POST", f"{self.upload}/files", params={"uploadType": "resumable", "fields": "id,name,size,md5Checksum,appProperties"},
                                         json_body=meta, raw=True, headers={"X-Upload-Content-Length": str(total)})
        session_url = headers.get("location")
        if not session_url:
            raise DriveError("Google Drive did not open an upload session")
        sent, failures = 0, 0
        while True:
            with open(path, "rb") as f:
                f.seek(sent)
                block = f.read(CHUNK)
            rng = f"bytes {sent}-{sent + len(block) - 1}/{total}" if block else f"bytes */{total}"
            try:
                status, rh, body = await self._send("PUT", session_url, {"Content-Range": rng, "Authorization": f"Bearer {await self._access_token()}",
                                                                          "Content-Length": str(len(block))}, block)
                if status in (200, 201):
                    return self._json(body)
                if status == 308:
                    got = rh.get("range")
                    sent = int(got.split("-")[1]) + 1 if got else 0
                    failures = 0
                    continue
                if status in RETRY_STATUS or status == 401:
                    raise OSError(f"HTTP {status}")
                raise DriveError(f"Google Drive refused the upload (HTTP {status})")
            except (OSError, http.client.HTTPException):
                failures += 1
                if failures > self.max_retries:
                    raise DriveError("the upload kept failing; the next attempt starts again from a fresh session") from None
                await self._backoff(failures)
                sent = await self._resume_point(session_url, total)

    async def _resume_point(self, session_url: str, total: int) -> int:
        """Ask Google how many bytes of this upload it already has."""
        try:
            status, rh, _ = await self._send("PUT", session_url, {"Content-Range": f"bytes */{total}", "Authorization": f"Bearer {await self._access_token()}",
                                                                   "Content-Length": "0"}, b"")
            if status == 308:
                got = rh.get("range")
                return int(got.split("-")[1]) + 1 if got else 0
        except (OSError, http.client.HTTPException):
            pass
        return 0

    async def verify(self, file_id: str, size: int, md5: str) -> dict:
        """Ask Drive what it now holds and compare it with what we sent. Raises unless size and MD5 match exactly."""
        info = await self._call("GET", f"{self.api}/files/{file_id}", params={"fields": "id,name,size,md5Checksum,trashed"})
        if info.get("trashed"):
            raise DriveError("the uploaded file is in Drive's trash")
        if int(info.get("size", -1)) != size:
            raise DriveError(f"the uploaded file's size on Drive ({info.get('size')}) is not what was sent ({size})")
        if (info.get("md5Checksum") or "").lower() != md5.lower():
            raise DriveError("the uploaded file's checksum on Drive does not match what was sent")
        return info

    async def download(self, file_id: str, dest: Path) -> int:
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(dest.suffix + ".partial")
        for attempt in range(self.max_retries + 1):
            try:
                status, _, body = await self._send("GET", f"{self.api}/files/{file_id}?alt=media", {"Authorization": f"Bearer {await self._access_token()}"}, None, tmp)
                if status == 200:
                    os.replace(tmp, dest)
                    return int(body.decode())
                if status in RETRY_STATUS and attempt < self.max_retries:
                    await self._backoff(attempt)
                    continue
                raise DriveError(f"could not download from Drive (HTTP {status})")
            except (OSError, http.client.HTTPException):
                tmp.unlink(missing_ok=True)
                if attempt >= self.max_retries:
                    raise DriveError("the download was interrupted") from None
                await self._backoff(attempt)
        raise DriveError("the download did not finish")

    async def delete(self, file_id: str) -> None:
        await self._call("DELETE", f"{self.api}/files/{file_id}", expect=(200, 204), raw=True)

    async def quota(self) -> dict:
        """The Drive account's storage: limit (None = unlimited), used, and % used."""
        q = (await self._call("GET", f"{self.api}/about", params={"fields": "storageQuota"})).get("storageQuota", {})
        limit = int(q["limit"]) if q.get("limit") else None
        used = int(q.get("usage", 0))
        return {"limit": limit, "used": used, "pct": (100.0 * used / limit) if limit else None}
