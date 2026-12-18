#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

IMAGE="${IOS_CI_IMAGE:-}"
TAG="${IOS_CI_TAG:-ubuntu26.04-swift6.4}"
OMARCHY_REF="${OMARCHY_REF:-7ca15300e5e27f6b60cf9b811f9899731edac7b2}"
IOS_CI_VERSION="${IOS_CI_VERSION:-0.1.0}"
XCODE_XIP="${XCODE_XIP:-}"
NO_PUSH=false

usage() {
  cat <<'EOF'
Usage: ./build-and-push.sh --xcode-xip <path> [options]

Builds a private, self-contained Ubuntu 26.04 Docker image for building, signing,
and publishing React Native / Expo iOS apps on Linux. The Xcode .xip archive is
mounted via BuildKit bind mount and is never stored in any Docker image layer.

Options:
  --xcode-xip <path>     Path to Xcode_27.x.xip (or set XCODE_XIP env var)
  --image <name>         Target image repository (e.g. ghcr.io/<org>/rn-ios-linux-ci)
                         Required when pushing; defaults to 'rn-ios-linux-ci' with --no-push
  --tag <tag>            Target image tag (default: ubuntu26.04-swift6.4)
  --omarchy-ref <ref>    Git branch/tag/SHA for omarchy-apple-dev (default: pinned SHA)
  --version <ver>        Value baked into IOS_CI_VERSION (default: 0.1.0)
  --no-push              Build and verify locally without pushing to a registry
  -h, --help             Show this help message

Note: Publish built images to a private container registry.
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --xcode-xip)
      [[ $# -ge 2 ]] || { echo "Error: --xcode-xip requires a file path." >&2; exit 1; }
      XCODE_XIP="$2"; shift 2 ;;
    --image)
      [[ $# -ge 2 ]] || { echo "Error: --image requires an image name." >&2; exit 1; }
      IMAGE="$2"; shift 2 ;;
    --tag)
      [[ $# -ge 2 ]] || { echo "Error: --tag requires a tag." >&2; exit 1; }
      TAG="$2"; shift 2 ;;
    --omarchy-ref)
      [[ $# -ge 2 ]] || { echo "Error: --omarchy-ref requires a git ref." >&2; exit 1; }
      OMARCHY_REF="$2"; shift 2 ;;
    --version)
      [[ $# -ge 2 ]] || { echo "Error: --version requires a version string." >&2; exit 1; }
      IOS_CI_VERSION="$2"; shift 2 ;;
    --no-push)
      NO_PUSH=true; shift ;;
    -h|--help)
      usage; exit 0 ;;
    *)
      echo "Unknown option: $1" >&2
      usage >&2
      exit 1 ;;
  esac
done

if ! command -v docker >/dev/null 2>&1; then
  echo "Error: docker CLI not found on PATH." >&2
  exit 1
fi

if [[ -z "$XCODE_XIP" || ! -f "$XCODE_XIP" ]]; then
  echo "Error: Xcode .xip archive not found." >&2
  echo "Pass --xcode-xip /path/to/Xcode_27.x.xip (or set XCODE_XIP)." >&2
  exit 1
fi

if [[ -z "$IMAGE" ]]; then
  if [[ "$NO_PUSH" == true ]]; then
    IMAGE="rn-ios-linux-ci"
  else
    echo "Error: --image is required when pushing (e.g. --image ghcr.io/<org>/rn-ios-linux-ci)." >&2
    exit 1
  fi
fi

XIP_REALPATH="$(readlink -f "$XCODE_XIP")"
XIP_DIR="$(dirname "$XIP_REALPATH")"
XIP_BASENAME="$(basename "$XIP_REALPATH")"
FULL_IMAGE="${IMAGE}:${TAG}"

echo "Building ${FULL_IMAGE}"
echo "  Xcode .xip : ${XIP_REALPATH}"
echo "  omarchy ref: ${OMARCHY_REF}"
echo "  CLI version: ${IOS_CI_VERSION}"

DOCKER_BUILDKIT=1 docker build \
  --progress="${BUILDKIT_PROGRESS:-plain}" \
  -f "${SCRIPT_DIR}/Dockerfile" \
  --build-context "xcode_ctx=${XIP_DIR}" \
  --build-arg "XCODE_XIP_NAME=${XIP_BASENAME}" \
  --build-arg "OMARCHY_REF=${OMARCHY_REF}" \
  --build-arg "IOS_CI_VERSION=${IOS_CI_VERSION}" \
  -t "${FULL_IMAGE}" \
  "${SCRIPT_DIR}"

echo ""
echo "Running container smoke test with HOME=/tmp/fake-gh-home..."
docker run --rm -e HOME=/tmp/fake-gh-home "${FULL_IMAGE}" ios-ci verify

if [[ "$NO_PUSH" == true ]]; then
  echo ""
  echo "Build and verification succeeded (--no-push set; skipping docker push)."
  exit 0
fi

echo ""
echo "Pushing ${FULL_IMAGE}..."
docker push "${FULL_IMAGE}"

echo ""
echo "Push complete: ${FULL_IMAGE}"
echo ""
echo "IMPORTANT — verify registry privacy & Actions access:"
echo "  1. Confirm package visibility is set to Private"
echo "  2. Under 'Manage Actions access', grant Read access to each consumer repository"
