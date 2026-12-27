# Ollie primary runtime: Debian bookworm arm64 with Chromium 134.0.6998.88.
#
# Google does not publish Chrome or ChromeDriver for linux/arm64 at this
# version, so the Debian bookworm-security Chromium packages are installed
# from a pinned snapshot.debian.org pool and checksum-verified. The packages
# are extracted rather than installed with dpkg (dpkg would record
# bookworm-only dependencies that can break later installs), and the snapshot
# shared libraries are kept in a private directory.
#
# Chromium 134 is deliberately not bumped here. The guest join got past
# Google's risk check with this browser; changing it is an experiment, not a
# routine update. Bump CHROMIUM_VERSION only with a real re-test.
FROM debian:bookworm-slim

ARG DEBIAN_FRONTEND=noninteractive
ARG CHROMIUM_VERSION=134.0.6998.88

RUN apt-get update && apt-get install -y --no-install-recommends \
      ca-certificates curl wget unzip tini locales tzdata \
      python3 python3-venv \
      xvfb x11-utils xauth xclip xdotool x11-xserver-utils \
      fonts-liberation fontconfig libvulkan1 \
      libasound2 libatk-bridge2.0-0 libatk1.0-0 libatspi2.0-0 \
      libcairo2 libcups2 libdbus-1-3 libdrm2 libexpat1 libgbm1 \
      libglib2.0-0 libgtk-3-0 libnspr4 libnss3 libpango-1.0-0 \
      libpangocairo-1.0-0 libudev1 libx11-6 libxcb1 libxcomposite1 \
      libxcb-dri3-0 libxdamage1 libxext6 libxfixes3 libxi6 libxkbcommon0 \
      libxrandr2 libxrender1 libxshmfence1 libxtst6 procps \
      libdouble-conversion3 libopus0 libxnvctrl0 libpulse0 libminizip1 \
      libxslt1.1 libogg0 \
    && rm -rf /var/lib/apt/lists/* \
    && sed -i 's/^# *en_US.UTF-8 UTF-8/en_US.UTF-8 UTF-8/' /etc/locale.gen \
    && locale-gen

# Chromium 134.0.6998.88 and chromedriver, plus the bookworm libraries the
# package needs. The sha256 values are those of the snapshot packages.
RUN set -eux; \
    TMP="$(mktemp -d)"; cd "$TMP"; \
    CHROMIUM_POOL=https://snapshot.debian.org/archive/debian-security/20250314T231520Z/pool/updates/main/c/chromium; \
    BOOKWORM_POOL=https://snapshot.debian.org/archive/debian/20250315T150632Z/pool/main; \
    wget -q --timeout=30 --tries=3 \
      "$CHROMIUM_POOL/chromium_${CHROMIUM_VERSION}-1~deb12u1_arm64.deb" \
      "$CHROMIUM_POOL/chromium-common_${CHROMIUM_VERSION}-1~deb12u1_arm64.deb" \
      "$CHROMIUM_POOL/chromium-driver_${CHROMIUM_VERSION}-1~deb12u1_arm64.deb" \
      "$BOOKWORM_POOL/d/dav1d/libdav1d6_1.0.0-2+deb12u1_arm64.deb" \
      "$BOOKWORM_POOL/f/flac/libflac12_1.4.2+ds-2_arm64.deb" \
      "$BOOKWORM_POOL/libj/libjpeg-turbo/libjpeg62-turbo_2.1.5-2_arm64.deb" \
      "$BOOKWORM_POOL/o/openh264/libopenh264-7_2.3.1+dfsg-3+deb12u2_arm64.deb" \
      "$BOOKWORM_POOL/h/harfbuzz/libharfbuzz0b_6.0.0+dfsg-3_arm64.deb" \
      "$BOOKWORM_POOL/h/harfbuzz/libharfbuzz-subset0_6.0.0+dfsg-3_arm64.deb" \
      "$BOOKWORM_POOL/o/openjpeg2/libopenjp2-7_2.5.0-2+deb12u1_arm64.deb" \
      "$BOOKWORM_POOL/libz/libzstd/libzstd1_1.5.4+dfsg2-5_arm64.deb"; \
    printf '%s\n' \
      "92960c257544cf778fc32d210ce30eda0df505d810145959e1fff8a09e73edb8  chromium_${CHROMIUM_VERSION}-1~deb12u1_arm64.deb" \
      "c378225c7da41cd78cefff8221a753dbb997e818aab9c21a95ffa45c75d171db  chromium-common_${CHROMIUM_VERSION}-1~deb12u1_arm64.deb" \
      "fdc30b76895dadf05b588ed5b0e61e29bf138ca3fd53b80a87fc24b6f39c570c  chromium-driver_${CHROMIUM_VERSION}-1~deb12u1_arm64.deb" \
      "579c820b80ce3491143c411a342b3a222ce3a381c7c052e8c8501de5bace954f  libdav1d6_1.0.0-2+deb12u1_arm64.deb" \
      "338f78e2a140ed4ffca36d4240a7fc6f7867999bea000762a0c1b3924245a868  libflac12_1.4.2+ds-2_arm64.deb" \
      "de66f186f3ff3c1d10c2e75ae056b019b3f7f091f51096a06cade48b2dea875b  libjpeg62-turbo_2.1.5-2_arm64.deb" \
      "82cf558f398825b0ecb409385af8a77a90beb601249097d0cacb17640adf444d  libopenh264-7_2.3.1+dfsg-3+deb12u2_arm64.deb" \
      "64b1d4aa672dc4eda5e11b9ff8061122060fc7aba6ad16908c89a269ffa174ee  libharfbuzz0b_6.0.0+dfsg-3_arm64.deb" \
      "cde543fedd1c0c63b000532ffc80935c9cece2bea505993709d396a9215024d9  libharfbuzz-subset0_6.0.0+dfsg-3_arm64.deb" \
      "fff01770c6372bd962c96a2d80b9fa61cab1b69db7064624d0f83f9e9f8ef77f  libopenjp2-7_2.5.0-2+deb12u1_arm64.deb" \
      "95e173c9538f96ede4fc275ec7863f395a97dd0ea62454be9bc914efa1b9be93  libzstd1_1.5.4+dfsg2-5_arm64.deb" \
      | sha256sum -c -; \
    for deb in chromium_*.deb chromium-common_*.deb chromium-driver_*.deb; do \
      dpkg-deb -x "$deb" /; \
    done; \
    mkdir -p bundled /opt/chromium-bundled-libs; \
    for deb in lib*.deb; do dpkg-deb -x "$deb" bundled; done; \
    cp -a bundled/usr/lib/aarch64-linux-gnu/. /opt/chromium-bundled-libs/; \
    printf '%s\n' \
      'export LD_LIBRARY_PATH="/opt/chromium-bundled-libs${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"' \
      > /etc/chromium.d/ollie-bundled-libs; \
    printf '%s\n' \
      '#!/bin/sh' \
      'export LD_LIBRARY_PATH="/opt/chromium-bundled-libs${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"' \
      'exec /usr/bin/chromedriver "$@"' \
      > /usr/local/bin/ollie-chromedriver; \
    chmod +x /usr/local/bin/ollie-chromedriver /usr/bin/chromedriver /usr/bin/chromium; \
    mkdir -p /opt/chrome /opt/chromedriver; \
    ln -sf /usr/bin/chromium /opt/chrome/chrome; \
    ln -sf /usr/local/bin/ollie-chromedriver /opt/chromedriver/chromedriver; \
    /opt/chrome/chrome --version; \
    /opt/chromedriver/chromedriver --version; \
    cd /; rm -rf "$TMP"

RUN useradd --create-home --uid 1000 --shell /bin/sh ollie \
    && python3 -m venv /opt/venv \
    && /opt/venv/bin/pip install --no-cache-dir --upgrade pip \
    && /opt/venv/bin/pip install --no-cache-dir \
         "aiohttp>=3.9,<4" "psutil>=5.9,<8" "selenium>=4.20,<5" \
         "python-xlib>=0.33,<1"

COPY ollie_bot /app/ollie_bot
COPY docker/entrypoint.sh /app/docker/entrypoint.sh
RUN chmod +x /app/docker/entrypoint.sh \
    && mkdir -p /state /out /profiles/guest /app/artifacts \
    && chown -R ollie:ollie /app /state /out /profiles /app/artifacts \
    && chmod 1777 /state /out /profiles/guest /app/artifacts

ENV PATH="/opt/venv/bin:${PATH}" \
    PYTHONUNBUFFERED=1 \
    DISPLAY=:99 \
    LANG=en_US.UTF-8 \
    LC_ALL=en_US.UTF-8 \
    OLLIE_CHROME_BIN=/opt/chrome/chrome \
    OLLIE_CHROMEDRIVER=/opt/chromedriver/chromedriver \
    OLLIE_APP_DIR=/state \
    OLLIE_GUEST_PROFILES_DIR=/profiles/guest

WORKDIR /app
USER ollie
ENTRYPOINT ["/usr/bin/tini", "--", "/app/docker/entrypoint.sh"]
CMD ["python", "-m", "ollie_bot.cli", "--help"]
