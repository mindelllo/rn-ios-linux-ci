#!/usr/bin/env bash
set -euo pipefail

BIN_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# shellcheck source=bin/ios-ci-env.sh
source "${BIN_DIR}/ios-ci-env.sh"

DEFAULT_SHIMS_DIR="${IOS_CI_SHIMS_DIR:-/opt/ios-ci/shims}"
if [[ ! -d "$DEFAULT_SHIMS_DIR" && -d "${BIN_DIR}/../shims" ]]; then
  DEFAULT_SHIMS_DIR="$(cd "${BIN_DIR}/../shims" && pwd)"
fi

PROJECT_DIR="${IOS_PROJECT_DIR:-$PWD}"
IOS_DIR="${IOS_DIR:-}"
WORKSPACE="${IOS_WORKSPACE:-}"
SCHEME="${IOS_SCHEME:-}"
CONFIGURATION="${IOS_CONFIGURATION:-Release}"
XCODEBUILD_ENGINE="${XCODEBUILD_ENGINE:-xcbuild}"
VERSION_NAME="${VERSION_NAME:-}"
BUILD_NUMBER="${BUILD_NUMBER:-}"
NO_VERSION_BUMP="${NO_VERSION_BUMP:-false}"
MAIN_PLIST="${IOS_MAIN_PLIST:-}"
EXTRA_PLISTS=()

if [[ -n "${IOS_EXTRA_PLISTS:-}" ]]; then
  IFS=',' read -r -a _env_extra_plists <<< "$IOS_EXTRA_PLISTS"
  for _p in "${_env_extra_plists[@]}"; do
    _trimmed="$(printf '%s' "$_p" | sed 's/^[[:space:]]*//; s/[[:space:]]*$//')"
    [[ -n "$_trimmed" ]] && EXTRA_PLISTS+=("$_trimmed")
  done
fi

usage() {
  cat <<'EOF'
Usage: ios-ci build [options]

Builds a React Native or Expo iOS app on Linux using omarchy-apple-dev.

Options:
  --project-dir <path>     Repository root directory (default: $PWD or IOS_PROJECT_DIR)
  --ios-dir <path>         iOS directory (default: <project-dir>/ios or IOS_DIR)
  --workspace <name|path>  .xcworkspace name or path (auto-detected if single workspace in ios/)
  --scheme <name>          Xcode scheme (defaults to workspace basename)
  --configuration <cfg>    Build configuration (default: Release)
  --engine <name>          Build engine: xcbuild or swiftbuild (default: xcbuild)
  --version-name <ver>     Explicit CFBundleShortVersionString (e.g. 1.1.0 or 2.0.0)
  --build-number <num>     Explicit positive integer CFBundleVersion
  --no-version-bump        Keep Info.plist versions untouched
  --main-plist <path>      Main app Info.plist (auto-detected if omitted)
  --extra-plist <path>     Additional Info.plist (e.g. app extension) to keep version-synced (repeatable)
  -h, --help               Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --project-dir) PROJECT_DIR="$2"; shift 2 ;;
    --ios-dir) IOS_DIR="$2"; shift 2 ;;
    --workspace) WORKSPACE="$2"; shift 2 ;;
    --scheme) SCHEME="$2"; shift 2 ;;
    --configuration) CONFIGURATION="$2"; shift 2 ;;
    --engine) XCODEBUILD_ENGINE="$2"; shift 2 ;;
    --version-name) VERSION_NAME="$2"; shift 2 ;;
    --build-number) BUILD_NUMBER="$2"; shift 2 ;;
    --no-version-bump) NO_VERSION_BUMP=true; shift ;;
    --main-plist) MAIN_PLIST="$2"; shift 2 ;;
    --extra-plist) EXTRA_PLISTS+=("$2"); shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *)
      echo "Error: unknown option '$1'." >&2
      usage >&2
      exit 1
      ;;
  esac
done

PROJECT_DIR="$(cd "$PROJECT_DIR" && pwd)"
IOS_DIR="${IOS_DIR:-${PROJECT_DIR}/ios}"
SHIMS_DIR="$DEFAULT_SHIMS_DIR"
PLISTBUDDY="${SHIMS_DIR}/PlistBuddy"

resolve_path() {
  local p="$1"
  if [[ "$p" = /* ]]; then
    printf '%s\n' "$p"
  elif [[ -e "${PROJECT_DIR}/${p}" ]]; then
    printf '%s\n' "${PROJECT_DIR}/${p}"
  else
    printf '%s\n' "${IOS_DIR}/${p}"
  fi
}

detect_workspace() {
  if [[ -n "$WORKSPACE" ]]; then
    if [[ "$WORKSPACE" = /* ]]; then
      printf '%s\n' "$WORKSPACE"
    elif [[ -d "${IOS_DIR}/${WORKSPACE}" ]]; then
      printf '%s\n' "${IOS_DIR}/${WORKSPACE}"
    elif [[ -d "${PROJECT_DIR}/${WORKSPACE}" ]]; then
      printf '%s\n' "${PROJECT_DIR}/${WORKSPACE}"
    else
      echo "Error: workspace '${WORKSPACE}' not found under ${IOS_DIR} or ${PROJECT_DIR}." >&2
      return 1
    fi
    return 0
  fi

  local found=()
  while IFS= read -r ws; do
    [[ -n "$ws" ]] && found+=("$ws")
  done < <(find "$IOS_DIR" -maxdepth 1 -type d -name '*.xcworkspace' | sort)

  if [[ ${#found[@]} -eq 1 ]]; then
    printf '%s\n' "${found[0]}"
    return 0
  elif [[ ${#found[@]} -eq 0 ]]; then
    echo "Error: no .xcworkspace found in ${IOS_DIR}. Pass --workspace explicitly." >&2
    return 1
  else
    echo "Error: multiple .xcworkspace directories found in ${IOS_DIR}: ${found[*]}. Pass --workspace explicitly." >&2
    return 1
  fi
}

detect_main_plist() {
  local scheme_name="$1"
  if [[ -n "$MAIN_PLIST" ]]; then
    resolve_path "$MAIN_PLIST"
    return 0
  fi

  if [[ -f "${IOS_DIR}/${scheme_name}/Info.plist" ]]; then
    printf '%s\n' "${IOS_DIR}/${scheme_name}/Info.plist"
    return 0
  fi

  local candidates=()
  while IFS= read -r plist; do
    [[ -n "$plist" ]] && candidates+=("$plist")
  done < <(
    find "$IOS_DIR" -maxdepth 3 -type f -name 'Info.plist' \
      -not -path "${IOS_DIR}/Pods/*" \
      -not -path "${IOS_DIR}/build/*" \
      -not -path "*Tests*" \
      -not -path "*Extension*" \
      -not -path "*.app/*" \
      -not -path "*.appex/*" \
      | sort
  )

  if [[ ${#candidates[@]} -eq 1 ]]; then
    printf '%s\n' "${candidates[0]}"
    return 0
  fi

  echo "Error: could not auto-detect main app Info.plist under ${IOS_DIR} (found: ${candidates[*]:-none}). Pass --main-plist explicitly." >&2
  return 1
}

bump_patch_version() {
  local version="$1"
  if [[ "$version" =~ ^([0-9]+)\.([0-9]+)\.([0-9]+)$ ]]; then
    local major="${BASH_REMATCH[1]}"
    local minor="${BASH_REMATCH[2]}"
    local patch=$((10#${BASH_REMATCH[3]} + 1))
    printf '%s.%s.%s\n' "$major" "$minor" "$patch"
    return 0
  fi
  if [[ "$version" =~ ^([0-9]+)\.([0-9]+)$ ]]; then
    printf '%s.%s.1\n' "${BASH_REMATCH[1]}" "${BASH_REMATCH[2]}"
    return 0
  fi
  echo "Error: cannot auto-increment non-numeric CFBundleShortVersionString '${version}'. Provide --version-name explicitly." >&2
  return 1
}

resolve_and_apply_versions() {
  local main_plist="$1"
  shift
  local target_plists=("$main_plist" "$@")

  local current_short current_build
  current_short="$("$PLISTBUDDY" -c "Print :CFBundleShortVersionString" "$main_plist")"
  current_build="$("$PLISTBUDDY" -c "Print :CFBundleVersion" "$main_plist" 2>/dev/null || echo "0")"

  if ! [[ "$current_build" =~ ^[0-9]+$ ]]; then
    echo "Error: existing CFBundleVersion in ${main_plist} is not numeric (${current_build})." >&2
    return 1
  fi

  if [[ "$NO_VERSION_BUMP" == "true" && -z "$VERSION_NAME" && -z "$BUILD_NUMBER" ]]; then
    echo "Keeping existing iOS version (--no-version-bump): ${current_short} (${current_build})"
    RESOLVED_VERSION="$current_short"
    RESOLVED_BUILD="$current_build"
    UPDATED_PLISTS=("${target_plists[@]}")
    return 0
  fi

  local resolved_version
  if [[ -n "$VERSION_NAME" ]]; then
    resolved_version="${VERSION_NAME#v}"
    if ! [[ "$resolved_version" =~ ^[0-9]+(\.[0-9]+){1,2}$ ]]; then
      echo "Error: VERSION_NAME must match X.Y or X.Y.Z (got: ${VERSION_NAME})." >&2
      return 1
    fi
  elif [[ "$NO_VERSION_BUMP" == "true" ]]; then
    resolved_version="$current_short"
  else
    resolved_version="$(bump_patch_version "$current_short")"
  fi

  if [[ -z "$resolved_version" ]]; then
    echo "Error: resolved CFBundleShortVersionString is empty." >&2
    return 1
  fi

  local resolved_build
  if [[ -n "$BUILD_NUMBER" ]]; then
    if ! [[ "$BUILD_NUMBER" =~ ^[1-9][0-9]*$ ]]; then
      echo "Error: BUILD_NUMBER must be a positive integer (got: ${BUILD_NUMBER})." >&2
      return 1
    fi
    resolved_build="$BUILD_NUMBER"
  elif [[ "$NO_VERSION_BUMP" == "true" ]]; then
    resolved_build="$current_build"
  else
    resolved_build=$((current_build + 1))
  fi

  echo "Applying iOS version: ${resolved_version} (${resolved_build})"
  for plist in "${target_plists[@]}"; do
    if [[ ! -f "$plist" ]]; then
      echo "Error: Info.plist not found at ${plist}." >&2
      return 1
    fi
    "$PLISTBUDDY" -c "Set :CFBundleShortVersionString ${resolved_version}" "$plist"
    "$PLISTBUDDY" -c "Set :CFBundleVersion ${resolved_build}" "$plist"
  done

  RESOLVED_VERSION="$resolved_version"
  RESOLVED_BUILD="$resolved_build"
  UPDATED_PLISTS=("${target_plists[@]}")
}

uses_expo() {
  local pkg_json="${PROJECT_DIR}/package.json"
  [[ -f "$pkg_json" ]] && grep -q '"expo"' "$pkg_json"
}

uses_codegen() {
  local pods_pbx="${IOS_DIR}/Pods/Pods.xcodeproj/project.pbxproj"
  [[ -f "$pods_pbx" ]] && grep -qE 'ReactCodegen|\.\./build/generated/ios' "$pods_pbx"
}

pods_need_install() {
  if [[ ! -d "${IOS_DIR}/Pods/Pods.xcodeproj" ]] \
    || [[ ! -f "${IOS_DIR}/Pods/Manifest.lock" ]] \
    || [[ ! -f "${IOS_DIR}/Podfile.lock" ]] \
    || ! cmp -s "${IOS_DIR}/Podfile.lock" "${IOS_DIR}/Pods/Manifest.lock" \
    || [[ "${IOS_DIR}/Podfile" -nt "${IOS_DIR}/Pods/Manifest.lock" ]]; then
    return 0
  fi

  if uses_expo; then
    local expo_provider=""
    expo_provider="$(find "${IOS_DIR}/Pods/Target Support Files" -maxdepth 2 -type f -name 'ExpoModulesProvider.swift' 2>/dev/null | head -n1 || true)"
    if [[ -z "$expo_provider" ]]; then
      return 0
    fi
  fi

  if uses_codegen; then
    if [[ ! -f "${IOS_DIR}/build/generated/ios/ReactCodegen.podspec" ]] \
      || [[ ! -f "${IOS_DIR}/build/generated/ios/RCTAppDependencyProvider.mm" ]] \
      || [[ ! -d "${IOS_DIR}/build/generated/ios/react/renderer/components" ]]; then
      return 0
    fi
  fi

  return 1
}

find_linux_hermesc() {
  local candidates=(
    "${PROJECT_DIR}/node_modules/react-native/sdks/hermesc/linux64-bin/hermesc"
    "${PROJECT_DIR}/node_modules/hermes-compiler/hermesc/linux64-bin/hermesc"
  )
  for c in "${candidates[@]}"; do
    if [[ -x "$c" ]]; then
      printf '%s\n' "$c"
      return 0
    fi
  done
  return 1
}

hermes_enabled() {
  local props="${IOS_DIR}/Podfile.properties.json"
  if [[ -f "$props" ]] && grep -qE '"expo\.jsEngine"\s*:\s*"jsc"' "$props"; then
    return 1
  fi
  local podfile="${IOS_DIR}/Podfile"
  if [[ -f "$podfile" ]] && grep -qE ':hermes_enabled\s*=>\s*false' "$podfile"; then
    return 1
  fi
  return 0
}

write_xcode_env_local() {
  local node_bin hermesc_bin="" status_msg
  node_bin="$(command -v node || true)"
  if [[ -z "$node_bin" || ! -x "$node_bin" ]]; then
    echo "Error: node binary not found on PATH." >&2
    exit 1
  fi

  if hermesc_bin="$(find_linux_hermesc 2>/dev/null)"; then
    {
      printf 'export NODE_BINARY=%q\n' "$node_bin"
      printf 'export HERMES_CLI_PATH=%q\n' "$hermesc_bin"
    } > "${IOS_DIR}/.xcode.env.local"
    status_msg="Configured ${IOS_DIR}/.xcode.env.local (NODE_BINARY + Linux HERMES_CLI_PATH)."
  elif hermes_enabled; then
    echo "Error: Linux hermesc binary not found under node_modules. Ensure 'npm ci' completed or disable Hermes." >&2
    exit 1
  else
    printf 'export NODE_BINARY=%q\n' "$node_bin" > "${IOS_DIR}/.xcode.env.local"
    status_msg="Configured ${IOS_DIR}/.xcode.env.local (NODE_BINARY; Hermes disabled)."
  fi

  echo "$status_msg"
}

apply_repo_shims_and_patches() {
  local shim_xcrun="${SHIMS_DIR}/xcrun"
  local shim_cc="${SHIMS_DIR}/clang-darwin-cc"
  local shim_pb="${SHIMS_DIR}/PlistBuddy"
  local target_shims_dir="${OMARCHY_APPLE_DEV_DIR}/cocoapods/shims"

  if [[ -d "$target_shims_dir" ]]; then
    [[ -x "$shim_xcrun" ]] && ln -sfn "$shim_xcrun" "${target_shims_dir}/xcrun"
    [[ -x "$shim_pb" ]] && ln -sfn "$shim_pb" "${target_shims_dir}/PlistBuddy"
  fi

  local patcher="${SHIMS_DIR}/patch-omarchy.py"
  if [[ -f "$patcher" ]]; then
    python3 "$patcher" "$OMARCHY_APPLE_DEV_DIR"
  fi
}

fix_pods_support_scripts() {
  local support_dir="${IOS_DIR}/Pods/Target Support Files"
  if [[ -d "$support_dir" ]]; then
    while IFS= read -r script; do
      if [[ "$(head -n 1 "$script" 2>/dev/null || true)" == "#!/bin/sh" ]]; then
        sed -i '1s|^#!/bin/sh$|#!/usr/bin/env bash|' "$script"
      fi
      if grep -q '/usr/bin/codesign' "$script" 2>/dev/null; then
        sed -i 's|/usr/bin/codesign|codesign|g' "$script"
      fi
    done < <(find "$support_dir" -type f -name '*.sh' 2>/dev/null || true)
  fi
}

fix_rn_linux_scripts() {
  local rn_script="${PROJECT_DIR}/node_modules/react-native/scripts/react_native_pods_utils/script_phases.sh"
  if [[ -f "$rn_script" ]] && grep -q '/bin/cp -R -X ' "$rn_script" 2>/dev/null; then
    sed -i 's|/bin/cp -R -X |/bin/cp -R |g' "$rn_script"
  fi

  local rn_screens_header="${PROJECT_DIR}/node_modules/react-native-screens/ios/RNSScreenStackHeaderConfig.mm"
  if [[ -f "$rn_screens_header" ]] && grep -q 'static constexpr auto DEFAULT_TITLE_' "$rn_screens_header" 2>/dev/null; then
    sed -i 's/static constexpr auto DEFAULT_TITLE_/static NSNumber *const DEFAULT_TITLE_/g' "$rn_screens_header"
  fi
}

main() {
  if [[ "$XCODEBUILD_ENGINE" != "xcbuild" && "$XCODEBUILD_ENGINE" != "swiftbuild" ]]; then
    echo "Error: XCODEBUILD_ENGINE must be 'xcbuild' or 'swiftbuild' (got: ${XCODEBUILD_ENGINE})." >&2
    exit 1
  fi

  ulimit -n 65536 2>/dev/null || echo "Warning: could not raise nofile ulimit to 65536"

  if [[ ! -d "$OMARCHY_APPLE_DEV_DIR" || ! -x "${OMARCHY_APPLE_DEV_DIR}/linux-bin/xcodebuild" ]]; then
    echo "Error: omarchy-apple-dev Linux xcodebuild not found under ${OMARCHY_APPLE_DEV_DIR}." >&2
    exit 1
  fi

  if [[ ! -x "$PLISTBUDDY" ]]; then
    echo "Error: PlistBuddy shim not found at ${PLISTBUDDY}." >&2
    exit 1
  fi

  local workspace_path workspace_name scheme_name main_plist_path
  workspace_path="$(detect_workspace)"
  workspace_name="$(basename "$workspace_path")"
  scheme_name="${SCHEME:-${workspace_name%.xcworkspace}}"
  main_plist_path="$(detect_main_plist "$scheme_name")"

  local resolved_extra_plists=()
  for ep in "${EXTRA_PLISTS[@]}"; do
    resolved_extra_plists+=("$(resolve_path "$ep")")
  done

  apply_repo_shims_and_patches
  resolve_and_apply_versions "$main_plist_path" "${resolved_extra_plists[@]}"

  if pods_need_install; then
    local pod_bin="${OMARCHY_APPLE_DEV_DIR}/cocoapods/bin/pod"
    if [[ ! -x "$pod_bin" ]]; then
      echo "Error: omarchy-apple-dev CocoaPods wrapper not found at ${pod_bin}." >&2
      exit 1
    fi
    echo "Installing CocoaPods dependencies in ${IOS_DIR}..."
    local pod_args=()
    if [[ "$(id -u)" -eq 0 ]]; then
      pod_args+=(--allow-root)
    fi
    (cd "$IOS_DIR" && "$pod_bin" install "${pod_args[@]}")
  else
    echo "CocoaPods dependencies are up to date (ios/Pods)."
  fi

  write_xcode_env_local
  fix_pods_support_scripts
  fix_rn_linux_scripts

  local derived_data="${IOS_DIR}/build/${XCODEBUILD_ENGINE}"
  echo "Building ${scheme_name} (${CONFIGURATION}, engine=${XCODEBUILD_ENGINE}) for iOS on Linux..."
  (
    cd "$IOS_DIR"
    XCODEBUILD_ENGINE="$XCODEBUILD_ENGINE" "${OMARCHY_APPLE_DEV_DIR}/linux-bin/xcodebuild" \
      -workspace "$workspace_name" \
      -scheme "$scheme_name" \
      -configuration "$CONFIGURATION" \
      -sdk iphoneos \
      -destination 'generic/platform=iOS' \
      -derivedDataPath "$derived_data" \
      build
  )

  local products_dir="${derived_data}/Build/Products/${CONFIGURATION}-iphoneos"
  local app_path="${products_dir}/${scheme_name}.app"
  if [[ ! -d "$app_path" ]]; then
    app_path="$(find "$products_dir" -maxdepth 2 -type d -name '*.app' 2>/dev/null | head -n1 || true)"
  fi
  if [[ -z "$app_path" || ! -d "$app_path" ]]; then
    echo "Error: built .app bundle not found under ${products_dir}." >&2
    exit 1
  fi

  if [[ "$CONFIGURATION" == *Release* && ! -f "${app_path}/main.jsbundle" ]]; then
    echo "Error: expected Release bundle artifact missing: ${app_path}/main.jsbundle" >&2
    exit 1
  fi

  if hermes_enabled && [[ ! -d "${app_path}/Frameworks/hermes.framework" ]]; then
    echo "Warning: hermes.framework not found at ${app_path}/Frameworks/hermes.framework (verify if Hermes is statically linked)." >&2
  fi

  # Ensure Debug Metro IP file is never shipped in Release builds
  if [[ "$CONFIGURATION" == *Release* ]]; then
    rm -f "${app_path}/ip.txt"
  fi

  echo "iOS build verified:"
  echo "  Workspace  : ${workspace_name}"
  echo "  Scheme     : ${scheme_name}"
  echo "  App bundle : ${app_path}"
  echo "  Version    : ${RESOLVED_VERSION} (${RESOLVED_BUILD})"

  if [[ -n "${GITHUB_OUTPUT:-}" ]]; then
    local rel_plists=()
    for plist in "${UPDATED_PLISTS[@]}"; do
      rel_plists+=("${plist#${PROJECT_DIR}/}")
    done
    {
      echo "version_name=${RESOLVED_VERSION}"
      echo "build_number=${RESOLVED_BUILD}"
      echo "app_path=${app_path}"
      echo "updated_plists=$(IFS=' '; echo "${rel_plists[*]}")"
    } >> "$GITHUB_OUTPUT"
  fi
}

if [[ "${BASH_SOURCE[0]}" == "${0}" ]]; then
  main "$@"
fi
