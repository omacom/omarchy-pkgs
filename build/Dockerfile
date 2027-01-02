# ==============================================================================
# Omarchy Package Builder - Multi-Architecture
# Supports: x86_64 (Arch Linux) and aarch64 (Arch Linux ARM)
# ==============================================================================

# ------------------------------------------------------------------------------
# Stage 1: Bootstrap - Create base Arch/ALARM system from scratch
# ------------------------------------------------------------------------------
FROM docker.io/alpine:3.21 AS bootstrapper

ARG TARGETARCH
ARG BUILDPLATFORM
ARG MIRROR=edge

COPY pacstrap-docker /usr/local/bin/

RUN apk add --no-cache \
    pacman-makepkg \
    curl \
    bash \
    gnupg

# Map Docker TARGETARCH (amd64/arm64) to Arch naming (x86_64/aarch64)
# Create pacman.conf from scratch so we control it entirely
# x86_64 also gets [multilib]: recipes that ship 32-bit x86 code (lib32-*
# packages, and x86 guest drivers for FEX on Apple Silicon) build against it.
# It is listed after [extra], so [core] and [extra] still win any provider tie.
RUN mkdir -p /etc/pacman.d && \
    case "${TARGETARCH}" in \
    amd64) \
        echo "x86_64" > /tmp/arch && \
        REPOS="[core]\nInclude = /etc/pacman.d/mirrorlist\n\n[extra]\nInclude = /etc/pacman.d/mirrorlist\n\n[multilib]\nInclude = /etc/pacman.d/mirrorlist\n" ;; \
    arm64) \
        echo "aarch64" > /tmp/arch && \
        REPOS="[core]\nInclude = /etc/pacman.d/mirrorlist\n\n[extra]\nInclude = /etc/pacman.d/mirrorlist\n\n[alarm]\nInclude = /etc/pacman.d/mirrorlist\n\n[aur]\nInclude = /etc/pacman.d/mirrorlist\n" ;; \
    *) \
        echo "Unsupported architecture: ${TARGETARCH}" && exit 1 ;; \
    esac && \
    printf '[options]\nHoldPkg = pacman glibc\nArchitecture = auto\nSigLevel = Required DatabaseOptional\nLocalFileSigLevel = Optional\n\n%b' "$REPOS" > /etc/pacman.conf

RUN if [ "${TARGETARCH}" = "amd64" ]; then \
        if [ "${MIRROR}" = "stable" ]; then \
            printf 'Server = https://stable-mirror.omarchy.org/$repo/os/$arch\n' > /etc/pacman.d/mirrorlist; \
        elif [ "${MIRROR}" = "rc" ]; then \
            printf 'Server = https://rc-mirror.omarchy.org/$repo/os/$arch\n' > /etc/pacman.d/mirrorlist; \
        else \
            printf 'Server = https://mirror.omarchy.org/$repo/os/$arch\n' > /etc/pacman.d/mirrorlist; \
        fi; \
    else \
        if [ "${MIRROR}" = "stable" ]; then \
            printf 'Server = https://arm-stable-mirror.omarchy.org/$arch/$repo\n' > /etc/pacman.d/mirrorlist; \
        elif [ "${MIRROR}" = "rc" ]; then \
            printf 'Server = https://arm-rc-mirror.omarchy.org/$arch/$repo\n' > /etc/pacman.d/mirrorlist; \
        else \
            printf 'Server = https://arm-mirror.omarchy.org/$arch/$repo\n' > /etc/pacman.d/mirrorlist; \
        fi; \
    fi

# Bootstrap keyrings (required before pacstrap can verify packages)
RUN mkdir -p /usr/share/pacman/keyrings && \
    if [ "${TARGETARCH}" = "arm64" ]; then \
        KEYRING_URL="https://raw.githubusercontent.com/archlinuxarm/PKGBUILDs/29432c01130efc4ad297dfe8f487d5b79cbaf8e9/core/archlinuxarm-keyring/" && \
        for file in archlinuxarm-revoked archlinuxarm-trusted archlinuxarm.gpg; do \
            curl -fsSL "${KEYRING_URL}${file}" -o "/usr/share/pacman/keyrings/${file}" || exit 1; \
        done && \
        printf "%s\n" \
            "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855  /usr/share/pacman/keyrings/archlinuxarm-revoked" \
            "f2a7250f2a2b77542f82f4219b2bae7895f27b3dcfdf350b497e2be306af776d  /usr/share/pacman/keyrings/archlinuxarm-trusted" \
            "6ce771e853f04a38a5b533cb33e61f877b9b06b58b6db051eb8a15d737a2332f  /usr/share/pacman/keyrings/archlinuxarm.gpg" \
            | sha256sum -c -; \
    else \
        curl -fsSL "https://archive.archlinux.org/packages/a/archlinux-keyring/archlinux-keyring-20261204-1-any.pkg.tar.zst" \
            -o /tmp/archlinux-keyring.pkg.tar.zst && \
        printf "%s\n" \
            "adddf1ca7b3f89731c9821b6dad9f69c438a407bc977ff43c16f7d0cfc1d3303  /tmp/archlinux-keyring.pkg.tar.zst" \
            | sha256sum -c - && \
        mkdir /tmp/archlinux-keyring && \
        bsdtar -C /tmp/archlinux-keyring -xf /tmp/archlinux-keyring.pkg.tar.zst usr/share/pacman/keyrings && \
        mv /tmp/archlinux-keyring/usr/share/pacman/keyrings/* /usr/share/pacman/keyrings/ && \
        rm -rf /tmp/archlinux-keyring /tmp/archlinux-keyring.pkg.tar.zst; \
    fi && \
    pacman-key --init && \
    pacman-key --populate

RUN mkdir /rootfs && \
    if [ "${TARGETARCH}" = "arm64" ]; then \
        BOOTSTRAP_EXTRA="archlinuxarm-keyring"; \
    else \
        BOOTSTRAP_EXTRA=""; \
    fi && \
    pacstrap-docker /rootfs base ${BOOTSTRAP_EXTRA} && \
    cp /etc/pacman.conf /rootfs/etc/pacman.conf && \
    cp /etc/pacman.d/mirrorlist /rootfs/etc/pacman.d/mirrorlist && \
    echo "en_US.UTF-8 UTF-8" > /rootfs/etc/locale.gen && \
    echo "LANG=en_US.UTF-8" > /rootfs/etc/locale.conf && \
    rm -rf /rootfs/var/lib/pacman/sync/* \
           /rootfs/var/cache/pacman/pkg/* \
           /rootfs/tmp/*

# ------------------------------------------------------------------------------
# Stage 2: Build Environment
# ------------------------------------------------------------------------------
FROM scratch AS builder

ARG TARGETARCH

COPY --from=bootstrapper /rootfs/ /

ENV LANG=en_US.UTF-8
ENV PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

RUN ln -sf /usr/lib/os-release /etc/os-release && \
    locale-gen && \
    pacman-key --init && \
    if pacman -Q archlinuxarm-keyring >/dev/null 2>&1; then \
        pacman-key --populate archlinux archlinuxarm && \
        pacman-key --lsign-key 68B3537F39A313B3E574D06777193F152BDBE6A6; \
    else \
        pacman-key --populate archlinux; \
    fi

# Setup Omarchy keyring manually before adding repo (avoids keyserver trust issues)
# Note: Repository is removed at the end since build scripts add it dynamically.
# The keyring comes from this image's own channel (the bare /$arch path is a
# stale legacy layout). It is always taken from the x86_64 tree, whatever the
# image's own architecture: omarchy-keyring is an arch=any package, and the
# x86_64 tree is the one that exists before a new architecture has published
# anything. Bootstrapping from the target's own tree would make the first
# aarch64 build depend on an aarch64 repository that only that build can
# create.
#
# The key comes from Omarchy's own WKD for pkgs@omarchy.org, never a public
# keyserver. Only the pinned fingerprint is exported, so a different key
# there leaves the export empty and fails the build.
ARG MIRROR=edge
ARG OMARCHY_KEY=40DFB630FF42BCFFB047046CF0134EE680CAC571
RUN export GNUPGHOME="$(mktemp -d)" && \
    gpg --batch --auto-key-locate clear,nodefault,wkd --locate-external-keys pkgs@omarchy.org && \
    gpg --batch --export "${OMARCHY_KEY}" > /tmp/omarchy.gpg && \
    test -s /tmp/omarchy.gpg && \
    pacman-key --add /tmp/omarchy.gpg && \
    rm -rf "${GNUPGHOME}" /tmp/omarchy.gpg && \
    pacman-key --lsign-key "${OMARCHY_KEY}" && \
    printf '\n[omarchy]\nSigLevel = Required DatabaseOptional\nServer = https://pkgs.omarchy.org/%s/x86_64\n' "${MIRROR}" >> /etc/pacman.conf && \
    pacman -Sy --noconfirm && \
    pacman -S --noconfirm omarchy-keyring && \
    pacman-key --populate omarchy && \
    sed -i '/^\[omarchy\]/,/^$/d' /etc/pacman.conf

RUN pacman -Syu --noconfirm && \
    pacman -S --noconfirm \
        base-devel \
        ccache \
        git \
        sudo \
        wget \
        curl \
        jq \
        rclone \
        python \
        gnupg && \
    pacman -Scc --noconfirm && \
    rm -rf /var/cache/pacman/pkg/*

# Long-lived HTTP(S) storage helper for ccache (pools TLS keep-alive connections
# across all compiler invocations via Unix socket). Pinned by version and SHA-256.
ARG CCACHE_HTTP_HELPER_VERSION=1.0
RUN case "${TARGETARCH}" in \
    amd64) sha="d53bdfe61cc9690dbcc123947600d1dca8bbcae117a4dafeaa688cf8850df8cf" ;; \
    arm64) sha="daa8a79eb44a7b8a22ed9a417e4c5758d973db704eb27780160ec51b578ce3b2" ;; \
    *) echo "Unsupported architecture: ${TARGETARCH}" && exit 1 ;; \
    esac && \
    curl -fsSL --connect-timeout 15 --max-time 60 --retry 3 \
        "https://github.com/ccache/ccache-storage-http-go/releases/download/v${CCACHE_HTTP_HELPER_VERSION}/ccache-storage-http-go-${CCACHE_HTTP_HELPER_VERSION}-linux-${TARGETARCH}.tar.gz" \
        -o /tmp/ccache-storage-http.tar.gz && \
    printf '%s  /tmp/ccache-storage-http.tar.gz\n' "$sha" | sha256sum -c - && \
    tar -xzf /tmp/ccache-storage-http.tar.gz -C /tmp && \
    install -m 0755 "/tmp/ccache-storage-http-go-${CCACHE_HTTP_HELPER_VERSION}-linux-${TARGETARCH}/ccache-storage-http" /usr/local/bin/ccache-storage-http && \
    printf '#!/bin/sh\nexec env GODEBUG="${GODEBUG:+${GODEBUG},}http2client=0" /usr/local/bin/ccache-storage-http "$@"\n' > /usr/local/bin/ccache-storage-https && \
    chmod 0755 /usr/local/bin/ccache-storage-https && \
    rm -rf /tmp/ccache-storage-http.tar.gz "/tmp/ccache-storage-http-go-${CCACHE_HTTP_HELPER_VERSION}-linux-${TARGETARCH}"

# makepkg cannot run as root
RUN useradd -m -G wheel -s /bin/bash builder && \
    echo "builder ALL=(ALL) NOPASSWD: ALL" >> /etc/sudoers && \
    mkdir -p /home/builder/.gnupg && \
    chmod 700 /home/builder/.gnupg && \
    chown -R builder:builder /home/builder

# Arch Linux ARM's makepkg.conf still defaults PKGEXT to .pkg.tar.xz; every
# tool downstream of the build (artifact packing, publish-artifact,
# sync-rebuilds) expects .pkg.tar.zst, so an aarch64 package would build and
# then be left out of its artifact. Pin the extension so both architectures
# match.
RUN sed -i 's/^#MAKEFLAGS=.*/MAKEFLAGS="-j$(nproc)"/' /etc/makepkg.conf && \
    sed -i 's/^COMPRESSZST=.*/COMPRESSZST=(zstd -c -z -q --threads=0 -)/' /etc/makepkg.conf && \
    sed -i "s|^PKGEXT=.*|PKGEXT='.pkg.tar.zst'|" /etc/makepkg.conf && \
    sed -i 's|^#\?PACKAGER=.*|PACKAGER="Omarchy <pkgs@omarchy.org>"|' /etc/makepkg.conf

# Pacman wrapper that auto-resolves package conflicts (e.g. rustup vs rust).
# makepkg only passes --noconfirm to pacman, which defaults to 'N' on conflict
# prompts. --ask 4 tells pacman to answer 'yes' to replacement prompts instead.
RUN printf '#!/bin/bash\nexec /usr/bin/pacman --ask 4 "$@"\n' > /usr/local/bin/pacman-for-makepkg && \
    chmod +x /usr/local/bin/pacman-for-makepkg

RUN rm -rf /etc/pacman.d/gnupg/{openpgp-revocs.d/,private-keys-v1.d/,pubring.gpg~,gnupg.S.}*

USER builder
WORKDIR /src

CMD ["/bin/bash"]

LABEL maintainer="Omarchy <https://omarchy.org>"
LABEL description="Multi-architecture Arch Linux package build environment"
LABEL version="2.0"
LABEL architectures="x86_64,aarch64"
