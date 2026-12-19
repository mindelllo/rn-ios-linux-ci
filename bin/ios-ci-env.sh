#!/usr/bin/env bash
# Configure PATH and $HOME symlinks for the self-contained React Native iOS Linux CI container.
# Supports being sourced (to export environment variables) or executed with --verify.

_ios_ci_is_sourced=0
if [[ "${BASH_SOURCE[0]}" != "${0}" ]]; then
  _ios_ci_is_sourced=1
fi

if [[ "$_ios_ci_is_sourced" -eq 0 ]]; then
  set -euo pipefail
fi

export SWIFT_HOME="${SWIFT_HOME:-/opt/swift}"
export IOS_CI_ROOT="${IOS_CI_ROOT:-/opt/ios-ci}"
export IOS_CI_HOME="${IOS_CI_HOME:-${IOS_CI_ROOT}/home}"
export IOS_CI_SHIMS_DIR="${IOS_CI_SHIMS_DIR:-${IOS_CI_ROOT}/shims}"
export OMARCHY_APPLE_DEV_DIR="${OMARCHY_APPLE_DEV_DIR:-${IOS_CI_HOME}/.local/share/omarchy-apple-dev}"
export IOS_CI_PYTHON="${IOS_CI_PYTHON:-${IOS_CI_ROOT}/python-venv/bin/python}"

_ios_ci_link_dir() {
  local target="$1"
  local link_path="$2"
  if [[ ! -e "$target" ]]; then
    return 0
  fi
  mkdir -p "$(dirname "$link_path")"
  if [[ -L "$link_path" ]]; then
    local current_target
    current_target="$(readlink "$link_path" || true)"
    if [[ "$current_target" == "$target" ]]; then
      return 0
    fi
    ln -sfn "$target" "$link_path"
    return 0
  fi
  if [[ -d "$link_path" ]]; then
    if [[ -z "$(ls -A "$link_path" 2>/dev/null)" ]]; then
      rmdir "$link_path"
      ln -s "$target" "$link_path"
    else
      echo "Warning: ${link_path} exists and is non-empty; keeping existing directory instead of linking to ${target}." >&2
    fi
    return 0
  fi
  if [[ ! -e "$link_path" ]]; then
    ln -s "$target" "$link_path"
  fi
}

_ios_ci_setup_home_links() {
  if [[ -n "${HOME:-}" && -d "$IOS_CI_HOME" && "$HOME" != "$IOS_CI_HOME" ]]; then
    _ios_ci_link_dir "${IOS_CI_HOME}/.xtool" "${HOME}/.xtool"
    _ios_ci_link_dir "${IOS_CI_HOME}/.swiftpm" "${HOME}/.swiftpm"
    _ios_ci_link_dir "${IOS_CI_HOME}/.local/share/omarchy-apple-dev" "${HOME}/.local/share/omarchy-apple-dev"
    if [[ -d "${IOS_CI_HOME}/.local/lib/omarchy-apple-dev" ]]; then
      _ios_ci_link_dir "${IOS_CI_HOME}/.local/lib/omarchy-apple-dev" "${HOME}/.local/lib/omarchy-apple-dev"
    fi
    if [[ -d "${IOS_CI_HOME}/.cache/xtool" ]]; then
      _ios_ci_link_dir "${IOS_CI_HOME}/.cache/xtool" "${HOME}/.cache/xtool"
    fi
  fi
}

_ios_ci_augment_path() {
  local extra_paths=(
    "${IOS_CI_ROOT}/bin"
    "${IOS_CI_SHIMS_DIR}"
    "${SWIFT_HOME}/usr/bin"
    "${OMARCHY_APPLE_DEV_DIR}/cocoapods/bin"
    "${IOS_CI_HOME}/.local/bin"
    "${OMARCHY_APPLE_DEV_DIR}/linux-bin"
  )

  local dir
  local joined=""
  for dir in "${extra_paths[@]}"; do
    if [[ -d "$dir" && ":${PATH}:" != *":${dir}:"* ]]; then
      joined="${joined:+${joined}:}${dir}"
    fi
  done
  if [[ -n "$joined" ]]; then
    export PATH="${joined}:${PATH}"
  fi
}

_ios_ci_find_tool() {
  local tool_name="$1"
  if command -v "$tool_name" >/dev/null 2>&1; then
    command -v "$tool_name"
    return 0
  fi
  if [[ -x "${IOS_CI_HOME}/.local/bin/${tool_name}" ]]; then
    echo "${IOS_CI_HOME}/.local/bin/${tool_name}"
    return 0
  fi
  if [[ -d "$OMARCHY_APPLE_DEV_DIR" || -d "${IOS_CI_HOME}/.local" ]]; then
    local found
    found="$(find "$OMARCHY_APPLE_DEV_DIR" "${IOS_CI_HOME}/.local" -maxdepth 5 \( -type f -o -type l \) -name "$tool_name" -executable 2>/dev/null | head -n1 || true)"
    if [[ -n "$found" ]]; then
      echo "$found"
      return 0
    fi
  fi
  return 1
}

_ios_ci_verify() {
  echo "=== React Native iOS Linux CI Toolchain Verification ==="
  local failures=0
  local tool_path

  if command -v ios-ci >/dev/null 2>&1; then
    echo "[OK] ios-ci: $(command -v ios-ci)"
  else
    echo "[FAIL] ios-ci CLI not found on PATH"
    failures=$((failures + 1))
  fi

  if [[ -d "$IOS_CI_SHIMS_DIR" && -x "${IOS_CI_SHIMS_DIR}/xcrun" && -x "${IOS_CI_SHIMS_DIR}/PlistBuddy" ]]; then
    echo "[OK] shims: ${IOS_CI_SHIMS_DIR}"
  else
    echo "[FAIL] shims missing under ${IOS_CI_SHIMS_DIR}"
    failures=$((failures + 1))
  fi

  if command -v node >/dev/null 2>&1 && command -v npm >/dev/null 2>&1; then
    echo "[OK] node: $(node --version) / npm: $(npm --version)"
  else
    echo "[FAIL] node or npm not found on PATH"
    failures=$((failures + 1))
  fi

  if command -v rev >/dev/null 2>&1; then
    echo "[OK] rev: $(command -v rev)"
  else
    echo "[FAIL] rev not found on PATH (install bsdextrautils)"
    failures=$((failures + 1))
  fi

  if command -v swift >/dev/null 2>&1; then
    echo "[OK] swift: $(swift --version | head -n1)"
  else
    echo "[FAIL] swift not found on PATH (expected in ${SWIFT_HOME}/usr/bin)"
    failures=$((failures + 1))
  fi

  if tool_path="$(_ios_ci_find_tool xtool)"; then
    echo "[OK] xtool: ${tool_path}"
  else
    echo "[FAIL] xtool not found"
    failures=$((failures + 1))
  fi

  if tool_path="$(_ios_ci_find_tool rcodesign)"; then
    echo "[OK] rcodesign: ${tool_path}"
  else
    echo "[FAIL] rcodesign not found"
    failures=$((failures + 1))
  fi

  local pod_wrapper="${OMARCHY_APPLE_DEV_DIR}/cocoapods/bin/pod"
  local pod_args=()
  if [[ "$(id -u)" -eq 0 ]]; then
    pod_args+=(--allow-root)
  fi
  if [[ -x "$pod_wrapper" ]] && "$pod_wrapper" --version "${pod_args[@]}" >/dev/null 2>&1; then
    echo "[OK] pod: ${pod_wrapper} ($("$pod_wrapper" --version "${pod_args[@]}" 2>/dev/null || echo 'version unknown'))"
  else
    echo "[FAIL] omarchy-apple-dev CocoaPods wrapper not ready at ${pod_wrapper}"
    failures=$((failures + 1))
  fi

  local xcodebuild_bin="${OMARCHY_APPLE_DEV_DIR}/linux-bin/xcodebuild"
  if [[ -x "$xcodebuild_bin" ]]; then
    local xb_ver
    xb_ver="$("$xcodebuild_bin" -version 2>/dev/null | tr '\n' ' ' | sed 's/ *$//' || true)"
    echo "[OK] xcodebuild: ${xcodebuild_bin}${xb_ver:+ (${xb_ver})}"
  else
    echo "[FAIL] xcodebuild not found at ${xcodebuild_bin}"
    failures=$((failures + 1))
  fi

  local sb_ver=""
  if [[ -f "${OMARCHY_APPLE_DEV_DIR}/swiftbuild/install.sh" ]] \
    && sb_ver="$(bash "${OMARCHY_APPLE_DEV_DIR}/swiftbuild/install.sh" --check 2>/dev/null)"; then
    echo "[OK] swiftbuild: ${sb_ver}"
  else
    echo "[FAIL] swiftbuild not installed"
    failures=$((failures + 1))
  fi

  local sdk_bundle=""
  local candidate_sdk
  for candidate_sdk in \
    "${HOME}/.swiftpm/swift-sdks/darwin.artifactbundle" \
    "${IOS_CI_HOME}/.swiftpm/swift-sdks/darwin.artifactbundle"; do
    if [[ -e "$candidate_sdk" ]]; then
      sdk_bundle="$candidate_sdk"
      break
    fi
  done
  if [[ -n "$sdk_bundle" ]] && swift sdk list 2>/dev/null | grep -qx darwin; then
    echo "[OK] Darwin SDK: ${sdk_bundle} (swift sdk list: darwin)"
    local iphone_sdk="${sdk_bundle}/Developer/Platforms/iPhoneOS.platform/Developer/SDKs/iPhoneOS.sdk"
    if [[ ! -d "$iphone_sdk" ]]; then
      iphone_sdk="${sdk_bundle}/iPhoneOS.sdk"
    fi
    if [[ -f "${sdk_bundle}/version.plist" && -f "${iphone_sdk}/SDKSettings.json" && -f "${iphone_sdk}/System/Library/CoreServices/SystemVersion.plist" ]]; then
      echo "[OK] Xcode/SDK metadata files present (version.plist, SDKSettings.json, SystemVersion.plist)"
    else
      echo "[FAIL] Missing Xcode/SDK metadata files inside ${sdk_bundle}"
      failures=$((failures + 1))
    fi
  else
    echo "[FAIL] Darwin SDK not resolved by swift sdk list or missing darwin.artifactbundle under ${HOME}/.swiftpm/swift-sdks"
    failures=$((failures + 1))
  fi

  if [[ -x "$IOS_CI_PYTHON" ]] && "$IOS_CI_PYTHON" -c 'import jwt, cryptography' >/dev/null 2>&1; then
    echo "[OK] python (ASC API): ${IOS_CI_PYTHON}"
  else
    echo "[FAIL] ${IOS_CI_PYTHON} missing PyJWT or cryptography"
    failures=$((failures + 1))
  fi

  if git config --system --get-all safe.directory 2>/dev/null | grep -qx '\*'; then
    echo "[OK] git system safe.directory: *"
  else
    echo "[WARN] git system safe.directory '*' is not configured in /etc/gitconfig"
  fi

  echo "======================================================="
  if [[ "$failures" -gt 0 ]]; then
    echo "Verification failed with ${failures} missing requirement(s)." >&2
    return 1
  fi
  echo "All iOS Linux CI toolchain checks passed."
}

_ios_ci_setup_home_links
_ios_ci_augment_path

if [[ "$_ios_ci_is_sourced" -eq 0 ]]; then
  case "${1:-}" in
    --verify)
      _ios_ci_verify
      ;;
    "")
      ;;
    *)
      echo "Usage: $0 [--verify]" >&2
      exit 1
      ;;
  esac
fi
