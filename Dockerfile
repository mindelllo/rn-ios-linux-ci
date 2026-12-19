# syntax=docker/dockerfile:1.7
FROM ubuntu:26.04

SHELL ["/bin/bash", "-euo", "pipefail", "-c"]

ARG NODE_VERSION=20.20.2
ARG SWIFT_VERSION=6.4.0
ARG COCOAPODS_VERSION=1.17.0
ARG OMARCHY_REF=7ca15300e5e27f6b60cf9b811f9899731edac7b2
ARG XCODE_XIP_NAME=Xcode.xip
ARG IOS_CI_VERSION=0.1.0

ENV DEBIAN_FRONTEND=noninteractive
ENV LANG=C.UTF-8
ENV LC_ALL=C.UTF-8
ENV SWIFT_HOME=/opt/swift
ENV IOS_CI_ROOT=/opt/ios-ci
ENV IOS_CI_HOME=/opt/ios-ci/home
ENV IOS_CI_SHIMS_DIR=/opt/ios-ci/shims
ENV IOS_CI_VERSION=${IOS_CI_VERSION}
ENV OMARCHY_APPLE_DEV_DIR=/opt/ios-ci/home/.local/share/omarchy-apple-dev
ENV IOS_CI_PYTHON=/opt/ios-ci/python-venv/bin/python
ENV PATH=${IOS_CI_ROOT}/bin:${IOS_CI_SHIMS_DIR}:${SWIFT_HOME}/usr/bin:${OMARCHY_APPLE_DEV_DIR}/cocoapods/bin:${IOS_CI_HOME}/.local/bin:${OMARCHY_APPLE_DEV_DIR}/linux-bin:${PATH}

# Install Ubuntu 26.04 system dependencies for iOS Linux compilation, signing, and packaging
RUN apt-get update -qq \
    && apt-get install -qq -y --no-install-recommends \
    binutils \
    bsdextrautils \
    build-essential \
    bzip2 \
    ca-certificates \
    cmake \
    cpio \
    curl \
    file \
    git \
    gnupg2 \
    jq \
    libc6-dev \
    libcurl4-openssl-dev \
    libedit2 \
    libffi-dev \
    libfuse3-dev \
    libbz2-dev \
    libgcc-15-dev \
    libheif-dev \
    libheif-examples \
    libicu-dev \
    libimobiledevice-dev \
    libimobiledevice-glue-dev \
    liblzma-dev \
    libncurses6 \
    libncursesw6 \
    libncurses-dev \
    libpython3-dev \
    libsqlite3-0 \
    libssl-dev \
    libstdc++-15-dev \
    libtinfo6 \
    libusbmuxd-dev \
    libxml2-dev \
    libyaml-dev \
    libz3-dev \
    llvm \
    ninja-build \
    openssl \
    patch \
    pkg-config \
    poppler-utils \
    procps \
    python3 \
    python3-venv \
    rsync \
    ruby-full \
    tzdata \
    unzip \
    xz-utils \
    zip \
    zlib1g-dev \
    zstd \
    && rm -rf /var/lib/apt/lists/* \
    && pkg-config --exists libimobiledevice-1.0 libimobiledevice-glue-1.0 \
    && grep -q "idevice_events_subscribe" /usr/include/libimobiledevice/libimobiledevice.h \
    && command -v rev >/dev/null

# Install Node.js 20 LTS into /usr/local
RUN ARCH=$(dpkg --print-architecture) \
    && if [ "$ARCH" = "arm64" ]; then \
      NODE_ARCH="arm64"; \
    else \
      NODE_ARCH="x64"; \
    fi \
    && curl -fsSL "https://nodejs.org/dist/v${NODE_VERSION}/node-v${NODE_VERSION}-linux-${NODE_ARCH}.tar.xz" -o /tmp/node.tar.xz \
    && tar -xJf /tmp/node.tar.xz -C /usr/local --strip-components=1 \
    && rm -f /tmp/node.tar.xz \
    && node --version \
    && npm --version

# Install Swift toolchain into /opt/swift (supports amd64 and arm64)
RUN ARCH=$(dpkg --print-architecture) \
    && if [ "$ARCH" = "arm64" ]; then \
      SWIFT_PLATFORM="ubuntu2604-aarch64"; \
      SWIFT_ARCHIVE="swift-${SWIFT_VERSION}-RELEASE-ubuntu26.04-aarch64.tar.gz"; \
    else \
      SWIFT_PLATFORM="ubuntu2604"; \
      SWIFT_ARCHIVE="swift-${SWIFT_VERSION}-RELEASE-ubuntu26.04.tar.gz"; \
    fi \
    && curl -fsSL "https://download.swift.org/swift-${SWIFT_VERSION}-release/${SWIFT_PLATFORM}/swift-${SWIFT_VERSION}-RELEASE/${SWIFT_ARCHIVE}" -o /tmp/swift.tar.gz \
    && mkdir -p "${SWIFT_HOME}" \
    && tar -xzf /tmp/swift.tar.gz --strip-components=1 -C "${SWIFT_HOME}" \
    && rm -f /tmp/swift.tar.gz \
    && "${SWIFT_HOME}/usr/bin/swift" --version

# Install system CocoaPods (omarchy-apple-dev also installs its Linux-shimmed CocoaPods wrapper)
RUN gem install --no-document cocoapods -v "${COCOAPODS_VERSION}" \
    && pod --version --allow-root

# Install minimal Python venv for App Store Connect API JWT signing and upload
RUN PYTHON_REAL=$(python3 -c 'import os,sys; print(os.path.realpath(sys.executable))') \
    && "${PYTHON_REAL}" -m venv "${IOS_CI_ROOT}/python-venv" \
    && "${IOS_CI_PYTHON}" -m pip install --no-cache-dir --upgrade pip \
    && "${IOS_CI_PYTHON}" -m pip install --no-cache-dir PyJWT cryptography \
    && "${IOS_CI_PYTHON}" -c 'import jwt, cryptography'

# Create dedicated non-root user iosci and IOS_CI_HOME directories for omarchy-apple-dev & CocoaPods
RUN mkdir -p \
        "${IOS_CI_HOME}/.local/bin" \
        "${IOS_CI_HOME}/.local/share" \
        "${IOS_CI_HOME}/.xtool" \
        "${IOS_CI_HOME}/.swiftpm" \
        "${IOS_CI_HOME}/.cache/xtool" \
        "${OMARCHY_APPLE_DEV_DIR}" \
    && useradd -M -d "${IOS_CI_HOME}" -s /bin/bash iosci \
    && chown -R iosci:iosci "${IOS_CI_ROOT}" \
    && if [ -d "${SWIFT_HOME}/usr/share/pm" ]; then chown -R iosci:iosci "${SWIFT_HOME}/usr/share/pm"; fi

USER iosci

# Layer A: Clone omarchy-apple-dev and install base toolchain (xtool, rcodesign) without .xip
RUN export HOME="${IOS_CI_HOME}" \
    && git -C "${OMARCHY_APPLE_DEV_DIR}" init \
    && git -C "${OMARCHY_APPLE_DEV_DIR}" remote add origin "https://github.com/joshuaswarren/omarchy-apple-dev.git" \
    && git -C "${OMARCHY_APPLE_DEV_DIR}" fetch --depth 1 origin "${OMARCHY_REF}" \
    && git -C "${OMARCHY_APPLE_DEV_DIR}" checkout --detach FETCH_HEAD \
    && cd "${OMARCHY_APPLE_DEV_DIR}" \
    && (OMARCHY_APPLE_COCOAPODS=0 ./install-toolchain.sh --user-only || true) \
    && test -x "${IOS_CI_HOME}/.local/bin/xtool" \
    && test -x "${IOS_CI_HOME}/.local/bin/rcodesign"

# Layer B: Install omarchy-apple-dev Linux CocoaPods wrapper, swiftbuild, and pre-build actool
RUN export HOME="${IOS_CI_HOME}" \
    && bash "${OMARCHY_APPLE_DEV_DIR}/cocoapods/install.sh" \
    && bash "${OMARCHY_APPLE_DEV_DIR}/swiftbuild/install.sh" \
    && (cd "${OMARCHY_APPLE_DEV_DIR}/tools/darwin-tools" && swift build -c release --product actool)

# Layer C: Extract Darwin SDK from Xcode.xip via BuildKit bind mount outside /tmp
# so the raw .xip archive is never stored in any Docker image layer.
RUN --mount=type=bind,from=xcode_ctx,source=.,target=/run/xcode-src,ro \
    XCODE_XIP_PATH="/run/xcode-src/${XCODE_XIP_NAME}" \
    && if [ ! -f "${XCODE_XIP_PATH}" ]; then \
        echo "Error: Xcode archive not found at ${XCODE_XIP_PATH}" >&2; \
        exit 1; \
    fi \
    && export HOME="${IOS_CI_HOME}" \
    && cd "${OMARCHY_APPLE_DEV_DIR}" \
    && OMARCHY_APPLE_COCOAPODS=0 XCODE_XIP="${XCODE_XIP_PATH}" ./install-toolchain.sh --user-only \
    && bash "${OMARCHY_APPLE_DEV_DIR}/swiftbuild/install.sh" \
    && swift sdk list | grep -qx darwin \
    && find "${IOS_CI_HOME}/.cache/xtool" -maxdepth 1 \( -name '*.xtoolsdk' -o -name '.build.*' \) -exec rm -rf {} + \
    && find /tmp -mindepth 1 -maxdepth 1 -user iosci -exec rm -rf {} +

USER root

# Copy embedded CLI scripts and Linux shims, then patch omarchy-apple-dev once at image build time
COPY bin/ "${IOS_CI_ROOT}/bin/"
COPY shims/ "${IOS_CI_SHIMS_DIR}/"
RUN chmod +x "${IOS_CI_ROOT}/bin/"* "${IOS_CI_SHIMS_DIR}/"* \
    && if [ -d "${OMARCHY_APPLE_DEV_DIR}/cocoapods/shims" ]; then \
         ln -sfn "${IOS_CI_SHIMS_DIR}/xcrun" "${OMARCHY_APPLE_DEV_DIR}/cocoapods/shims/xcrun"; \
         ln -sfn "${IOS_CI_SHIMS_DIR}/PlistBuddy" "${OMARCHY_APPLE_DEV_DIR}/cocoapods/shims/PlistBuddy"; \
       fi \
    && python3 "${IOS_CI_SHIMS_DIR}/patch-omarchy.py" "${OMARCHY_APPLE_DEV_DIR}" \
    && chmod -R a+rX "${IOS_CI_ROOT}" \
    && chmod -R a+rwX "${OMARCHY_APPLE_DEV_DIR}" \
    && mkdir -p /root/.local/share /root/.local/lib /root/.cache \
    && ln -sfn "${IOS_CI_HOME}/.swiftpm" /root/.swiftpm \
    && ln -sfn "${IOS_CI_HOME}/.xtool" /root/.xtool \
    && ln -sfn "${IOS_CI_HOME}/.cache/xtool" /root/.cache/xtool \
    && ln -sfn "${OMARCHY_APPLE_DEV_DIR}" /root/.local/share/omarchy-apple-dev \
    && if [ -d "${IOS_CI_HOME}/.local/lib/omarchy-apple-dev" ]; then ln -sfn "${IOS_CI_HOME}/.local/lib/omarchy-apple-dev" /root/.local/lib/omarchy-apple-dev; fi

# Write safe.directory to /etc/gitconfig so GitHub Actions container jobs work even when HOME is overridden
RUN git config --system --add safe.directory '*'

# Smoke-test embedded CLI, SDK metadata, and git system config with an overridden HOME
RUN HOME=/tmp/build-verify-home ios-ci verify \
    && HOME=/tmp/build-verify-home git config --system --get-all safe.directory | grep -qx '\*' \
    && rm -rf /tmp/build-verify-home
