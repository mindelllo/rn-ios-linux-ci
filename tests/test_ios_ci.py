"""Unit tests for generic React Native iOS Linux CI signing and TestFlight upload scripts."""

from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import plistlib
import sys
import tempfile
import unittest
from unittest import mock
import zipfile

BIN_DIR = Path(__file__).resolve().parents[1] / "bin"


def _load_module(name: str, filename: str):
    path = BIN_DIR / filename
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


sign_mod = _load_module("ios_ci_sign", "ios-ci-sign.py")
upload_mod = _load_module("ios_ci_upload", "ios-ci-upload.py")

try:
    import jwt  # type: ignore
    from cryptography.hazmat.primitives import serialization  # type: ignore
    from cryptography.hazmat.primitives.asymmetric import ec  # type: ignore

    HAS_JWT_CRYPTO = True
except ImportError:
    HAS_JWT_CRYPTO = False

SYNTHETIC_TEAM = "TEAMID1234"


def _make_profile(
    *,
    team: str = SYNTHETIC_TEAM,
    app_id: str = f"{SYNTHETIC_TEAM}.com.example.app",
    app_groups: list[str] | None = None,
    get_task_allow: bool = False,
    aps_env: str | None = "production",
    beta_reports: bool = True,
    expires_delta: timedelta = timedelta(days=30),
) -> dict:
    entitlements: dict = {
        "application-identifier": app_id,
        "com.apple.developer.team-identifier": team,
        "get-task-allow": get_task_allow,
    }
    if app_groups is not None:
        entitlements["com.apple.security.application-groups"] = app_groups
    if aps_env is not None:
        entitlements["aps-environment"] = aps_env
    if beta_reports:
        entitlements["beta-reports-active"] = True

    return {
        "UUID": "11111111-2222-3333-4444-555555555555",
        "TeamIdentifier": [team],
        "ExpirationDate": datetime.now(timezone.utc) + expires_delta,
        "Entitlements": entitlements,
    }


def _make_info(
    *,
    bundle_id: str = "com.example.app",
    executable: str = "ExampleApp",
    short_version: str = "1.0.1",
    build_version: str = "2",
    capabilities=None,
    dt_xcode: str = "2730",
    dt_xcode_build: str = "27C47",
    dt_platform_build: str = "24C60",
    dt_sdk_build: str = "24C60",
    dt_sdk_name: str = "iphoneos27.3",
) -> dict:
    return {
        "CFBundleIdentifier": bundle_id,
        "CFBundleExecutable": executable,
        "CFBundleShortVersionString": short_version,
        "CFBundleVersion": build_version,
        "UIRequiredDeviceCapabilities": ["arm64"] if capabilities is None else capabilities,
        "DTPlatformName": "iphoneos",
        "DTSDKName": dt_sdk_name,
        "DTPlatformBuild": dt_platform_build,
        "DTSDKBuild": dt_sdk_build,
        "DTXcode": dt_xcode,
        "DTXcodeBuild": dt_xcode_build,
    }


class TestSigningValidation(unittest.TestCase):
    def test_validate_profile_accepts_simple_app_without_app_group(self) -> None:
        profile = _make_profile(app_groups=None, aps_env=None)
        validated = sign_mod.validate_profile(
            profile,
            expected_team=SYNTHETIC_TEAM,
            expected_bundle_id="com.example.app",
            required_app_groups=[],
            label="Main app",
        )
        self.assertEqual(validated["TeamIdentifier"], [SYNTHETIC_TEAM])

    def test_validate_profile_accepts_main_and_multiple_extensions_with_app_group(self) -> None:
        for suffix in ("", ".widget", ".share"):
            profile = _make_profile(
                app_id=f"{SYNTHETIC_TEAM}.com.example.app{suffix}",
                app_groups=["group.com.example.app"],
            )
            validated = sign_mod.validate_profile(
                profile,
                expected_team=SYNTHETIC_TEAM,
                expected_bundle_id=f"com.example.app{suffix}",
                required_app_groups=["group.com.example.app"],
                label=f"bundle{suffix}",
            )
            self.assertEqual(validated["UUID"], "11111111-2222-3333-4444-555555555555")

    def test_validate_profile_rejects_wrong_team_bundle_expiry_dev_and_missing_group(self) -> None:
        with self.assertRaisesRegex(sign_mod.SigningError, "team"):
            sign_mod.validate_profile(
                _make_profile(team="OTHERTEAM9", app_id="OTHERTEAM9.com.example.app"),
                expected_team=SYNTHETIC_TEAM,
                expected_bundle_id="com.example.app",
                label="Main app",
            )
        with self.assertRaisesRegex(sign_mod.SigningError, "application-identifier"):
            sign_mod.validate_profile(
                _make_profile(app_id=f"{SYNTHETIC_TEAM}.com.other.app"),
                expected_team=SYNTHETIC_TEAM,
                expected_bundle_id="com.example.app",
                label="Main app",
            )
        with self.assertRaisesRegex(sign_mod.SigningError, "App Group"):
            sign_mod.validate_profile(
                _make_profile(app_groups=[]),
                expected_team=SYNTHETIC_TEAM,
                expected_bundle_id="com.example.app",
                required_app_groups=["group.com.example.app"],
                label="Main app",
            )
        with self.assertRaisesRegex(sign_mod.SigningError, "expired"):
            sign_mod.validate_profile(
                _make_profile(expires_delta=timedelta(days=-1)),
                expected_team=SYNTHETIC_TEAM,
                expected_bundle_id="com.example.app",
                label="Main app",
            )
        with self.assertRaisesRegex(sign_mod.SigningError, "get-task-allow"):
            sign_mod.validate_profile(
                _make_profile(get_task_allow=True),
                expected_team=SYNTHETIC_TEAM,
                expected_bundle_id="com.example.app",
                label="Main app",
            )

    def test_build_distribution_entitlements_without_source_file(self) -> None:
        profile = _make_profile(aps_env="production", beta_reports=True)
        resolved = sign_mod.build_distribution_entitlements(
            {},
            profile,
            team_id=SYNTHETIC_TEAM,
            bundle_id="com.example.app",
        )
        self.assertEqual(resolved["application-identifier"], f"{SYNTHETIC_TEAM}.com.example.app")
        self.assertEqual(resolved["com.apple.developer.team-identifier"], SYNTHETIC_TEAM)
        self.assertFalse(resolved["get-task-allow"])
        self.assertTrue(resolved["beta-reports-active"])
        self.assertEqual(resolved["aps-environment"], "production")

    def test_build_distribution_entitlements_expands_prefixes(self) -> None:
        src = {
            "aps-environment": "development",
            "com.apple.security.application-groups": ["group.com.example.app"],
            "keychain-access-groups": ["$(AppIdentifierPrefix)com.example.shared"],
            "empty-list": [],
        }
        profile = _make_profile(app_groups=["group.com.example.app"], aps_env="production")
        resolved = sign_mod.build_distribution_entitlements(
            src,
            profile,
            team_id=SYNTHETIC_TEAM,
            bundle_id="com.example.app",
        )
        self.assertEqual(resolved["aps-environment"], "production")
        self.assertEqual(resolved["keychain-access-groups"], [f"{SYNTHETIC_TEAM}.com.example.shared"])
        self.assertNotIn("empty-list", resolved)

    def test_validate_bundle_plists_zero_one_and_two_extensions(self) -> None:
        app_info = _make_info()
        sign_mod.validate_bundle_plists(app_info, [], expected_bundle_id="com.example.app")

        widget_info = _make_info(bundle_id="com.example.app.widget", executable="WidgetExtension")
        share_info = _make_info(
            bundle_id="com.example.app.share",
            executable="ShareExtension",
            capabilities={"arm64": True},
        )
        sign_mod.validate_bundle_plists(
            app_info,
            [("WidgetExtension.appex", widget_info), ("ShareExtension.appex", share_info)],
        )

        with self.assertRaisesRegex(sign_mod.SigningError, "CFBundleVersion mismatch"):
            sign_mod.validate_bundle_plists(
                app_info,
                [("WidgetExtension.appex", dict(widget_info, CFBundleVersion="99"))],
            )
        with self.assertRaisesRegex(sign_mod.SigningError, "UIRequiredDeviceCapabilities"):
            sign_mod.validate_bundle_plists(
                app_info,
                [("WidgetExtension.appex", dict(widget_info, UIRequiredDeviceCapabilities=["armv7"]))],
            )
        with self.assertRaisesRegex(sign_mod.SigningError, "beta/seed"):
            sign_mod.validate_bundle_plists(dict(app_info, DTXcodeBuild="27C47a"), [])
        sign_mod.validate_bundle_plists(
            dict(app_info, DTXcodeBuild="27C47a"),
            [],
            allow_beta_xcode=True,
        )
        with self.assertRaisesRegex(sign_mod.SigningError, "DTXcodeBuild mismatch"):
            sign_mod.validate_bundle_plists(
                app_info,
                [("ShareExtension.appex", dict(share_info, DTXcodeBuild="27C99"))],
            )
        with self.assertRaisesRegex(sign_mod.SigningError, "DTSDKBuild"):
            sign_mod.validate_bundle_plists(dict(app_info, DTSDKBuild=""), [])

    def test_format_dt_xcode(self) -> None:
        self.assertEqual(sign_mod.format_dt_xcode("27.3"), "2730")
        self.assertEqual(sign_mod.format_dt_xcode("27.3.1"), "2731")
        with self.assertRaisesRegex(sign_mod.SigningError, "Invalid Xcode version"):
            sign_mod.format_dt_xcode("27-beta")

    def test_read_and_stamp_sdk_build_metadata_multiple_extensions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sdk_bundle = root / "darwin.artifactbundle"
            sdk_dir = sdk_bundle / "Developer" / "Platforms" / "iPhoneOS.platform" / "Developer" / "SDKs" / "iPhoneOS.sdk"
            sys_ver_dir = sdk_dir / "System" / "Library" / "CoreServices"
            sys_ver_dir.mkdir(parents=True)
            (sdk_dir / "SDKSettings.json").write_text(
                json.dumps({"Version": "27.3", "CanonicalName": "iphoneos27.3"}),
                encoding="utf-8",
            )
            with (sys_ver_dir / "SystemVersion.plist").open("wb") as f:
                plistlib.dump({"ProductBuildVersion": "24C60"}, f, fmt=plistlib.FMT_XML)
            with (sdk_bundle / "version.plist").open("wb") as f:
                plistlib.dump(
                    {"CFBundleShortVersionString": "27.3", "ProductBuildVersion": "27C47"},
                    f,
                    fmt=plistlib.FMT_XML,
                )

            metadata = sign_mod.read_sdk_build_metadata(sdk_bundle)
            self.assertEqual(metadata["DTXcode"], "2730")
            self.assertEqual(metadata["DTXcodeBuild"], "27C47")
            self.assertEqual(metadata["DTPlatformBuild"], "24C60")
            self.assertEqual(metadata["DTSDKBuild"], "24C60")

            app_dir = root / "ExampleApp.app"
            widget_dir = app_dir / "PlugIns" / "WidgetExtension.appex"
            share_dir = app_dir / "PlugIns" / "ShareExtension.appex"
            widget_dir.mkdir(parents=True)
            share_dir.mkdir(parents=True)

            for pdir, bid, exe in (
                (app_dir, "com.example.app", "ExampleApp"),
                (widget_dir, "com.example.app.widget", "WidgetExtension"),
                (share_dir, "com.example.app.share", "ShareExtension"),
            ):
                with (pdir / "Info.plist").open("wb") as f:
                    plistlib.dump(
                        {
                            "AppIdentifierPrefix": "",
                            "CFBundleIdentifier": bid,
                            "CFBundleExecutable": exe,
                            "CFBundleShortVersionString": "1.2.0",
                            "CFBundleVersion": "10",
                            "UIRequiredDeviceCapabilities": ["arm64"],
                            "DTXcode": "2700",
                            "DTPlatformBuild": "",
                            "DTSDKBuild": "",
                        },
                        f,
                        fmt=plistlib.FMT_BINARY,
                    )

            app_info, ext_infos = sign_mod.stamp_bundle_build_metadata(
                app_dir, metadata, team_id=SYNTHETIC_TEAM
            )
            self.assertEqual(len(ext_infos), 2)
            self.assertEqual(app_info["AppIdentifierPrefix"], f"{SYNTHETIC_TEAM}.")
            for _, info in ext_infos:
                self.assertEqual(info["AppIdentifierPrefix"], f"{SYNTHETIC_TEAM}.")
                self.assertEqual(info["DTXcodeBuild"], "27C47")
            sign_mod.validate_bundle_plists(
                app_info,
                [(p.name, info) for p, info in ext_infos],
            )

    def test_parse_extension_spec_and_json_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            prof_file = root / "widget.mobileprovision"
            prof_file.write_bytes(b"widget-profile")
            ent_file = root / "widget.entitlements"
            ent_file.write_text("<plist/>", encoding="utf-8")

            parsed_file = sign_mod.parse_extension_spec(
                f"com.example.app.widget:file:{prof_file}:{ent_file}"
            )
            self.assertEqual(parsed_file.bundle_id, "com.example.app.widget")
            self.assertEqual(parsed_file.profile_bytes, b"widget-profile")
            self.assertEqual(parsed_file.entitlements_path, ent_file)

            b64 = base64.b64encode(b"share-profile").decode("ascii")
            with mock.patch.dict(os.environ, {"TEST_SHARE_PROF": b64}):
                parsed_env = sign_mod.parse_extension_spec("com.example.app.share:env:TEST_SHARE_PROF")
                self.assertEqual(parsed_env.profile_bytes, b"share-profile")
                self.assertIsNone(parsed_env.entitlements_path)

            json_payload = json.dumps(
                {
                    "com.example.app.widget": b64,
                    "com.example.app.share": {
                        "profile_base64": b64,
                        "entitlements": str(ent_file),
                    },
                }
            )
            with mock.patch.dict(os.environ, {"TEST_EXT_JSON": json_payload}):
                loaded = sign_mod.load_extension_configs_from_json_env("TEST_EXT_JSON")
                self.assertEqual(sorted(loaded.keys()), ["com.example.app.share", "com.example.app.widget"])
                self.assertEqual(loaded["com.example.app.share"].entitlements_path, ent_file)

    def test_resolve_macho_executable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dylib = root / "libfoo.dylib"
            dylib.write_bytes(b"macho")
            self.assertEqual(sign_mod.resolve_macho_executable(dylib), dylib)

            framework = root / "hermes.framework"
            framework.mkdir()
            with (framework / "Info.plist").open("wb") as f:
                plistlib.dump({"CFBundleExecutable": "hermes"}, f, fmt=plistlib.FMT_XML)
            fw_bin = framework / "hermes"
            fw_bin.write_bytes(b"macho")
            self.assertEqual(sign_mod.resolve_macho_executable(framework), fw_bin)

            empty_bundle = root / "Broken.framework"
            empty_bundle.mkdir()
            with self.assertRaisesRegex(sign_mod.SigningError, "not found inside bundle"):
                sign_mod.resolve_macho_executable(empty_bundle)


class TestTestFlightUpload(unittest.TestCase):
    def test_detect_ipa_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            export_dir = Path(tmp)
            with self.assertRaisesRegex(upload_mod.UploadError, "No .ipa file"):
                upload_mod.detect_ipa_path(export_dir)
            one = export_dir / "ExampleApp.ipa"
            one.write_bytes(b"ipa")
            self.assertEqual(upload_mod.detect_ipa_path(export_dir), one)
            (export_dir / "Second.ipa").write_bytes(b"ipa2")
            with self.assertRaisesRegex(upload_mod.UploadError, "Multiple .ipa files"):
                upload_mod.detect_ipa_path(export_dir)

    def test_read_ipa_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ipa_path = Path(tmp) / "ExampleApp.ipa"
            info_plist = plistlib.dumps(
                {
                    "CFBundleIdentifier": "com.example.app",
                    "CFBundleShortVersionString": "1.0.5",
                    "CFBundleVersion": "12",
                },
                fmt=plistlib.FMT_XML,
            )
            with zipfile.ZipFile(ipa_path, "w") as zf:
                zf.writestr("Payload/ExampleApp.app/Info.plist", info_plist)
                zf.writestr("Payload/ExampleApp.app/PlugIns/WidgetExtension.appex/Info.plist", b"ignored")

            meta = upload_mod.read_ipa_metadata(ipa_path)
            self.assertEqual(meta.bundle_id, "com.example.app")
            self.assertEqual(meta.short_version, "1.0.5")
            self.assertEqual(meta.bundle_version, "12")

    def test_normalize_private_key_variants(self) -> None:
        pem = "-----BEGIN PRIVATE KEY-----\nABC123\n-----END PRIVATE KEY-----"
        self.assertEqual(upload_mod.normalize_private_key(pem), pem + "\n")
        escaped = "-----BEGIN PRIVATE KEY-----\\nABC123\\n-----END PRIVATE KEY-----"
        self.assertEqual(upload_mod.normalize_private_key(escaped), pem + "\n")
        b64 = base64.b64encode(pem.encode("utf-8")).decode("ascii")
        self.assertEqual(upload_mod.normalize_private_key(b64), pem + "\n")

    def test_asc_client_upload_flow_mocked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ipa_path = Path(tmp) / "ExampleApp.ipa"
            info_plist = plistlib.dumps(
                {
                    "CFBundleIdentifier": "com.example.app",
                    "CFBundleShortVersionString": "1.0.5",
                    "CFBundleVersion": "15",
                },
                fmt=plistlib.FMT_XML,
            )
            with zipfile.ZipFile(ipa_path, "w") as zf:
                zf.writestr("Payload/ExampleApp.app/Info.plist", info_plist)
                zf.writestr("Payload/ExampleApp.app/bin", b"0123456789ABCDEF" * 4)

            ipa_raw = ipa_path.read_bytes()
            expected_md5 = hashlib.md5(ipa_raw).hexdigest()
            split_idx = len(ipa_raw) // 2
            uploaded_chunks: list[bytes] = []
            commit_payloads: list[dict] = []
            poll_count = 0

            def fake_request(method: str, url: str, headers: dict[str, str], body: bytes | None):
                nonlocal poll_count
                if method == "GET" and "/v1/apps?" in url:
                    return upload_mod.HttpResponse(200, json.dumps({"data": [{"id": "app-1"}]}).encode("utf-8"))
                if method == "POST" and url.endswith("/v1/buildUploads"):
                    return upload_mod.HttpResponse(201, json.dumps({"data": {"id": "bu-1"}}).encode("utf-8"))
                if method == "POST" and url.endswith("/v1/buildUploadFiles"):
                    return upload_mod.HttpResponse(
                        201,
                        json.dumps(
                            {
                                "data": {
                                    "id": "buf-1",
                                    "attributes": {
                                        "uploadOperations": [
                                            {
                                                "method": "PUT",
                                                "url": "https://upload.example.com/1",
                                                "offset": 0,
                                                "length": split_idx,
                                                "requestHeaders": [{"name": "Content-Type", "value": "application/octet-stream"}],
                                            },
                                            {
                                                "method": "PUT",
                                                "url": "https://upload.example.com/2",
                                                "offset": split_idx,
                                                "length": len(ipa_raw) - split_idx,
                                                "requestHeaders": [{"name": "Content-Type", "value": "application/octet-stream"}],
                                            },
                                        ]
                                    },
                                }
                            }
                        ).encode("utf-8"),
                    )
                if method == "PUT" and url.startswith("https://upload.example.com/"):
                    uploaded_chunks.append(body or b"")
                    return upload_mod.HttpResponse(200, b"")
                if method == "PATCH" and url.endswith("/v1/buildUploadFiles/buf-1"):
                    commit_payloads.append(json.loads((body or b"{}").decode("utf-8")))
                    return upload_mod.HttpResponse(200, json.dumps({"data": {"id": "buf-1"}}).encode("utf-8"))
                if method == "GET" and url.endswith("/v1/buildUploads/bu-1"):
                    poll_count += 1
                    state = "AWAITING_UPLOAD" if poll_count == 1 else "PROCESSING"
                    return upload_mod.HttpResponse(
                        200,
                        json.dumps({"data": {"id": "bu-1", "attributes": {"state": {"state": state}}}}).encode("utf-8"),
                    )
                raise AssertionError(f"Unexpected request: {method} {url}")

            client = upload_mod.AppStoreConnectClient(
                token="fake-jwt",
                request_fn=fake_request,
                sleep_fn=lambda _: None,
            )
            upload_id, final_state = client.upload_ipa(ipa_path, poll_seconds=30, poll_interval=1)
            self.assertEqual(upload_id, "bu-1")
            self.assertEqual(final_state, "PROCESSING")
            self.assertEqual(b"".join(uploaded_chunks), ipa_raw)
            self.assertEqual(
                commit_payloads[0]["data"]["attributes"]["sourceFileChecksums"]["file"]["hash"],
                expected_md5,
            )

    @unittest.skipUnless(HAS_JWT_CRYPTO, "PyJWT + cryptography not installed in this Python")
    def test_create_asc_jwt_es256(self) -> None:
        private_key = ec.generate_private_key(ec.SECP256R1())
        pem = private_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        ).decode("utf-8")
        token = upload_mod.create_asc_jwt("issuer-1", "KEYID123", pem, ttl_seconds=600, now=1700000000)
        header = jwt.get_unverified_header(token)
        claims = jwt.decode(
            token,
            private_key.public_key(),
            algorithms=["ES256"],
            audience="appstoreconnect-v1",
            options={"verify_exp": False},
        )
        self.assertEqual(header["kid"], "KEYID123")
        self.assertEqual(claims["iss"], "issuer-1")


if __name__ == "__main__":
    unittest.main()
