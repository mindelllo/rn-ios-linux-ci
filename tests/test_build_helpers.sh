#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck source=bin/ios-ci-build.sh
source "${REPO_ROOT}/bin/ios-ci-build.sh"

PLISTBUDDY="${REPO_ROOT}/shims/PlistBuddy"
tmp_root="$(mktemp -d)"
trap 'rm -rf "$tmp_root"' EXIT

PROJECT_DIR="${tmp_root}/app"
IOS_DIR="${PROJECT_DIR}/ios"
mkdir -p \
  "${IOS_DIR}/ExampleApp.xcworkspace" \
  "${IOS_DIR}/ExampleApp" \
  "${IOS_DIR}/WidgetExtension" \
  "${IOS_DIR}/Pods/Pods.xcodeproj" \
  "${IOS_DIR}/Pods/Target Support Files/Pods-ExampleApp" \
  "${IOS_DIR}/build/generated/ios/react/renderer/components"

echo '{"dependencies": {"react-native": "0.79.0"}}' > "${PROJECT_DIR}/package.json"
touch "${IOS_DIR}/Podfile" "${IOS_DIR}/Podfile.lock" "${IOS_DIR}/Pods/Manifest.lock"
echo "// dummy" > "${IOS_DIR}/Pods/Pods.xcodeproj/project.pbxproj"

cat > "${IOS_DIR}/ExampleApp/Info.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>CFBundleShortVersionString</key><string>1.2.3</string>
  <key>CFBundleVersion</key><string>10</string>
</dict></plist>
PLIST
cp "${IOS_DIR}/ExampleApp/Info.plist" "${IOS_DIR}/WidgetExtension/Info.plist"

# 1. Workspace and main Info.plist auto-detection
WORKSPACE=""
MAIN_PLIST=""
ws="$(detect_workspace)"
test "$(basename "$ws")" = "ExampleApp.xcworkspace"
mp="$(detect_main_plist "ExampleApp")"
test "$mp" = "${IOS_DIR}/ExampleApp/Info.plist"

# 2. Automatic patch + build bump across main and extension plist
VERSION_NAME=""; BUILD_NUMBER=""; NO_VERSION_BUMP=false
resolve_and_apply_versions "$mp" "${IOS_DIR}/WidgetExtension/Info.plist"
test "$RESOLVED_VERSION" = "1.2.4"
test "$RESOLVED_BUILD" = "11"
test "$("$PLISTBUDDY" -c "Print :CFBundleShortVersionString" "${IOS_DIR}/WidgetExtension/Info.plist")" = "1.2.4"
test "$("$PLISTBUDDY" -c "Print :CFBundleVersion" "${IOS_DIR}/WidgetExtension/Info.plist")" = "11"

# 3. Explicit minor bump with leading 'v'
VERSION_NAME="v1.3.0"; BUILD_NUMBER="25"; NO_VERSION_BUMP=false
resolve_and_apply_versions "$mp" "${IOS_DIR}/WidgetExtension/Info.plist"
test "$RESOLVED_VERSION" = "1.3.0"
test "$RESOLVED_BUILD" = "25"

# 4. --no-version-bump preserves versions
VERSION_NAME=""; BUILD_NUMBER=""; NO_VERSION_BUMP=true
resolve_and_apply_versions "$mp" "${IOS_DIR}/WidgetExtension/Info.plist"
test "$RESOLVED_VERSION" = "1.3.0"
test "$RESOLVED_BUILD" = "25"

# 5. Reject invalid 4-part version string
if (VERSION_NAME="1.3.0.25"; BUILD_NUMBER=""; NO_VERSION_BUMP=false; resolve_and_apply_versions "$mp") 2>/dev/null; then
  echo "FAIL: 4-part version should have been rejected" >&2
  exit 1
fi

# 6. pods_need_install: plain RN without Expo or Codegen -> up to date (return 1)
if pods_need_install; then
  echo "FAIL: plain RN pods should be up to date" >&2
  exit 1
fi

# 7. pods_need_install: Expo app missing ExpoModulesProvider.swift -> needs install (return 0)
echo '{"dependencies": {"expo": "~53.0.0", "react-native": "0.79.0"}}' > "${PROJECT_DIR}/package.json"
if ! pods_need_install; then
  echo "FAIL: Expo app without ExpoModulesProvider.swift should trigger pod install" >&2
  exit 1
fi
touch "${IOS_DIR}/Pods/Target Support Files/Pods-ExampleApp/ExpoModulesProvider.swift"
if pods_need_install; then
  echo "FAIL: Expo app with ExpoModulesProvider.swift should be up to date" >&2
  exit 1
fi

# 8. pods_need_install: Codegen target missing generated files -> needs install (return 0)
echo "ReactCodegen" > "${IOS_DIR}/Pods/Pods.xcodeproj/project.pbxproj"
if ! pods_need_install; then
  echo "FAIL: Codegen project without generated files should trigger pod install" >&2
  exit 1
fi
touch "${IOS_DIR}/build/generated/ios/ReactCodegen.podspec" "${IOS_DIR}/build/generated/ios/RCTAppDependencyProvider.mm"
if pods_need_install; then
  echo "FAIL: Codegen project with generated files should be up to date" >&2
  exit 1
fi

# 9. write_xcode_env_local produces valid shell exports without status text
mkdir -p "${tmp_root}/bin" "${PROJECT_DIR}/node_modules/react-native/sdks/hermesc/linux64-bin"
printf '#!/usr/bin/env bash\nexit 0\n' > "${tmp_root}/bin/node"
printf '#!/usr/bin/env bash\nexit 0\n' > "${PROJECT_DIR}/node_modules/react-native/sdks/hermesc/linux64-bin/hermesc"
chmod +x "${tmp_root}/bin/node" "${PROJECT_DIR}/node_modules/react-native/sdks/hermesc/linux64-bin/hermesc"
write_env_out="$(PATH="${tmp_root}/bin:${PATH}" write_xcode_env_local)"
printf '%s\n' "$write_env_out" | grep -q "Configured ${IOS_DIR}/.xcode.env.local"
bash -n "${IOS_DIR}/.xcode.env.local"
if grep -q "Configured " "${IOS_DIR}/.xcode.env.local"; then
  echo "FAIL: .xcode.env.local must not contain status log text" >&2
  exit 1
fi
bash -c 'set -euo pipefail; source "$1"; test -x "$NODE_BINARY"; test -x "$HERMES_CLI_PATH"' _ "${IOS_DIR}/.xcode.env.local"

echo "test_build_helpers.sh OK"
