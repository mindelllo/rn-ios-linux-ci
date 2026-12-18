#!/opt/ios-ci/python-venv/bin/python
"""Upload a signed iOS .ipa to TestFlight via App Store Connect Build Uploads API v4."""

from __future__ import annotations

import argparse
import base64
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import plistlib
import sys
import time
from typing import Any, Callable
import urllib.error
import urllib.parse
import urllib.request
import zipfile

ASC_API_BASE = "https://api.appstoreconnect.apple.com"


class UploadError(RuntimeError):
    """Raised when reading IPA metadata or uploading to App Store Connect fails."""


@dataclass(frozen=True)
class IpaMetadata:
    bundle_id: str
    short_version: str
    bundle_version: str


@dataclass(frozen=True)
class HttpResponse:
    status: int
    body: bytes


RequestFn = Callable[[str, str, dict[str, str], bytes | None], HttpResponse]


def detect_ipa_path(export_dir: Path = Path("ios/build/export")) -> Path:
    """Auto-detect a single .ipa file in the default export directory."""
    if not export_dir.is_dir():
        raise UploadError(f"Export directory not found at {export_dir}. Pass --ipa-path explicitly.")
    candidates = sorted(export_dir.glob("*.ipa"))
    if len(candidates) == 1:
        return candidates[0]
    if not candidates:
        raise UploadError(f"No .ipa file found in {export_dir}. Pass --ipa-path explicitly.")
    raise UploadError(
        f"Multiple .ipa files found in {export_dir}: {[p.name for p in candidates]}. Pass --ipa-path explicitly."
    )


def read_ipa_metadata(ipa_path: Path) -> IpaMetadata:
    """Extract CFBundleIdentifier, CFBundleShortVersionString, and CFBundleVersion from an .ipa."""
    if not ipa_path.is_file():
        raise UploadError(f"IPA file not found at {ipa_path}")

    with zipfile.ZipFile(ipa_path, "r") as zf:
        info_candidates = [
            name
            for name in zf.namelist()
            if name.startswith("Payload/") and name.endswith(".app/Info.plist") and name.count("/") == 2
        ]
        if not info_candidates:
            raise UploadError(f"Could not locate Payload/*.app/Info.plist inside {ipa_path}")
        info_data = plistlib.loads(zf.read(info_candidates[0]))

    bundle_id = str(info_data.get("CFBundleIdentifier") or "").strip()
    short_version = str(info_data.get("CFBundleShortVersionString") or "").strip()
    bundle_version = str(info_data.get("CFBundleVersion") or "").strip()

    if not bundle_id or not short_version or not bundle_version:
        raise UploadError("IPA Info.plist is missing bundle identifier or version fields.")

    return IpaMetadata(
        bundle_id=bundle_id,
        short_version=short_version,
        bundle_version=bundle_version,
    )


def normalize_private_key(raw_key: str) -> str:
    """Normalize a .p8 private key supplied as multiline PEM, escaped \\n string, or base64."""
    stripped = raw_key.strip()
    if not stripped:
        raise UploadError("APPLE_API_PRIVATE_KEY is empty.")

    if "BEGIN PRIVATE KEY" in stripped or "BEGIN EC PRIVATE KEY" in stripped:
        normalized = stripped.replace("\\r\\n", "\n").replace("\\n", "\n")
        return normalized.strip() + "\n"

    try:
        decoded = base64.b64decode("".join(stripped.split()), validate=True).decode("utf-8")
    except Exception as exc:
        raise UploadError(
            "APPLE_API_PRIVATE_KEY is neither a PEM private key nor valid base64-encoded PEM."
        ) from exc

    if "BEGIN" not in decoded:
        raise UploadError("Decoded APPLE_API_PRIVATE_KEY does not appear to be a PEM private key.")
    return decoded.strip() + "\n"


def create_asc_jwt(
    issuer_id: str,
    key_id: str,
    private_key_pem: str,
    *,
    ttl_seconds: int = 600,
    now: int | None = None,
) -> str:
    """Generate a short-lived ES256 JWT for App Store Connect API requests."""
    try:
        import jwt
    except ImportError as exc:
        raise UploadError(
            "PyJWT and cryptography are required. Run this script with /opt/ios-ci/python-venv/bin/python."
        ) from exc

    issued_at = int(time.time()) if now is None else now
    payload = {
        "iss": issuer_id,
        "iat": issued_at,
        "exp": issued_at + ttl_seconds,
        "aud": "appstoreconnect-v1",
    }
    token = jwt.encode(
        payload,
        private_key_pem,
        algorithm="ES256",
        headers={"alg": "ES256", "kid": key_id, "typ": "JWT"},
    )
    if isinstance(token, bytes):
        return token.decode("utf-8")
    return token


def compute_file_md5(path: Path) -> str:
    digest = hashlib.md5()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _default_request(method: str, url: str, headers: dict[str, str], data: bytes | None) -> HttpResponse:
    req = urllib.request.Request(url=url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            return HttpResponse(status=resp.status, body=resp.read())
    except urllib.error.HTTPError as err:
        return HttpResponse(status=err.code, body=err.read())
    except urllib.error.URLError as err:
        raise UploadError(f"Network error calling {url}: {err.reason}") from err


class AppStoreConnectClient:
    """Client for App Store Connect Build Uploads API v4."""

    def __init__(
        self,
        *,
        token: str,
        api_base: str = ASC_API_BASE,
        request_fn: RequestFn = _default_request,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self._token = token
        self._api_base = api_base.rstrip("/")
        self._request_fn = request_fn
        self._sleep_fn = sleep_fn

    def _api_json(self, method: str, path_or_url: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        url = path_or_url if path_or_url.startswith("http") else f"{self._api_base}{path_or_url}"
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Accept": "application/json",
        }
        body: bytes | None = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(payload).encode("utf-8")

        resp = self._request_with_retry(method, url, headers, body)
        if resp.status >= 400:
            detail = resp.body.decode("utf-8", errors="replace").strip()
            raise UploadError(f"App Store Connect API {method} {url} failed ({resp.status}): {detail}")
        if not resp.body:
            return {}
        return json.loads(resp.body.decode("utf-8"))

    def _request_with_retry(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes | None,
        *,
        max_attempts: int = 3,
    ) -> HttpResponse:
        for attempt in range(1, max_attempts + 1):
            try:
                resp = self._request_fn(method, url, headers, body)
            except UploadError:
                if attempt == max_attempts:
                    raise
                self._sleep_fn(float(2 ** (attempt - 1)))
                continue

            if resp.status in (429, 500, 502, 503, 504) and attempt < max_attempts:
                self._sleep_fn(float(2 ** (attempt - 1)))
                continue
            return resp
        raise UploadError(f"Exhausted retries calling {method} {url}")

    def find_app_id(self, bundle_id: str) -> str:
        query = urllib.parse.urlencode({"filter[bundleId]": bundle_id})
        data = self._api_json("GET", f"/v1/apps?{query}")
        apps = data.get("data") or []
        if not apps:
            raise UploadError(f"No App Store Connect app found for bundle ID '{bundle_id}'.")
        return str(apps[0]["id"])

    def create_build_upload(self, app_id: str, short_version: str, bundle_version: str) -> str:
        payload = {
            "data": {
                "type": "buildUploads",
                "attributes": {
                    "cfBundleShortVersionString": short_version,
                    "cfBundleVersion": bundle_version,
                    "platform": "IOS",
                },
                "relationships": {
                    "app": {"data": {"type": "apps", "id": app_id}},
                },
            }
        }
        data = self._api_json("POST", "/v1/buildUploads", payload)
        return str(data["data"]["id"])

    def create_build_upload_file(
        self, build_upload_id: str, file_name: str, file_size: int
    ) -> tuple[str, list[dict[str, Any]]]:
        payload = {
            "data": {
                "type": "buildUploadFiles",
                "attributes": {
                    "fileName": file_name,
                    "fileSize": file_size,
                    "assetType": "ASSET",
                    "uti": "com.apple.ipa",
                },
                "relationships": {
                    "buildUpload": {"data": {"type": "buildUploads", "id": build_upload_id}},
                },
            }
        }
        data = self._api_json("POST", "/v1/buildUploadFiles", payload)
        file_obj = data["data"]
        upload_ops = file_obj["attributes"].get("uploadOperations") or []
        if not upload_ops:
            raise UploadError("App Store Connect returned no uploadOperations for buildUploadFile.")
        return str(file_obj["id"]), upload_ops

    def upload_chunks(self, ipa_path: Path, upload_operations: list[dict[str, Any]]) -> None:
        with ipa_path.open("rb") as f:
            for idx, op in enumerate(upload_operations, start=1):
                method = str(op.get("method") or "PUT").upper()
                url = str(op["url"])
                offset = int(op["offset"])
                length = int(op["length"])
                raw_headers = op.get("requestHeaders") or op.get("headers") or []
                headers = {str(h["name"]): str(h["value"]) for h in raw_headers}

                f.seek(offset)
                chunk = f.read(length)
                if len(chunk) != length:
                    raise UploadError(
                        f"Chunk {idx} read mismatch at offset {offset}: expected {length} bytes, got {len(chunk)}."
                    )

                resp = self._request_with_retry(method, url, headers, chunk)
                if resp.status >= 400:
                    detail = resp.body.decode("utf-8", errors="replace").strip()
                    raise UploadError(f"Chunk {idx} upload failed ({resp.status}): {detail}")

    def commit_build_upload_file(self, file_upload_id: str, md5_hex: str) -> None:
        payload = {
            "data": {
                "type": "buildUploadFiles",
                "id": file_upload_id,
                "attributes": {
                    "uploaded": True,
                    "sourceFileChecksums": {
                        "file": {
                            "hash": md5_hex,
                            "algorithm": "MD5",
                        }
                    },
                },
            }
        }
        self._api_json("PATCH", f"/v1/buildUploadFiles/{file_upload_id}", payload)

    def poll_build_upload(
        self,
        build_upload_id: str,
        *,
        timeout_seconds: int = 180,
        poll_interval: int = 10,
    ) -> str:
        deadline = time.monotonic() + max(timeout_seconds, 0)
        last_state = "AWAITING_UPLOAD"
        while True:
            resp = self._api_json("GET", f"/v1/buildUploads/{build_upload_id}")
            state_obj = (resp.get("data") or {}).get("attributes", {}).get("state") or {}
            last_state = str(state_obj.get("state") or "UNKNOWN")
            errors = state_obj.get("errors") or []
            warnings = state_obj.get("warnings") or []

            for warn in warnings:
                print(f"Warning from App Store Connect: {json.dumps(warn)}", file=sys.stderr)

            if last_state == "FAILED":
                raise UploadError(f"App Store Connect build upload FAILED: {json.dumps(errors)}")

            if last_state in ("COMPLETE", "PROCESSING"):
                return last_state

            if time.monotonic() >= deadline:
                return last_state

            self._sleep_fn(float(poll_interval))

    def upload_ipa(
        self,
        ipa_path: Path,
        *,
        poll_seconds: int = 180,
        poll_interval: int = 10,
    ) -> tuple[str, str]:
        meta = read_ipa_metadata(ipa_path)
        file_size = ipa_path.stat().st_size
        md5_hex = compute_file_md5(ipa_path)

        app_id = self.find_app_id(meta.bundle_id)
        build_upload_id = self.create_build_upload(app_id, meta.short_version, meta.bundle_version)
        print(
            f"Created App Store Connect buildUpload {build_upload_id} "
            f"for {meta.bundle_id} {meta.short_version} ({meta.bundle_version})."
        )

        file_upload_id, upload_ops = self.create_build_upload_file(
            build_upload_id, ipa_path.name, file_size
        )
        print(f"Uploading {ipa_path.name} ({file_size} bytes) in {len(upload_ops)} chunk(s)...")
        self.upload_chunks(ipa_path, upload_ops)
        self.commit_build_upload_file(file_upload_id, md5_hex)
        print(f"Committed buildUploadFile {file_upload_id} (MD5={md5_hex}).")

        final_state = self.poll_build_upload(
            build_upload_id,
            timeout_seconds=poll_seconds,
            poll_interval=poll_interval,
        )
        return build_upload_id, final_state


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Upload an iOS .ipa to TestFlight via ASC Build Uploads API.")
    parser.add_argument(
        "--ipa-path",
        type=Path,
        default=None,
        help="Path to signed .ipa (auto-detects single *.ipa in ios/build/export/ if omitted)",
    )
    parser.add_argument("--poll-seconds", type=int, default=180)
    parser.add_argument("--poll-interval", type=int, default=10)
    args = parser.parse_args(argv)

    issuer_id = os.environ.get("APPLE_ISSUER_ID", "").strip()
    key_id = os.environ.get("APPLE_API_KEY_ID", "").strip()
    raw_private_key = os.environ.get("APPLE_API_PRIVATE_KEY", "")

    if not issuer_id:
        raise UploadError("Missing required environment variable: APPLE_ISSUER_ID")
    if not key_id:
        raise UploadError("Missing required environment variable: APPLE_API_KEY_ID")
    if not raw_private_key.strip():
        raise UploadError("Missing required environment variable: APPLE_API_PRIVATE_KEY")

    ipa_path = args.ipa_path if args.ipa_path is not None else detect_ipa_path()
    private_key_pem = normalize_private_key(raw_private_key)
    token = create_asc_jwt(issuer_id, key_id, private_key_pem)
    client = AppStoreConnectClient(token=token)

    build_upload_id, final_state = client.upload_ipa(
        ipa_path.resolve(),
        poll_seconds=args.poll_seconds,
        poll_interval=args.poll_interval,
    )
    print(f"TestFlight upload {build_upload_id} finished polling with state: {final_state}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except UploadError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        raise SystemExit(1)
