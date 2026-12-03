"""Optional offsite evidence backups to a user's existing Microsoft OneDrive folder.

The *active* SQLite databases stay on Render's disk. Only consistent SQLite
snapshots and a checksum manifest are copied to OneDrive. Never upload
control.json, trading plans, credentials, SIM tokens, or live execution state.
Never restore broker/execution state automatically.
"""
from __future__ import annotations

import gzip
import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import time
from contextlib import ExitStack, closing
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, urlparse

import requests

GRAPH = "https://graph.microsoft.com/v1.0"
AUTH_BASE = "https://login.microsoftonline.com"
SCOPE = "offline_access Files.ReadWrite User.Read"
REDIRECT_URI = "https://trading-remote.onrender.com/onedrive/oauth/callback"
# Weekly consistent disk snapshots. Compressed evidence is uploaded in
# bounded Microsoft Graph chunks; no large HTTP request is built in RAM.
MAX_DB_BYTES = 1024 * 1024 * 1024
MAX_UPLOAD_BYTES = 1024 * 1024 * 1024
INTERVAL_SEC = 7 * 86400
FAILED_ATTEMPT_RETRY_SEC = 6 * 3600
IO_CHUNK_BYTES = 256 * 1024
SIMPLE_UPLOAD_BYTES = 4 * 1024 * 1024
GRAPH_CHUNK_BYTES = 16 * 327680



class OneDriveBackupError(Exception):
    """Error codes only; never include an HTTP response body or token."""


def _read_json(path):
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


class OneDriveBackup:
    def __init__(self, state_dir, session=None):
        self.state = Path(state_dir)
        self.app_config_path = self.state / ".onedrive_graph_app.json"
        # An owner-provisioned confidential Entra app is stored only on the
        # private persistent Render volume, never in GitHub or a web response.
        local_config = _read_json(self.app_config_path)
        self.client_id = os.getenv("ONEDRIVE_CLIENT_ID", "").strip() or str(local_config.get("client_id") or "").strip()
        self.client_secret = os.getenv("ONEDRIVE_CLIENT_SECRET", "").strip() or str(local_config.get("client_secret") or "")
        self.tenant = (os.getenv("ONEDRIVE_TENANT", "").strip() or str(local_config.get("tenant") or "organizations").strip())
        self.folder = os.getenv("ONEDRIVE_FOLDER", "AI/TR bots/Lagring/Backups").strip("/")
        self.expected_email = os.getenv("ONEDRIVE_EXPECTED_EMAIL", "").strip().lower()
        self.token_path = self.state / "onedrive_tokens.json"
        self.health_path = self.state / "onedrive_backup_health.json"
        self.session = session if session is not None else requests.Session()
        self.lock = threading.RLock()
        self.backup_lock = threading.Lock()
        self.stop = threading.Event()
        self.wake = threading.Event()
        self._thread = None
        self.health_data = _read_json(self.health_path)
        if not re.fullmatch(r"organizations|[0-9a-fA-F-]{36}", self.tenant):
            self.tenant = "organizations"

    def configured(self):
        return bool(self.client_id and self.client_secret)

    def configure_app(self, client_id, client_secret, tenant="organizations"):
        """One-time setup of the owner's Microsoft Entra confidential app.

        The browser talks directly to the authenticated trading dashboard.
        These values are never returned to the browser after submission.
        """
        if os.getenv("ALPACA_PAPER", "true").lower() not in ("true", "1", "yes", "on"):
            raise OneDriveBackupError("PAPER_ONLY_REQUIRED")
        if os.getenv("ONEDRIVE_CLIENT_ID", "").strip() or os.getenv("ONEDRIVE_CLIENT_SECRET", "").strip():
            raise OneDriveBackupError("RENDER_ENV_OVERRIDES_SETUP")
        if self.connected():
            raise OneDriveBackupError("ALREADY_CONNECTED")
        if not isinstance(client_id, str) or not re.fullmatch(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", client_id.strip()):
            raise OneDriveBackupError("CLIENT_ID_INVALID")
        if not isinstance(client_secret, str) or not (12 <= len(client_secret) <= 512) or any(ord(c) < 32 for c in client_secret):
            raise OneDriveBackupError("CLIENT_SECRET_INVALID")
        if not isinstance(tenant, str) or not re.fullmatch(r"organizations|[0-9a-fA-F-]{36}", tenant.strip()):
            raise OneDriveBackupError("TENANT_INVALID")
        with self.lock:
            config = {"client_id": client_id.strip(), "client_secret": client_secret, "tenant": tenant.strip()}
            self.state.mkdir(parents=True, exist_ok=True)
            temporary = None
            try:
                fd, tmp = tempfile.mkstemp(dir=self.state, prefix=".onedrive-graph-app-")
                temporary = Path(tmp)
                os.fchmod(fd, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    json.dump(config, stream)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, self.app_config_path)
                os.chmod(self.app_config_path, 0o600)
            except OSError as exc:
                raise OneDriveBackupError("APP_CONFIG_STORAGE_ERROR") from exc
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
            self.client_id = config["client_id"]
            self.client_secret = config["client_secret"]
            self.tenant = config["tenant"]
            self.health_data["last_error"] = ""
            self._save_health()
            self.wake.set()

    def connected(self):
        return bool(_read_json(self.token_path).get("refresh_token"))

    def status(self):
        return {
            "configured": self.configured(),
            "connected": self.connected(),
            "destination": self.folder,
            "last_success_utc": self.health_data.get("last_success_utc"),
            "last_attempt_utc": self.health_data.get("last_attempt_utc"),
            "retry_after_failure_sec": FAILED_ATTEMPT_RETRY_SEC,
            "last_error": self.health_data.get("last_error", ""),
            "deferred_reason": self.health_data.get("deferred_reason", ""),
            "files_verified": self.health_data.get("files_verified", 0),
            "local_snapshots_pruned": self.health_data.get("local_snapshots_pruned", 0),
            "archives_offloaded": self.health_data.get("archives_offloaded", 0),
            "archive_last_success_utc": self.health_data.get("archive_last_success_utc"),
            "interval_sec": INTERVAL_SEC,
        }

    def _save_health(self):
        # A full Render disk must not crash the trading service.
        try:
            self.state.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=self.state,
                                             prefix=".onedrive-health-", delete=False) as tmp:
                temporary = Path(tmp.name)
                json.dump(self.health_data, tmp)
            os.replace(temporary, self.health_path)
        except OSError:
            pass  # The in-memory status remains available in this process.

    def _store_refresh_token(self, refresh_token):
        if not isinstance(refresh_token, str) or len(refresh_token) < 20:
            raise OneDriveBackupError("TOKEN_MISSING")
        self.state.mkdir(parents=True, exist_ok=True)
        temporary = None
        try:
            fd, tmp = tempfile.mkstemp(dir=self.state, prefix=".onedrive-token-")
            temporary = Path(tmp)
            os.chmod(tmp, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump({"refresh_token": refresh_token}, stream)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp, self.token_path)
            os.chmod(self.token_path, 0o600)
        except OSError as exc:
            raise OneDriveBackupError("TOKEN_STORAGE_ERROR") from exc
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def _token_endpoint(self):
        return f"{AUTH_BASE}/{self.tenant}/oauth2/v2.0/token"

    def _token_request(self, payload):
        if not self.configured():
            raise OneDriveBackupError("APP_CONFIGURATION_MISSING")
        try:
            response = self.session.post(
                self._token_endpoint(),
                data={"client_id": self.client_id, "client_secret": self.client_secret,
                      "scope": SCOPE, **payload},
                timeout=(5, 30),
            )
        except requests.RequestException as exc:
            raise OneDriveBackupError("TOKEN_NETWORK_ERROR") from exc
        if response.status_code != 200:
            raise OneDriveBackupError(f"TOKEN_HTTP_{response.status_code}")
        try:
            data = response.json()
        except ValueError as exc:
            raise OneDriveBackupError("TOKEN_RESPONSE_INVALID") from exc
        if not isinstance(data, dict) or not data.get("access_token"):
            raise OneDriveBackupError("ACCESS_TOKEN_MISSING")
        return data

    def complete_login(self, code, verifier):
        """Complete an authorization-code + PKCE flow after state/cookie checks."""
        with self.lock:
            data = self._token_request({
                "grant_type": "authorization_code", "code": code,
                "redirect_uri": REDIRECT_URI, "code_verifier": verifier,
            })
            refresh = data.get("refresh_token")
            access = data["access_token"]
            self._verify_user_and_folder(access)
            self._store_refresh_token(refresh)
            self.health_data.update(last_error="", connected_utc=datetime.now(timezone.utc).isoformat())
            self._save_health()
            self.wake.set()

    def _access_token(self):
        with self.lock:
            refresh = _read_json(self.token_path).get("refresh_token")
            if not refresh:
                raise OneDriveBackupError("NOT_CONNECTED")
            data = self._token_request({"grant_type": "refresh_token", "refresh_token": refresh})
            replacement = data.get("refresh_token")
            if replacement and replacement != refresh:
                # Commit rotated refresh token before beginning any remote writes.
                self._store_refresh_token(replacement)
            return data["access_token"]

    def _graph(self, method, path, token, **kwargs):
        url = GRAPH + path
        headers = {"Authorization": "Bearer " + token, **kwargs.pop("headers", {})}
        body = kwargs.get("data")
        body_position = None
        if hasattr(body, "read"):
            try:
                body_position = body.tell()
                body.seek(body_position)
            except (AttributeError, OSError, ValueError) as exc:
                raise OneDriveBackupError("GRAPH_BODY_NOT_REWINDABLE") from exc
        for attempt in range(3):
            if body_position is not None:
                try:
                    body.seek(body_position)
                except (OSError, ValueError) as exc:
                    raise OneDriveBackupError("GRAPH_BODY_NOT_REWINDABLE") from exc
            try:
                response = self.session.request(method, url, headers=headers,
                                                timeout=(8, 120), **kwargs)
            except requests.RequestException as exc:
                if attempt < 2:
                    time.sleep(2 * (attempt + 1))
                    continue
                raise OneDriveBackupError("GRAPH_NETWORK_ERROR") from exc
            if response.status_code in (429, 500, 502, 503, 504) and attempt < 2:
                retry = response.headers.get("Retry-After", "")
                delay = int(retry) if retry.isdigit() else 2 * (attempt + 1)
                response.close()
                time.sleep(min(max(delay, 1), 15))
                continue
            if not 200 <= response.status_code < 300:
                status = response.status_code
                response.close()
                raise OneDriveBackupError(f"GRAPH_HTTP_{status}")
            return response
        raise OneDriveBackupError("GRAPH_RETRIES_EXHAUSTED")

    def _json_graph(self, method, path, token, **kwargs):
        response = self._graph(method, path, token, **kwargs)
        try:
            result = response.json()
        except ValueError as exc:
            raise OneDriveBackupError("GRAPH_JSON_ERROR") from exc
        finally:
            response.close()
        if not isinstance(result, dict):
            raise OneDriveBackupError("GRAPH_RESPONSE_INVALID")
        return result

    def _verify_user_and_folder(self, access):
        profile = self._json_graph("GET", "/me?$select=mail,userPrincipalName", access)
        if self.expected_email:
            emails = {str(profile.get(field) or "").lower()
                      for field in ("mail", "userPrincipalName")}
            if self.expected_email not in emails:
                raise OneDriveBackupError("WRONG_ONEDRIVE_ACCOUNT")
        remote = self._json_graph("GET", "/me/drive/root:/" + quote(self.folder, safe="/"), access)
        if not isinstance(remote.get("folder"), dict) or not remote.get("id"):
            raise OneDriveBackupError("DESTINATION_NOT_FOLDER")
        return remote["id"]

    @staticmethod
    def _snapshot_db(path, destination):
        """Create one consistent, compressed disk snapshot using fixed buffers.

        Return raw SHA-256, compressed SHA-256 and compressed byte count. The
        caller owns the compressed file; every temporary raw copy is removed.
        """
        path, destination = Path(path), Path(destination)
        if not path.is_file():
            raise OneDriveBackupError("DATABASE_MISSING")
        if path.stat().st_size > MAX_DB_BYTES:
            raise OneDriveBackupError("DATABASE_TOO_LARGE")
        if destination.exists():
            raise OneDriveBackupError("SNAPSHOT_DESTINATION_EXISTS")
        created = False
        try:
            # Keep room for both the raw SQLite copy and worst-case gzip output,
            # plus filesystem reserve. Neither file belongs to the live DB.
            free = shutil.disk_usage(destination.parent).free
            working_limit = min(MAX_DB_BYTES, max(0, (free - 33 * 1024 * 1024) // 2))
            if path.stat().st_size > working_limit:
                raise OneDriveBackupError("SNAPSHOT_WORKING_SPACE")
            with tempfile.TemporaryDirectory(prefix="onedrive-sqlite-", dir=destination.parent) as temporary:
                copied = Path(temporary) / "snapshot.sqlite"
                started = time.monotonic()
                with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=15)) as src, closing(sqlite3.connect(copied)) as target:
                    for connection in (src, target):
                        connection.execute("PRAGMA cache_size=-1024")
                        connection.execute("PRAGMA temp_store=FILE")
                        connection.execute("PRAGMA mmap_size=0")
                    page_size = src.execute("PRAGMA page_size").fetchone()[0]
                    total_pages = src.execute("PRAGMA page_count").fetchone()[0]
                    if total_pages * page_size > MAX_DB_BYTES:
                        raise OneDriveBackupError("DATABASE_TOO_LARGE")
                    if total_pages * page_size > working_limit:
                        raise OneDriveBackupError("SNAPSHOT_WORKING_SPACE")
                    target.execute("PRAGMA page_size=" + str(page_size))
                    target.execute("PRAGMA journal_mode=DELETE")
                    target.execute("PRAGMA max_page_count=" + str(max(1, working_limit // page_size)))
                    def progress(_status, _remaining, total):
                        if total * page_size > MAX_DB_BYTES:
                            raise OneDriveBackupError("DATABASE_TOO_LARGE")
                        if total * page_size > working_limit or time.monotonic() - started > 120:
                            raise OneDriveBackupError("SNAPSHOT_LIMIT")
                    src.backup(target, pages=128, progress=progress, sleep=.01)
                    result = target.execute("PRAGMA integrity_check").fetchone()
                    if not result or result[0] != "ok":
                        raise OneDriveBackupError("SQLITE_INTEGRITY_FAILED")
                if copied.stat().st_size > MAX_DB_BYTES:
                    raise OneDriveBackupError("DATABASE_TOO_LARGE")
                from archive_safety import verify_no_credentials
                try:
                    verify_no_credentials(copied)
                except ValueError as exc:
                    if str(exc) != "ARCHIVE_CREDENTIAL_PATTERN_BLOCKED":
                        raise OneDriveBackupError("ARCHIVE_SCAN_FAILED") from exc
                    # SQLite snapshots can retain deleted-page remnants.
                    # Compact ONLY a disposable copy, then rescan: active
                    # credentials still block export, with no source changes.
                    compact = Path(temporary) / "compact.sqlite"
                    if shutil.disk_usage(temporary).free < copied.stat().st_size + 128 * 1024 * 1024:
                        raise OneDriveBackupError("ARCHIVE_COMPACTION_SPACE_LOW") from exc
                    try:
                        with closing(sqlite3.connect(copied, timeout=15)) as compact_source:
                            compact_source.execute("PRAGMA cache_size=-1024")
                            compact_source.execute("PRAGMA temp_store=FILE")
                            compact_source.execute("PRAGMA mmap_size=0")
                            compact_source.execute("VACUUM INTO ?", (str(compact),))
                        with closing(sqlite3.connect(compact, timeout=15)) as check:
                            if check.execute("PRAGMA quick_check").fetchone() != ("ok",):
                                raise OneDriveBackupError("ARCHIVE_COMPACTION_INVALID")
                    except sqlite3.Error as sql_error:
                        raise OneDriveBackupError("ARCHIVE_COMPACTION_FAILED") from sql_error
                    try:
                        verify_no_credentials(compact)
                    except ValueError as still_present:
                        raise OneDriveBackupError("ARCHIVE_CREDENTIAL_PATTERN_BLOCKED") from still_present
                    os.replace(compact, copied)
                raw_digest = hashlib.sha256()
                with copied.open("rb") as raw, destination.open("xb") as packed_file:
                    created = True
                    with gzip.GzipFile(filename="", mode="wb", fileobj=packed_file,
                                       compresslevel=3, mtime=0) as compressed:
                        position = 0
                        while chunk := raw.read(IO_CHUNK_BYTES):
                            raw_digest.update(chunk)
                            compressed.write(chunk)
                            try:
                                if hasattr(os, "posix_fadvise") and hasattr(os, "POSIX_FADV_DONTNEED"):
                                    os.posix_fadvise(raw.fileno(), position, len(chunk), os.POSIX_FADV_DONTNEED)
                            except OSError:
                                pass
                            position += len(chunk)
                            if packed_file.tell() > MAX_UPLOAD_BYTES:
                                raise OneDriveBackupError("BACKUP_TOO_LARGE")
                with destination.open("rb") as packed:
                    packed_digest, packed_bytes = OneDriveBackup._stream_hash(packed, MAX_UPLOAD_BYTES)
                return raw_digest.hexdigest(), packed_digest, packed_bytes
        except sqlite3.Error as exc:
            if created:
                destination.unlink(missing_ok=True)
            raise OneDriveBackupError("SQLITE_SNAPSHOT_FAILED") from exc
        except Exception:
            if created:
                destination.unlink(missing_ok=True)
            raise


    def _resumable_upload(self, access, folder_id, filename, stream, total):
        """Bounded upload session for >4 MiB evidence files."""
        endpoint = "/me/drive/items/" + quote(folder_id, safe="") + ":/" + quote(filename, safe="") + ":/createUploadSession"
        payload = {"item": {"@microsoft.graph.conflictBehavior": "rename", "name": filename}}
        info = self._json_graph("POST", endpoint, access, data=json.dumps(payload),
                                headers={"Content-Type": "application/json"})
        url = info.get("uploadUrl")
        parsed = urlparse(url) if isinstance(url, str) else None
        host = (parsed.hostname or "").lower() if parsed else ""
        if (not parsed or parsed.scheme != "https" or parsed.username or parsed.password
                or not (host.endswith(".up.1drv.com") or
                        host.endswith(".sharepoint.com") or host.endswith(".onedrive.com"))):
            raise OneDriveBackupError("UPLOAD_SESSION_HOST_INVALID")
        offset, remote = 0, None
        while offset < total:
            part = stream.read(min(GRAPH_CHUNK_BYTES, total-offset))
            if not part:
                raise OneDriveBackupError("UPLOAD_SOURCE_TRUNCATED")
            end = offset+len(part)-1
            self._release_read_cache(stream, offset, len(part))
            headers = {"Content-Length": str(len(part)),
                       "Content-Range": f"bytes {offset}-{end}/{total}",
                       "Content-Type": "application/octet-stream"}
            for attempt in range(3):
                try:
                    response = self.session.put(url, data=part, headers=headers, timeout=(8, 120))
                except requests.RequestException as exc:
                    if attempt == 2:
                        raise OneDriveBackupError("UPLOAD_NETWORK_ERROR") from exc
                    time.sleep(attempt+1)
                    continue
                if response.status_code in (429, 500, 502, 503, 504) and attempt < 2:
                    retry = response.headers.get("Retry-After", "")
                    response.close()
                    time.sleep(min(15, int(retry) if retry.isdigit() else attempt+2))
                    continue
                break
            else:
                raise OneDriveBackupError("UPLOAD_RETRIES_EXHAUSTED")
            try:
                if response.status_code not in (200, 201, 202):
                    raise OneDriveBackupError(f"UPLOAD_HTTP_{response.status_code}")
                result = response.json()
                if not isinstance(result, dict):
                    raise OneDriveBackupError("UPLOAD_RESPONSE_INVALID")
                if response.status_code in (200, 201):
                    if end != total - 1:
                        raise OneDriveBackupError("UPLOAD_EARLY_COMMIT")
                    remote = result
                elif end == total-1:
                    raise OneDriveBackupError("UPLOAD_FINAL_INCOMPLETE")
            finally:
                response.close()
            offset = end+1
        if remote is None:
            raise OneDriveBackupError("UPLOAD_REMOTE_MISSING")
        return remote

    @staticmethod
    def _release_read_cache(handle, offset, size):
        """Best effort: scanned file pages do not need to occupy Render cache."""
        try:
            if hasattr(os, "posix_fadvise") and hasattr(os, "POSIX_FADV_DONTNEED"):
                os.posix_fadvise(handle.fileno(), offset, size, os.POSIX_FADV_DONTNEED)
        except (OSError, ValueError):
            pass

    @staticmethod
    def _stream_hash(stream, maximum):
        digest, total = hashlib.sha256(), 0
        while chunk := stream.read(IO_CHUNK_BYTES):
            offset = total
            total += len(chunk)
            if total > maximum:
                raise OneDriveBackupError("BACKUP_TOO_LARGE")
            digest.update(chunk)
            OneDriveBackup._release_read_cache(stream, offset, len(chunk))
        return digest.hexdigest(), total

    def _reserve_transfer(self, size):
        """Fail closed against surprise Render outbound transfer costs.

        Metering is shared across this workspace, so never infer free
        bandwidth from an unverified/stale/no API response. A reservation
        remains until the next verified Render meter sample includes it.
        """
        if os.getenv("RENDER", "").lower() not in ("true", "1", "yes", "on"):
            return
        try:
            usage = _read_json(self.state / "render_usage.json")
            when = datetime.fromisoformat(str(usage["checked_at"]).replace("Z", "+00:00"))
            age = (datetime.now(timezone.utc) - when.astimezone(timezone.utc)).total_seconds()
            cap = float(usage["cap_gb"])
            spent = float(usage["used_gb"])
            if (usage.get("source") != "render_api" or not
                    (math.isfinite(cap) and math.isfinite(spent)) or
                    cap <= 0 or not (0 <= spent <= cap) or not -300 <= age <= 3600):
                raise ValueError("unverified_meter")
            since = when.timestamp()
            old = self.health_data.get("graph_transfer_reservations", [])
            if not isinstance(old, list):
                old = []
            outstanding = [x for x in old if isinstance(x, dict)
                           and isinstance(x.get("ts"), (int, float))
                           and x["ts"] > since]
            pending = sum(max(0, int(x.get("bytes", 0))) for x in outstanding)
            limit = min(cap * .70, cap - .75) * 1024**3
            proposed = spent * 1024**3 + pending + size
            if proposed > limit:
                raise OneDriveBackupError("ONEDRIVE_BANDWIDTH_RESERVE")
            outstanding.append({"ts": time.time(), "bytes": int(size)})
            self.health_data["graph_transfer_reservations"] = outstanding[-40:]
            self._save_health()
        except OneDriveBackupError:
            raise
        except (OSError, ValueError, KeyError, TypeError, OverflowError):
            raise OneDriveBackupError("ONEDRIVE_METERING_UNAVAILABLE") from None

    def _upload_verified(self, access, folder_id, filename, data, content_type):
        safe_name = quote(filename, safe="")
        endpoint = "/me/drive/items/" + quote(folder_id, safe="") + ":/" + safe_name + ":/content"
        with ExitStack() as stack:
            if isinstance(data, (str, os.PathLike)):
                stream = stack.enter_context(Path(data).open("rb"))
                expected_digest, size = self._stream_hash(stream, MAX_UPLOAD_BYTES)
                stream.seek(0)
                body = stream
            elif isinstance(data, bytes):
                # The small JSON manifest remains an in-memory document.
                size, expected_digest, body = len(data), hashlib.sha256(data).hexdigest(), data
                if size > MAX_UPLOAD_BYTES:
                    raise OneDriveBackupError("BACKUP_TOO_LARGE")
            else:
                raise OneDriveBackupError("BACKUP_BODY_INVALID")
            self._reserve_transfer(size)
            if size > SIMPLE_UPLOAD_BYTES:
                if not hasattr(body, "read"):
                    raise OneDriveBackupError("LARGE_UPLOAD_BODY_NOT_STREAM")
                remote = self._resumable_upload(access, folder_id, filename, body, size)
            else:
                remote = self._json_graph("PUT", endpoint, access, data=body,
                                          headers={"Content-Type": content_type, "Content-Length": str(size)})
        if not remote.get("id") or int(remote.get("size", -1)) != size:
            raise OneDriveBackupError("REMOTE_SIZE_MISMATCH")
        # Confirm actual remote content before claiming the backup is usable
        # or pruning even one old local snapshot.
        result = self._graph("GET", "/me/drive/items/" + quote(remote["id"], safe="") +
                             "/content", access, stream=True)
        digest = hashlib.sha256()
        total = 0
        try:
            for chunk in result.iter_content(chunk_size=128 * 1024):
                if chunk:
                    total += len(chunk)
                    if total > size:
                        raise OneDriveBackupError("REMOTE_CONTENT_TOO_LARGE")
                    digest.update(chunk)
        finally:
            result.close()
        if total != size or digest.hexdigest() != expected_digest:
            raise OneDriveBackupError("REMOTE_CHECKSUM_MISMATCH")
        return remote["id"]

    def _offload_legacy_archives(self, access, folder_id):
        """Offload only immutable, validated Edge archives to existing Backups.

        A source archive is removed only after BOTH the .gz and its manifest
        have been read back byte-for-byte from Graph, a durable local receipt
        is committed, and the source metadata is unchanged. Live databases,
        orders, positions and research rows are never removed here.
        """
        import gzip
        from archive_safety import PATTERN
        from storage_maintenance import _archive_digest
        root = self.state / "edge_snapshot_archives"
        if not root.is_dir():
            return 0
        count = 0
        for packed in sorted(root.glob("snapshots-*.jsonl.gz"))[:8]:
            if (packed.is_symlink() or not
                    re.fullmatch(r"snapshots-[a-f0-9]{24}\.jsonl\.gz", packed.name)):
                continue
            manifest = Path(str(packed) + ".json")
            receipt = Path(str(packed) + ".offloaded.json")
            if manifest.is_symlink() or receipt.is_symlink():
                raise OneDriveBackupError("ARCHIVE_SYMLINK_BLOCKED")
            if not manifest.is_file() or manifest.stat().st_size > 65536:
                raise OneDriveBackupError("ARCHIVE_MANIFEST_INVALID")
            before = (packed.stat(), manifest.stat())
            try:
                meta = json.loads(manifest.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise OneDriveBackupError("ARCHIVE_MANIFEST_INVALID") from exc
            if (not isinstance(meta, dict) or
                    meta.get("format") not in ("edge-snapshot-rows-v1", "edge-observation-rows-v2") or
                    not isinstance(meta.get("rows"), int) or meta["rows"] < 0 or
                    not isinstance(meta.get("sha256_uncompressed"), str) or
                    not re.fullmatch(r"[0-9a-f]{64}", meta["sha256_uncompressed"])):
                raise OneDriveBackupError("ARCHIVE_MANIFEST_INVALID")
            try:
                digest, rows = _archive_digest(packed)
                if (digest, rows) != (meta["sha256_uncompressed"], meta["rows"]):
                    raise OneDriveBackupError("ARCHIVE_CHECKSUM_MISMATCH")
                # Decompress only bounded chunks to check the *actual* content;
                # checking .gz bytes alone could leak keys hidden in JSONL rows.
                previous = b""
                unpacked = 0
                with gzip.open(packed, "rb") as source:
                    for chunk in iter(lambda: source.read(IO_CHUNK_BYTES), b""):
                        unpacked += len(chunk)
                        if unpacked > MAX_DB_BYTES:
                            raise OneDriveBackupError("ARCHIVE_UNPACKED_TOO_LARGE")
                        if PATTERN.search(previous + chunk):
                            raise OneDriveBackupError("ARCHIVE_CREDENTIAL_PATTERN_BLOCKED")
                        previous = (previous + chunk)[-1024:]
            except (OSError, ValueError, EOFError) as exc:
                raise OneDriveBackupError("ARCHIVE_CONTENT_INVALID") from exc
            remote_name = "archived-" + packed.name
            packed_id = self._upload_verified(
                access, folder_id, remote_name, packed, "application/gzip")
            manifest_id = self._upload_verified(
                access, folder_id, remote_name + ".json", manifest, "application/json")
            if (packed.stat().st_size != before[0].st_size or
                    packed.stat().st_mtime_ns != before[0].st_mtime_ns or
                    manifest.stat().st_size != before[1].st_size or
                    manifest.stat().st_mtime_ns != before[1].st_mtime_ns):
                raise OneDriveBackupError("ARCHIVE_CHANGED_DURING_UPLOAD")
            pending = Path(str(receipt) + ".tmp")
            data = {"remote_archive_id": packed_id, "remote_manifest_id": manifest_id,
                    "archive": packed.name,
                    "sha256_uncompressed": meta["sha256_uncompressed"],
                    "rows": meta["rows"], "verified_utc": datetime.now(timezone.utc).isoformat()}
            try:
                with pending.open("x", encoding="utf-8") as output:
                    os.chmod(pending, 0o600)
                    json.dump(data, output, sort_keys=True)
                    output.flush()
                    os.fsync(output.fileno())
                os.replace(pending, receipt)
                directory_fd = os.open(root, os.O_RDONLY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
            finally:
                pending.unlink(missing_ok=True)
            packed.unlink()
            count += 1
            self.health_data["archives_offloaded"] = self.health_data.get("archives_offloaded", 0) + 1
            self.health_data["archive_last_success_utc"] = data["verified_utc"]
            self._save_health()
        return count

    def _prune_local_snapshots(self, filenames, keep=2):
        # Only prune redundant, local rotated copies AFTER every database and
        # the manifest have been uploaded AND re-read successfully from OneDrive.
        root = self.state / "evidence_snapshots"
        if not root.is_dir():
            return 0
        removed = 0
        for name in filenames:
            snapshots = sorted(root.glob(name + ".*.gz"))
            for path in snapshots[:-keep]:
                try:
                    path.unlink()
                    removed += 1
                except OSError:
                    pass
        return removed

    def backup_once(self):
        # Never export a live-trading instance as a paper-learning backup.
        if os.getenv("ALPACA_PAPER", "true").lower() not in ("1", "true", "yes", "on"):
            self.health_data["last_error"] = "PAPER_ONLY_REQUIRED"
            self._save_health()
            return False
        if not self.configured() or not self.connected():
            return False
        if not self.backup_lock.acquire(blocking=False):
            return False
        try:
            self.health_data["last_attempt_utc"] = datetime.now(timezone.utc).isoformat()
            self._save_health()
            token = self._access_token()
            folder_id = self._verify_user_and_folder(token)
            self._offload_legacy_archives(token, folder_id)
            from state_storage import FILES  # includes optional V4.9 recorder
            names = [name for name in FILES if (self.state / name).is_file()]
            if len(names) != len(FILES):
                raise OneDriveBackupError("EVIDENCE_DATABASES_MISSING")
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            prefix = "paper-tradingbot-" + stamp + "-"
            entries = []
            with tempfile.TemporaryDirectory(prefix="onedrive-backup-") as temporary:
                for name in names:
                    filename = prefix + name + ".gz"
                    packed = Path(temporary) / filename
                    sqlite_hash, gzip_hash, gzip_bytes = self._snapshot_db(self.state / name, packed)
                    remote_id = self._upload_verified(token, folder_id, filename, packed, "application/gzip")
                    entries.append({"filename": filename, "source": name, "remote_id": remote_id,
                                    "sqlite_sha256": sqlite_hash, "gzip_sha256": gzip_hash,
                                    "gzip_bytes": gzip_bytes})
                    packed.unlink()  # At most one compressed database awaits upload.
            manifest = {"format_version": 1, "mode": "paper", "created_utc": datetime.now(timezone.utc).isoformat(),
                        "source": "Trading-remote", "target": self.folder, "files": entries}
            manifest_data = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")
            manifest_name = prefix + "manifest.json"
            self._upload_verified(token, folder_id, manifest_name, manifest_data, "application/json")
            pruned = self._prune_local_snapshots(names, keep=2)
            self.health_data.update(last_success_utc=datetime.now(timezone.utc).isoformat(),
                                    last_error="", files_verified=len(entries),
                                    local_snapshots_pruned=pruned)
            self._save_health()
            return True
        except Exception as exc:
            self.health_data["last_error"] = (str(exc) if isinstance(exc, OneDriveBackupError)
                                              else "BACKUP_" + type(exc).__name__)
            self._save_health()
            return False
        finally:
            self.backup_lock.release()

    def _scheduled_attempt(self):
        """Serialize bounded disk snapshots with other optional heavy work."""
        if not self.configured() or not self.connected():
            return False
        from memory_runtime import HEAVY_WORK_LOCK, export_memory_status
        if not HEAVY_WORK_LOCK.acquire(blocking=False):
            self.health_data['deferred_reason'] = 'HEAVY_WORK_IN_PROGRESS'
            self._save_health()
            return False
        try:
            from evidence_backup_jobs import _backup_conflicts_with_us_stock_session
            if _backup_conflicts_with_us_stock_session():
                self.health_data['deferred_reason'] = 'EQUITY_SESSION'
                self._save_health()
                return False
            # Keep memory headroom for risk checks and the market engine.
            memory = export_memory_status(reserve_mb=192)
            if not memory['allowed']:
                self.health_data['deferred_reason'] = memory['error']
                self._save_health()
                return False
            self.health_data['deferred_reason'] = ''
            self.backup_once()
            return True  # Work admitted, not proof of a verified cloud backup.
        finally:
            HEAVY_WORK_LOCK.release()

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        def worker():
            while not self.stop.is_set():
                try:
                    last = datetime.fromisoformat(self.health_data["last_success_utc"]).timestamp()
                except (KeyError, TypeError, ValueError):
                    last = 0.0
                try:
                    last_attempt = datetime.fromisoformat(self.health_data["last_attempt_utc"]).timestamp()
                except (KeyError, TypeError, ValueError):
                    last_attempt = 0.0
                if (self.connected() and time.time() - last >= INTERVAL_SEC
                        and time.time() - last_attempt >= FAILED_ATTEMPT_RETRY_SEC):
                    self._scheduled_attempt()
                self.wake.wait(300)
                self.wake.clear()
        self._thread = threading.Thread(target=worker, name="onedrive-evidence-backup", daemon=True)
        self._thread.start()
