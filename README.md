# React Native iOS CI for Linux (Ubuntu 26.04)

Self-contained **Linux (Ubuntu 26.04)** Docker CI image builder, embedded CLI (`ios-ci`), and reusable GitHub Actions workflow to **build, sign, package, and upload React Native and Expo iOS apps to TestFlight** — with no macOS runner required.

Built on top of [`joshuaswarren/omarchy-apple-dev`](https://github.com/joshuaswarren/omarchy-apple-dev), Swift 6.4, CocoaPods, `rcodesign`, and the App Store Connect Build Uploads API v4.

> This repository contains only the build scripts, shims, Dockerfile, and workflows. Provide your own `Xcode.xip` at build time and publish the resulting image to your private container registry.

---

## What is inside the container

Everything needed to build, sign, and publish iOS apps on Linux is baked into `/opt/ios-ci/`:

- `/opt/ios-ci/bin/ios-ci` — unified CLI (`verify`, `build`, `sign`, `upload`, `release`)
- `/opt/ios-ci/bin/ios-ci-env.sh` — sets up `$HOME` symlinks and `PATH` for GitHub Actions `container:` jobs
- `/opt/ios-ci/bin/ios-ci-build.sh` — auto-detects workspace/scheme/`Info.plist`, bumps version, installs Pods (with Expo & React Native Codegen awareness), configures Linux `hermesc`, and runs Release `xcodebuild`
- `/opt/ios-ci/bin/ios-ci-sign.py` — stamps real Xcode/SDK `DT*` metadata & `AppIdentifierPrefix`, validates `.p12` / `.mobileprovision` for **0, 1, or N** app extensions, rejects beta Xcode build strings, signs inside-out with `rcodesign`, verifies Mach-O signatures, and packages `.ipa`
- `/opt/ios-ci/bin/ios-ci-upload.py` — uploads `.ipa` to TestFlight via App Store Connect Build Uploads API v4 (`PyJWT` ES256)
- `/opt/ios-ci/shims/` — Linux stand-ins for `xcrun`, `clang-darwin-cc`, `PlistBuddy`, and `patch-omarchy.py` (applied once at image build time)
- `/etc/gitconfig` configured with `safe.directory '*'` so Git works inside GitHub Actions `container:` jobs even when `HOME` is overridden

---

## 1. Build your own private CI image

Download a **stable (non-beta) `Xcode_27.x.xip`** matching Swift 6.4 from [Apple Developer Downloads](https://developer.apple.com/download/all/), log into your private container registry, and run:

```bash
# Example: build, smoke-test, and push to a PRIVATE GHCR package
echo "$GHCR_TOKEN" | docker login ghcr.io -u YOUR_USER --password-stdin

./build-and-push.sh \
  --xcode-xip /path/to/Xcode_27.3.xip \
  --image ghcr.io/your-org/rn-ios-linux-ci \
  --tag ubuntu26.04-swift6.4
```

To build and verify locally without pushing:

```bash
./build-and-push.sh --xcode-xip /path/to/Xcode_27.3.xip --no-push
```

> The `.xip` is passed through a BuildKit bind mount (`--build-context xcode_ctx=...`), so the raw archive is never stored in any Docker image layer.

### Recommended private image-builder repository pattern

If you want to automate image builds for both CI and DevContainers, create a **private** repository containing your image-builder workflow (and private shims/archives if applicable) and invoke `./build-and-push.sh` from a self-hosted runner — see [examples/private-image-builder.yml](examples/private-image-builder.yml).

After pushing to GHCR:
1. Open **Package settings** and confirm **Visibility** is **Private**.
2. Under **Manage Actions access**, grant **Read** access to each consumer repository.

---

## 2. Use the Reusable GitHub Actions Workflow

### Simple React Native / Expo app (no extensions)

See [examples/workflow-simple-rn.yml](examples/workflow-simple-rn.yml):

```yaml
jobs:
  release-ios:
    permissions:
      contents: write
      packages: read
    uses: mindelllo/rn-ios-linux-ci/.github/workflows/ios-release.yml@main
    with:
      image: ghcr.io/your-org/rn-ios-linux-ci:ubuntu26.04-swift6.4
      version_name: ${{ inputs.version_name }}
      build_number: ${{ inputs.build_number }}
    secrets: inherit
```

### App with App Extensions and App Groups

See [examples/workflow-with-extensions.yml](examples/workflow-with-extensions.yml). Provide extension provisioning profiles via the `APPLE_EXTENSION_PROFILES_JSON` secret:

```json
{
  "com.example.app.widget": {
    "profile_base64": "<base64-encoded App Store .mobileprovision>",
    "entitlements": "ios/WidgetExtension/WidgetExtension.entitlements"
  }
}
```

### Required secrets

| Secret | Required | Description |
| :--- | :---: | :--- |
| `APPLE_P12_BASE64` | Yes | **Apple Distribution** certificate + private key (`.p12`, base64) |
| `APPLE_P12_PASSWORD` | Yes | Password for the `.p12` |
| `APPLE_MOBILEPROVISION_BASE64` | Yes | App Store Distribution provisioning profile for the main app (base64) |
| `APPLE_DEVELOPMENT_TEAM_ID` | Yes | 10-character Apple Developer Team ID |
| `APPLE_EXTENSION_PROFILES_JSON` | If app has extensions | JSON map of extension bundle ID → base64 profile (or `{ profile_base64, entitlements }`) |
| `APPLE_ISSUER_ID` | If uploading | App Store Connect API Issuer ID |
| `APPLE_API_KEY_ID` | If uploading | App Store Connect API Key ID |
| `APPLE_API_PRIVATE_KEY` | If uploading | App Store Connect `.p8` private key (PEM or base64) |
| `REGISTRY_USERNAME` / `REGISTRY_PASSWORD` | Optional | Override default `github.actor` / `github.token` when pulling the private image |

---

## 3. Use the `ios-ci` CLI directly inside the container

Every script is on `PATH` inside the container, so you can use it in any CI system or locally:

```bash
# 1. Verify toolchain, Darwin SDK, and Xcode metadata plists
ios-ci verify

# 2. Build Release .app (auto-detects workspace, scheme, Info.plist, Expo, Codegen, Hermes)
ios-ci build \
  --version-name 1.1.0 \
  --build-number 42

# 3. Stamp DT* metadata, validate profiles/p12, sign inside-out, and package .ipa
ios-ci sign \
  --app-path ios/build/xcbuild/Build/Products/Release-iphoneos/MyApp.app \
  --output-ipa ios/build/export/MyApp.ipa \
  --extension com.example.app.widget:env:WIDGET_PROFILE_BASE64:ios/WidgetExtension/WidgetExtension.entitlements \
  --require-app-group group.com.example.app

# 4. Upload to TestFlight
ios-ci upload --ipa-path ios/build/export/MyApp.ipa

# Or run all four steps at once:
ios-ci release --output-ipa ios/build/export/MyApp.ipa
```

Run `ios-ci <command> --help` for all supported flags.

---

## 4. Troubleshooting

- **TestFlight reports a "beta version of Xcode":** `ios-ci sign` reads `version.plist`, `SDKSettings.json`, and `SystemVersion.plist` from `darwin.artifactbundle` and stamps `DTXcode`, `DTXcodeBuild`, `DTPlatformBuild`, and `DTSDKBuild` into the app and every embedded extension. It fails fast if `DTXcodeBuild` ends in a lowercase letter (seed/beta Xcode). Rebuild your image with a final Release `Xcode.xip` from Apple.
- **TestFlight error `90502` (missing `arm64` in `UIRequiredDeviceCapabilities`):** add `UIRequiredDeviceCapabilities` with `arm64` to your extension's `Info.plist`. `ios-ci sign` catches this before signing.
- **TestFlight errors `90186` / `90062` (train closed / version must be higher):** leave `version_name` empty to auto-increment patch (and commit back to the branch), or pass a higher `version_name` (e.g., `1.1.0`).
- **Missing React Native Codegen files on cached CI runs:** always cache both `ios/Pods` and `ios/build/generated` together.

---

## 5. Development and tests

```bash
bash -n build-and-push.sh bin/ios-ci bin/ios-ci-env.sh bin/ios-ci-build.sh shims/xcrun shims/clang-darwin-cc
ruby -ryaml -e 'Dir[".github/workflows/*.yml", "examples/*.yml"].sort.each { |f| YAML.load_file(f) }'
python3 -m unittest discover -s tests -v
bash tests/test_build_helpers.sh
```

## License

MIT — see [LICENSE](LICENSE).
