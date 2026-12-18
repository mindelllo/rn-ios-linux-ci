#!/opt/ios-ci/python-venv/bin/python
"""Validate Apple signing assets, stamp Xcode/SDK metadata, sign inside-out with rcodesign, and package an .ipa.

Supports React Native / Expo apps with zero, one, or multiple embedded app extensions (PlugIns/*.appex).
"""

from __future__ import annotations

import argparse
import base64
import binascii
import copy
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile


class SigningError(RuntimeError):
    """Raised when signing validation, code signing, or IPA packaging fails."""


@dataclass(frozen=True)
class ExtensionConfig:
    bundle_id: str
    profile_bytes: bytes
    entitlements_path: Path | None = None


def decode_base64_value(raw: str, *, label: str) -> bytes:
    cleaned = raw.strip()
    if not cleaned:
        raise SigningError(f"Empty base64 payload for {label}.")
    try:
        return base64.b64decode(cleaned, validate=True)
    except binascii.Error:
        try:
            return base64.b64decode("".join(cleaned.split()))
        except Exception as exc:
            raise SigningError(f"{label} is not valid base64.") from exc


def decode_base64_secret(env_name: str) -> bytes:
    raw = os.environ.get(env_name, "").strip()
    if not raw:
        raise SigningError(f"Missing required environment variable: {env_name}")
    return decode_base64_value(raw, label=env_name)


def extract_profile_plist(profile_bytes: bytes) -> dict:
    """Decode a CMS/PKCS#7 .mobileprovision payload into its parsed plist dictionary."""
    if not profile_bytes:
        raise SigningError("Provisioning profile payload is empty.")

    last_err = ""
    for subcmd in ("cms", "smime"):
        proc = subprocess.run(
            ["openssl", subcmd, "-verify", "-inform", "DER", "-noverify"],
            input=profile_bytes,
            capture_output=True,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout:
            try:
                parsed = plistlib.loads(proc.stdout)
            except Exception as exc:
                raise SigningError("Failed to parse decoded provisioning profile plist.") from exc
            if not isinstance(parsed, dict):
                raise SigningError("Decoded provisioning profile is not a plist dictionary.")
            return parsed
        last_err = proc.stderr.decode("utf-8", errors="replace").strip()

    raise SigningError(f"Failed to decode provisioning profile via OpenSSL: {last_err}")


def _normalize_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def validate_profile(
    profile: dict,
    *,
    expected_team: str,
    expected_bundle_id: str,
    required_app_groups: list[str] | None = None,
    label: str,
    now: datetime | None = None,
) -> dict:
    """Validate team, expiration, bundle ID, optional App Groups, and distribution flags on a provisioning profile."""
    teams = profile.get("TeamIdentifier") or []
    profile_team = teams[0] if isinstance(teams, list) and teams else ""
    if profile_team != expected_team:
        raise SigningError(
            f"{label} provisioning profile is for team '{profile_team}', expected '{expected_team}'."
        )

    exp_date = profile.get("ExpirationDate")
    if not isinstance(exp_date, datetime):
        raise SigningError(f"{label} provisioning profile is missing ExpirationDate.")
    current_time = _normalize_utc(now or datetime.now(timezone.utc))
    if _normalize_utc(exp_date) <= current_time:
        raise SigningError(
            f"{label} provisioning profile expired on {_normalize_utc(exp_date).isoformat()}."
        )

    entitlements = profile.get("Entitlements")
    if not isinstance(entitlements, dict):
        raise SigningError(f"{label} provisioning profile is missing Entitlements.")

    app_id = entitlements.get("application-identifier", "")
    expected_exact = f"{expected_team}.{expected_bundle_id}"
    expected_wildcard = f"{expected_team}.*"
    if app_id not in (expected_exact, expected_wildcard):
        raise SigningError(
            f"{label} provisioning profile application-identifier '{app_id}' does not match '{expected_bundle_id}'."
        )

    if required_app_groups:
        app_groups = entitlements.get("com.apple.security.application-groups") or []
        for group in required_app_groups:
            if not isinstance(app_groups, list) or group not in app_groups:
                raise SigningError(
                    f"{label} provisioning profile does not include required App Group '{group}'."
                )

    if entitlements.get("get-task-allow") is True:
        raise SigningError(
            f"{label} provisioning profile has get-task-allow=true (development profile); "
            "an App Store/distribution profile is required."
        )

    profile_uuid = profile.get("UUID")
    if not isinstance(profile_uuid, str) or not profile_uuid.strip():
        raise SigningError(f"{label} provisioning profile is missing UUID.")

    return profile


def validate_p12_certificate(p12_path: Path, password_file: Path, expected_team: str) -> str:
    """Validate that the .p12 opens with the password, contains a non-expired cert, and matches the team."""
    pkcs12_stdout: bytes | None = None
    last_err = ""
    for extra_args in ([], ["-legacy"]):
        proc = subprocess.run(
            [
                "openssl",
                "pkcs12",
                *extra_args,
                "-in",
                str(p12_path),
                "-passin",
                f"file:{password_file}",
                "-nokeys",
                "-clcerts",
            ],
            capture_output=True,
            check=False,
        )
        if proc.returncode == 0 and b"BEGIN CERTIFICATE" in proc.stdout:
            pkcs12_stdout = proc.stdout
            break
        last_err = proc.stderr.decode("utf-8", errors="replace").strip()

    if pkcs12_stdout is None:
        raise SigningError(
            "Could not extract signing certificate from APPLE_P12_BASE64 using APPLE_P12_PASSWORD."
            + (f" ({last_err})" if last_err else "")
        )

    x509_proc = subprocess.run(
        ["openssl", "x509", "-noout", "-subject", "-dates", "-checkend", "0"],
        input=pkcs12_stdout,
        capture_output=True,
        check=False,
    )
    if x509_proc.returncode != 0:
        raise SigningError("Signing certificate in APPLE_P12_BASE64 is expired or invalid.")

    cert_info = x509_proc.stdout.decode("utf-8", errors="replace")
    if expected_team not in cert_info:
        raise SigningError(
            f"Signing certificate in APPLE_P12_BASE64 does not reference configured team '{expected_team}'."
        )
    return cert_info.strip()


def _expand_prefix(value, team_prefix: str):
    if isinstance(value, str):
        return value.replace("$(AppIdentifierPrefix)", team_prefix).replace("$(TeamIdentifierPrefix)", team_prefix)
    if isinstance(value, list):
        return [_expand_prefix(item, team_prefix) for item in value]
    if isinstance(value, dict):
        return {k: _expand_prefix(v, team_prefix) for k, v in value.items()}
    return value


def build_distribution_entitlements(
    source_entitlements: dict,
    profile: dict,
    *,
    team_id: str,
    bundle_id: str,
) -> dict:
    """Merge project entitlements with distribution profile entitlements for App Store signing."""
    team_prefix = f"{team_id}."
    resolved = _expand_prefix(copy.deepcopy(source_entitlements), team_prefix)
    profile_entitlements = profile.get("Entitlements") or {}

    resolved["application-identifier"] = f"{team_id}.{bundle_id}"
    resolved["com.apple.developer.team-identifier"] = team_id
    resolved["get-task-allow"] = False

    if "beta-reports-active" in profile_entitlements:
        resolved["beta-reports-active"] = bool(profile_entitlements["beta-reports-active"])

    if "aps-environment" in profile_entitlements:
        resolved["aps-environment"] = profile_entitlements["aps-environment"]
    elif resolved.get("aps-environment") == "development":
        resolved["aps-environment"] = "production"

    cleaned: dict = {}
    for key, val in resolved.items():
        if isinstance(val, list) and len(val) == 0:
            continue
        cleaned[key] = val
    return cleaned


def resolve_darwin_sdk_bundle(explicit_path: Path | None = None) -> Path:
    """Locate the extracted darwin.artifactbundle used for Linux iOS builds."""
    if explicit_path is not None:
        candidate = explicit_path.expanduser().resolve()
        if candidate.is_dir():
            return candidate
        raise SigningError(f"Darwin SDK bundle not found at {candidate}")

    candidates: list[Path] = []
    for env_name in ("DARWIN_SDK_BUNDLE", "DARWIN_SDK"):
        raw = os.environ.get(env_name, "").strip()
        if raw:
            candidates.append(Path(raw).expanduser())

    candidates.append(Path.home() / ".swiftpm" / "swift-sdks" / "darwin.artifactbundle")
    ci_home = os.environ.get("IOS_CI_HOME", "/opt/ios-ci/home").strip()
    if ci_home:
        candidates.append(Path(ci_home) / ".swiftpm" / "swift-sdks" / "darwin.artifactbundle")
    xdg_config = os.environ.get("XDG_CONFIG_HOME", "").strip()
    if xdg_config:
        candidates.append(Path(xdg_config).expanduser() / "swiftpm" / "swift-sdks" / "darwin.artifactbundle")

    for candidate in candidates:
        if candidate.is_dir():
            return candidate

    checked = ", ".join(str(p) for p in candidates)
    raise SigningError(f"Could not locate darwin.artifactbundle (checked: {checked}).")


def format_dt_xcode(version: str) -> str:
    """Format an Xcode short version (e.g. '27.3' -> '2730', '27.3.1' -> '2731') as DTXcode."""
    clean = version.strip()
    if not re.fullmatch(r"\d+\.\d+(?:\.\d+)?", clean):
        raise SigningError(f"Invalid Xcode version '{version}' for DTXcode.")
    parts = [int(p) for p in clean.split(".")]
    major = parts[0]
    minor = parts[1]
    patch = parts[2] if len(parts) > 2 else 0
    if minor > 9 or patch > 9:
        raise SigningError(f"Xcode version '{version}' exceeds single-digit minor/patch for DTXcode.")
    return f"{major:02d}{minor}{patch}"


def read_sdk_build_metadata(sdk_bundle: Path) -> dict[str, str]:
    """Read Xcode and iPhoneOS SDK build metadata from the extracted darwin.artifactbundle."""
    sdk_dir = sdk_bundle / "Developer" / "Platforms" / "iPhoneOS.platform" / "Developer" / "SDKs" / "iPhoneOS.sdk"
    if not sdk_dir.is_dir():
        sdk_dir = sdk_bundle / "iPhoneOS.sdk"
    if not sdk_dir.is_dir():
        raise SigningError(f"iPhoneOS.sdk directory not found inside {sdk_bundle}")

    sdk_settings_path = sdk_dir / "SDKSettings.json"
    if not sdk_settings_path.is_file():
        raise SigningError(f"SDKSettings.json not found at {sdk_settings_path}")
    sdk_settings = json.loads(sdk_settings_path.read_text(encoding="utf-8"))
    sdk_version = str(sdk_settings.get("Version") or "").strip()
    sdk_canonical = str(sdk_settings.get("CanonicalName") or "").strip()
    if not sdk_version or not sdk_canonical:
        raise SigningError(f"SDKSettings.json at {sdk_settings_path} is missing Version or CanonicalName.")

    sys_ver_path = sdk_dir / "System" / "Library" / "CoreServices" / "SystemVersion.plist"
    if not sys_ver_path.is_file():
        raise SigningError(f"SystemVersion.plist not found at {sys_ver_path}")
    with sys_ver_path.open("rb") as f:
        sys_ver = plistlib.load(f)
    sdk_build = str(sys_ver.get("ProductBuildVersion") or "").strip()
    if not sdk_build:
        raise SigningError(f"SystemVersion.plist at {sys_ver_path} is missing ProductBuildVersion.")

    xcode_version = ""
    xcode_build = ""
    plist_candidates: list[Path] = [sdk_bundle / "version.plist"]
    for home_base in (Path.home(), Path(os.environ.get("IOS_CI_HOME", "/opt/ios-ci/home"))):
        plist_candidates.extend(sorted((home_base / ".cache" / "xtool").glob("darwin-*.xtoolsdk.version.plist")))

    for vp in plist_candidates:
        if vp.is_file():
            with vp.open("rb") as f:
                vdata = plistlib.load(f)
            xcode_version = str(vdata.get("CFBundleShortVersionString") or "").strip()
            xcode_build = str(vdata.get("ProductBuildVersion") or "").strip()
            if xcode_version and xcode_build:
                break

    if not xcode_version or not xcode_build:
        xcode_version = os.environ.get("XCODE_VERSION", "").strip()
        xcode_build = os.environ.get("XCODE_BUILD", "").strip()

    if not xcode_version or not xcode_build:
        raise SigningError(
            f"Could not determine Xcode version/build from {sdk_bundle / 'version.plist'}, "
            "xtool cache, or XCODE_VERSION/XCODE_BUILD."
        )

    return {
        "DTCompiler": "com.apple.compilers.llvm.clang.1_0",
        "DTPlatformName": "iphoneos",
        "DTPlatformVersion": sdk_version,
        "DTPlatformBuild": sdk_build,
        "DTSDKName": sdk_canonical,
        "DTSDKBuild": sdk_build,
        "DTXcode": format_dt_xcode(xcode_version),
        "DTXcodeBuild": xcode_build,
    }


def discover_app_extensions(app_path: Path) -> list[Path]:
    """Return sorted PlugIns/*.appex directories inside an .app bundle."""
    plugins_dir = app_path / "PlugIns"
    if not plugins_dir.is_dir():
        return []
    return sorted(p for p in plugins_dir.iterdir() if p.is_dir() and p.name.endswith(".appex"))


def stamp_bundle_build_metadata(
    app_path: Path,
    build_metadata: dict[str, str],
    *,
    team_id: str,
) -> tuple[dict, list[tuple[Path, dict]]]:
    """Stamp Xcode/SDK DT* keys and AppIdentifierPrefix into main app and every PlugIns/*.appex Info.plist."""
    main_plist = app_path / "Info.plist"
    if not main_plist.is_file():
        raise SigningError(f"Expected Info.plist not found at {main_plist}")

    def _stamp_one(plist_path: Path) -> dict:
        with plist_path.open("rb") as f:
            info = plistlib.load(f)
        info.update(build_metadata)
        if "AppIdentifierPrefix" in info:
            prefix_val = str(info.get("AppIdentifierPrefix") or "").strip()
            if not prefix_val or "$(" in prefix_val:
                info["AppIdentifierPrefix"] = f"{team_id}."
        with plist_path.open("wb") as f:
            plistlib.dump(info, f, fmt=plistlib.FMT_BINARY)
        return info

    app_info = _stamp_one(main_plist)
    ext_infos: list[tuple[Path, dict]] = []
    for appex in discover_app_extensions(app_path):
        ext_plist = appex / "Info.plist"
        if not ext_plist.is_file():
            raise SigningError(f"Expected extension Info.plist not found at {ext_plist}")
        ext_infos.append((appex, _stamp_one(ext_plist)))

    return app_info, ext_infos


def _has_arm64_capability(info: dict) -> bool:
    caps = info.get("UIRequiredDeviceCapabilities")
    if isinstance(caps, list):
        return "arm64" in caps
    if isinstance(caps, dict):
        return caps.get("arm64") is True
    return False


def validate_bundle_plists(
    app_info: dict,
    ext_infos: list[tuple[str, dict]] | None = None,
    *,
    expected_bundle_id: str | None = None,
    allow_beta_xcode: bool = False,
) -> None:
    """Validate main app and all embedded extension Info.plists."""
    app_id = str(app_info.get("CFBundleIdentifier") or "").strip()
    if not app_id:
        raise SigningError("Main app Info.plist is missing CFBundleIdentifier.")
    if expected_bundle_id and app_id != expected_bundle_id:
        raise SigningError(f"Main app CFBundleIdentifier is '{app_id}', expected '{expected_bundle_id}'.")

    bundles: list[tuple[str, dict]] = [("Main app", app_info)]
    if ext_infos:
        bundles.extend(ext_infos)

    for label, info in bundles:
        if not str(info.get("CFBundleIdentifier") or "").strip():
            raise SigningError(f"{label} Info.plist is missing CFBundleIdentifier.")
        if not info.get("CFBundleExecutable"):
            raise SigningError(f"{label} Info.plist is missing CFBundleExecutable.")
        if not info.get("CFBundleShortVersionString") or not info.get("CFBundleVersion"):
            raise SigningError(
                f"{label} Info.plist must define CFBundleShortVersionString and CFBundleVersion."
            )
        if not _has_arm64_capability(info):
            raise SigningError(
                f"{label} Info.plist must include 'arm64' in UIRequiredDeviceCapabilities."
            )
        if info.get("DTPlatformName") != "iphoneos":
            raise SigningError(
                f"{label} Info.plist DTPlatformName must be 'iphoneos' (got: {info.get('DTPlatformName')!r})."
            )
        if not str(info.get("DTSDKName") or "").startswith("iphoneos"):
            raise SigningError(
                f"{label} Info.plist DTSDKName must start with 'iphoneos' (got: {info.get('DTSDKName')!r})."
            )
        for key in ("DTPlatformBuild", "DTSDKBuild"):
            if not str(info.get(key) or "").strip():
                raise SigningError(f"{label} Info.plist is missing non-empty {key}.")
        dt_xcode = str(info.get("DTXcode") or "").strip()
        if not dt_xcode.isdigit():
            raise SigningError(
                f"{label} Info.plist DTXcode must be numeric digits (got: {dt_xcode!r})."
            )
        dt_xcode_build = str(info.get("DTXcodeBuild") or "").strip()
        if not dt_xcode_build:
            raise SigningError(f"{label} Info.plist is missing non-empty DTXcodeBuild.")
        if not allow_beta_xcode and re.search(r"[a-z]$", dt_xcode_build):
            raise SigningError(
                f"{label} Info.plist DTXcodeBuild '{dt_xcode_build}' appears to be a beta/seed Xcode build."
            )

    for label, ext_info in ext_infos or []:
        if app_info.get("CFBundleShortVersionString") != ext_info.get("CFBundleShortVersionString"):
            raise SigningError(
                f"CFBundleShortVersionString mismatch between main app "
                f"({app_info.get('CFBundleShortVersionString')}) and {label} "
                f"({ext_info.get('CFBundleShortVersionString')})."
            )
        if str(app_info.get("CFBundleVersion")) != str(ext_info.get("CFBundleVersion")):
            raise SigningError(
                f"CFBundleVersion mismatch between main app "
                f"({app_info.get('CFBundleVersion')}) and {label} "
                f"({ext_info.get('CFBundleVersion')})."
            )
        for key in ("DTXcode", "DTXcodeBuild", "DTPlatformBuild", "DTSDKBuild"):
            if str(app_info.get(key)) != str(ext_info.get(key)):
                raise SigningError(
                    f"{key} mismatch between main app ({app_info.get(key)}) "
                    f"and {label} ({ext_info.get(key)})."
                )


def parse_extension_spec(spec: str) -> ExtensionConfig:
    """Parse '<bundle_id>:env:<ENV_VAR>[:<entitlements_path>]' or '<bundle_id>:file:<PATH>[:<entitlements_path>]'."""
    parts = spec.split(":", 3)
    if len(parts) < 3 or parts[1] not in ("env", "file"):
        raise SigningError(
            f"Invalid --extension spec '{spec}'. Expected "
            "'<bundle_id>:env:<ENV_VAR>[:<entitlements_path>]' or "
            "'<bundle_id>:file:<PATH>[:<entitlements_path>]'."
        )
    bundle_id = parts[0].strip()
    source_kind = parts[1]
    source_ref = parts[2].strip()
    ent_raw = parts[3].strip() if len(parts) == 4 else ""

    if not bundle_id or not source_ref:
        raise SigningError(f"Invalid --extension spec '{spec}': bundle ID and profile source must be non-empty.")

    if source_kind == "env":
        profile_bytes = decode_base64_secret(source_ref)
    else:
        prof_path = Path(source_ref).expanduser()
        if not prof_path.is_file():
            raise SigningError(f"Extension profile file not found for {bundle_id}: {prof_path}")
        profile_bytes = prof_path.read_bytes()

    ent_path = Path(ent_raw).expanduser() if ent_raw else None
    if ent_path is not None and not ent_path.is_file():
        raise SigningError(f"Extension entitlements file not found for {bundle_id}: {ent_path}")

    return ExtensionConfig(
        bundle_id=bundle_id,
        profile_bytes=profile_bytes,
        entitlements_path=ent_path,
    )


def load_extension_configs_from_json_env(env_name: str) -> dict[str, ExtensionConfig]:
    """Load extension provisioning profiles from a JSON env var.

    Supported shapes:
      { "com.example.app.ext": "<base64-mobileprovision>" }
      { "com.example.app.ext": { "profile_base64": "<b64>", "entitlements": "path/to/file.entitlements" } }
    """
    raw = os.environ.get(env_name, "").strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise SigningError(f"Environment variable {env_name} is not valid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise SigningError(f"Environment variable {env_name} must be a JSON object mapping bundle IDs to profiles.")

    configs: dict[str, ExtensionConfig] = {}
    for bundle_id, entry in parsed.items():
        if not isinstance(bundle_id, str) or not bundle_id.strip():
            raise SigningError(f"Invalid bundle ID key in {env_name}: {bundle_id!r}")
        ent_path: Path | None = None
        if isinstance(entry, str):
            profile_bytes = decode_base64_value(entry, label=f"{env_name}[{bundle_id}]")
        elif isinstance(entry, dict):
            b64 = str(entry.get("profile_base64") or "").strip()
            profile_bytes = decode_base64_value(b64, label=f"{env_name}[{bundle_id}].profile_base64")
            ent_str = str(entry.get("entitlements") or "").strip()
            if ent_str:
                ent_path = Path(ent_str).expanduser()
                if not ent_path.is_file():
                    raise SigningError(f"Entitlements file not found for {bundle_id}: {ent_path}")
        else:
            raise SigningError(f"Invalid entry for '{bundle_id}' in {env_name}: expected string or object.")
        configs[bundle_id.strip()] = ExtensionConfig(
            bundle_id=bundle_id.strip(),
            profile_bytes=profile_bytes,
            entitlements_path=ent_path,
        )
    return configs


def _auto_detect_main_entitlements(app_path: Path, explicit_path: Path | None) -> Path | None:
    if explicit_path is not None:
        if not explicit_path.is_file():
            raise SigningError(f"Main entitlements file not found at {explicit_path}")
        return explicit_path

    stem = app_path.stem
    for base in (Path.cwd() / "ios", app_path.parents[4] if len(app_path.parents) >= 5 else None):
        if base is None:
            continue
        candidate = base / stem / f"{stem}.entitlements"
        if candidate.is_file():
            return candidate
    return None


def _run_checked(cmd: list[str], *, context: str) -> None:
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise SigningError(f"{context} failed (exit {proc.returncode}): {detail}")


def _resolve_rcodesign(explicit_bin: str | None) -> str:
    if explicit_bin:
        return explicit_bin
    found = shutil.which("rcodesign")
    if found:
        return found
    for candidate in (
        Path.home() / ".local" / "bin" / "rcodesign",
        Path(os.environ.get("IOS_CI_HOME", "/opt/ios-ci/home")) / ".local" / "bin" / "rcodesign",
    ):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    raise SigningError("rcodesign executable not found on PATH.")


def resolve_macho_executable(target: Path) -> Path:
    """Resolve the Mach-O binary path for a file or iOS bundle (.app, .appex, .framework)."""
    if target.is_file():
        return target
    if not target.is_dir():
        raise SigningError(f"Signed target not found for verification: {target}")

    executable_name = ""
    info_plist = target / "Info.plist"
    if info_plist.is_file():
        with info_plist.open("rb") as f:
            info = plistlib.load(f)
        executable_name = str(info.get("CFBundleExecutable") or "").strip()

    if not executable_name:
        executable_name = target.stem

    exe_path = target / executable_name
    if not exe_path.is_file():
        raise SigningError(
            f"Mach-O executable '{executable_name}' not found inside bundle {target}"
        )
    return exe_path


def sign_bundle_inside_out(
    *,
    app_path: Path,
    main_profile_bytes: bytes,
    p12_bytes: bytes,
    p12_password: str,
    main_entitlements: dict,
    extensions_to_sign: list[tuple[Path, bytes, dict]],
    rcodesign_bin: str,
) -> None:
    """Embed provisioning profiles and sign frameworks -> extensions -> main app with rcodesign."""
    (app_path / "embedded.mobileprovision").write_bytes(main_profile_bytes)
    for appex_path, ext_profile_bytes, _ in extensions_to_sign:
        (appex_path / "embedded.mobileprovision").write_bytes(ext_profile_bytes)

    with tempfile.TemporaryDirectory(prefix="ios-ci-sign-") as tmp_dir_str:
        tmp_dir = Path(tmp_dir_str)
        os.chmod(tmp_dir, 0o700)

        p12_file = tmp_dir / "dist.p12"
        p12_file.write_bytes(p12_bytes)
        os.chmod(p12_file, 0o600)

        pw_file = tmp_dir / "p12.pass"
        pw_file.write_text(p12_password, encoding="utf-8")
        os.chmod(pw_file, 0o600)

        main_ent_file = tmp_dir / "main-entitlements.plist"
        with main_ent_file.open("wb") as f:
            plistlib.dump(main_entitlements, f, fmt=plistlib.FMT_XML)

        team_id = main_entitlements["com.apple.developer.team-identifier"]
        validate_p12_certificate(p12_file, pw_file, team_id)

        frameworks_dir = app_path / "Frameworks"
        signed_nested: list[Path] = []
        if frameworks_dir.is_dir():
            for item in sorted(frameworks_dir.iterdir()):
                if item.name.endswith(".framework") or item.name.endswith(".dylib"):
                    _run_checked(
                        [
                            rcodesign_bin,
                            "sign",
                            "--p12-file",
                            str(p12_file),
                            "--p12-password-file",
                            str(pw_file),
                            str(item),
                        ],
                        context=f"Sign nested binary {item.name}",
                    )
                    signed_nested.append(item)

        signed_appexes: list[Path] = []
        for idx, (appex_path, _, ext_entitlements) in enumerate(extensions_to_sign):
            ext_ent_file = tmp_dir / f"ext-{idx}-entitlements.plist"
            with ext_ent_file.open("wb") as f:
                plistlib.dump(ext_entitlements, f, fmt=plistlib.FMT_XML)
            _run_checked(
                [
                    rcodesign_bin,
                    "sign",
                    "--p12-file",
                    str(p12_file),
                    "--p12-password-file",
                    str(pw_file),
                    "--entitlements-xml-file",
                    str(ext_ent_file),
                    str(appex_path),
                ],
                context=f"Sign {appex_path.name}",
            )
            signed_appexes.append(appex_path)

        _run_checked(
            [
                rcodesign_bin,
                "sign",
                "--shallow",
                "--p12-file",
                str(p12_file),
                "--p12-password-file",
                str(pw_file),
                "--entitlements-xml-file",
                str(main_ent_file),
                str(app_path),
            ],
            context=f"Sign {app_path.name}",
        )

        for target in [*signed_nested, *signed_appexes, app_path]:
            if target.is_dir():
                code_resources = target / "_CodeSignature" / "CodeResources"
                if not code_resources.is_file():
                    raise SigningError(
                        f"Missing _CodeSignature/CodeResources after signing {target.name}"
                    )
            macho_path = resolve_macho_executable(target)
            _run_checked(
                [rcodesign_bin, "verify", str(macho_path)],
                context=f"Verify signature for {target.name}",
            )


def package_ipa(app_path: Path, output_ipa: Path) -> None:
    """Package a signed .app bundle into Payload/<app_name>.app inside an .ipa zip archive."""
    output_ipa = output_ipa.resolve()
    output_ipa.parent.mkdir(parents=True, exist_ok=True)
    if output_ipa.exists():
        output_ipa.unlink()

    with tempfile.TemporaryDirectory(prefix="ios-ci-ipa-") as tmp_dir_str:
        payload_dir = Path(tmp_dir_str) / "Payload"
        payload_dir.mkdir(parents=True, exist_ok=True)
        shutil.copytree(app_path, payload_dir / app_path.name, symlinks=True)

        proc = subprocess.run(
            ["zip", "-qr", "-y", str(output_ipa), "Payload"],
            cwd=tmp_dir_str,
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise SigningError(f"Failed to zip IPA: {(proc.stderr or proc.stdout).strip()}")

    if not output_ipa.is_file() or output_ipa.stat().st_size == 0:
        raise SigningError(f"Generated IPA is missing or empty at {output_ipa}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Validate, stamp, sign, and package an iOS .ipa on Linux.")
    parser.add_argument("--app-path", type=Path, required=True, help="Path to built Release .app bundle")
    parser.add_argument("--output-ipa", type=Path, default=Path("ios/build/export/app.ipa"))
    parser.add_argument("--expected-bundle-id", default=None)
    parser.add_argument("--main-profile-env", default="APPLE_MOBILEPROVISION_BASE64")
    parser.add_argument("--main-profile-file", type=Path, default=None)
    parser.add_argument("--main-entitlements", type=Path, default=None)
    parser.add_argument(
        "--extension",
        action="append",
        default=[],
        help="Extension signing spec: '<bundle_id>:env:<ENV_VAR>[:<entitlements_path>]' or 'file:<PATH>' (repeatable)",
    )
    parser.add_argument(
        "--extension-profiles-json-env",
        default="APPLE_EXTENSION_PROFILES_JSON",
        help="Env var containing JSON map of extension bundle IDs to base64 profiles (default: APPLE_EXTENSION_PROFILES_JSON)",
    )
    parser.add_argument(
        "--require-app-group",
        action="append",
        default=[],
        help="Require an App Group identifier in the main (and extension) provisioning profile (repeatable)",
    )
    parser.add_argument("--allow-beta-xcode", action="store_true")
    parser.add_argument("--sdk-bundle", type=Path, default=None)
    parser.add_argument("--rcodesign-bin", default=None)
    args = parser.parse_args(argv)

    app_path = args.app_path.resolve()
    if not app_path.is_dir():
        raise SigningError(f"Built .app bundle not found at {app_path}")

    team_id = os.environ.get("APPLE_DEVELOPMENT_TEAM_ID", "").strip()
    if not team_id:
        raise SigningError("Missing required environment variable: APPLE_DEVELOPMENT_TEAM_ID")

    p12_password = os.environ.get("APPLE_P12_PASSWORD", "")
    if not p12_password:
        raise SigningError("Missing required environment variable: APPLE_P12_PASSWORD")

    p12_bytes = decode_base64_secret("APPLE_P12_BASE64")
    if args.main_profile_file is not None:
        if not args.main_profile_file.is_file():
            raise SigningError(f"Main provisioning profile file not found: {args.main_profile_file}")
        main_profile_bytes = args.main_profile_file.read_bytes()
    else:
        main_profile_bytes = decode_base64_secret(args.main_profile_env)

    ext_configs = load_extension_configs_from_json_env(args.extension_profiles_json_env)
    for spec in args.extension:
        cfg = parse_extension_spec(spec)
        ext_configs[cfg.bundle_id] = cfg

    sdk_bundle = resolve_darwin_sdk_bundle(args.sdk_bundle)
    build_metadata = read_sdk_build_metadata(sdk_bundle)
    app_info, ext_infos = stamp_bundle_build_metadata(app_path, build_metadata, team_id=team_id)
    validate_bundle_plists(
        app_info,
        [(p.name, info) for p, info in ext_infos],
        expected_bundle_id=args.expected_bundle_id,
        allow_beta_xcode=args.allow_beta_xcode,
    )

    main_bundle_id = str(app_info["CFBundleIdentifier"])
    main_profile = validate_profile(
        extract_profile_plist(main_profile_bytes),
        expected_team=team_id,
        expected_bundle_id=main_bundle_id,
        required_app_groups=args.require_app_group,
        label="Main app",
    )

    main_ent_path = _auto_detect_main_entitlements(app_path, args.main_entitlements)
    src_main_ent: dict = {}
    if main_ent_path is not None:
        with main_ent_path.open("rb") as f:
            src_main_ent = plistlib.load(f)

    dist_main_ent = build_distribution_entitlements(
        src_main_ent,
        main_profile,
        team_id=team_id,
        bundle_id=main_bundle_id,
    )

    extensions_to_sign: list[tuple[Path, bytes, dict]] = []
    for appex_path, ext_info in ext_infos:
        ext_bundle_id = str(ext_info["CFBundleIdentifier"])
        if ext_bundle_id not in ext_configs:
            raise SigningError(
                f"Embedded extension '{appex_path.name}' ({ext_bundle_id}) has no provisioning profile configured. "
                f"Pass --extension '{ext_bundle_id}:env:<VAR>[:<entitlements>]' or set {args.extension_profiles_json_env}."
            )
        ext_cfg = ext_configs[ext_bundle_id]
        ext_profile = validate_profile(
            extract_profile_plist(ext_cfg.profile_bytes),
            expected_team=team_id,
            expected_bundle_id=ext_bundle_id,
            required_app_groups=args.require_app_group,
            label=appex_path.name,
        )
        src_ext_ent: dict = {}
        if ext_cfg.entitlements_path is not None:
            with ext_cfg.entitlements_path.open("rb") as f:
                src_ext_ent = plistlib.load(f)
        dist_ext_ent = build_distribution_entitlements(
            src_ext_ent,
            ext_profile,
            team_id=team_id,
            bundle_id=ext_bundle_id,
        )
        extensions_to_sign.append((appex_path, ext_cfg.profile_bytes, dist_ext_ent))

    rcodesign_bin = _resolve_rcodesign(args.rcodesign_bin)
    sign_bundle_inside_out(
        app_path=app_path,
        main_profile_bytes=main_profile_bytes,
        p12_bytes=p12_bytes,
        p12_password=p12_password,
        main_entitlements=dist_main_ent,
        extensions_to_sign=extensions_to_sign,
        rcodesign_bin=rcodesign_bin,
    )
    package_ipa(app_path, args.output_ipa)

    print(
        f"Signed and packaged IPA: {args.output_ipa} "
        f"({main_bundle_id} {app_info['CFBundleShortVersionString']} / {app_info['CFBundleVersion']}, "
        f"{len(extensions_to_sign)} extension(s), "
        f"DTXcode={app_info['DTXcode']} {app_info['DTXcodeBuild']}, "
        f"{app_info['DTSDKName']} {app_info['DTSDKBuild']})"
    )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SigningError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        raise SystemExit(1)
