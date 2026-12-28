FROM python:3.12-slim-bookworm

RUN apt-get update && apt-get install -y --no-install-recommends \
      build-essential fakeroot rsync curl ca-certificates perl git zip unzip p7zip-full xz-utils \
      libxml2 libtinfo6 libz3-4 file jq dpkg-dev procps tini \
  && rm -rf /var/lib/apt/lists/*

# Reverse-engineering tools (fixed versions, checksums verified)
RUN set -eux; cd /tmp; \
    curl -fsSL -o ipsw.deb https://github.com/blacktop/ipsw/releases/download/v3.1.764/ipsw_3.1.764_linux_x86_64.deb; \
    curl -fsSL -o r2.deb https://github.com/radareorg/radare2/releases/download/6.2.6/radare2_6.2.6_amd64.deb; \
    curl -fsSL -o /usr/local/bin/ldid https://github.com/ProcursusTeam/ldid/releases/download/v2.1.5-procursus8/ldid_linux_x86_64; \
    echo "1c26d78d694f7d0fdad8626a45e28e6c12ffd646682ac7a7c973f77d401ab9cc  ipsw.deb" | sha256sum -c; \
    echo "0dddf90e217e38a6a658881b9ec7e217198487c75b7f82a332b3cbd30834636f  r2.deb" | sha256sum -c; \
    echo "d7d8c8b06ec913b2778e3e2e0306b5383e83fafe994a3f8acf25f4a525e2a9e9  /usr/local/bin/ldid" | sha256sum -c; \
    chmod 755 /usr/local/bin/ldid; \
    apt-get update; apt-get install -y --no-install-recommends ./ipsw.deb ./r2.deb; \
    rm -rf /tmp/*.deb /var/lib/apt/lists/*

# Theos + Linux iOS toolchain + iOS 16.5 SDK
ENV THEOS=/opt/theos
RUN set -eux; \
    git clone --depth 1 --recursive --shallow-submodules https://github.com/theos/theos.git $THEOS; \
    mkdir -p $THEOS/toolchain; \
    curl -fsSL https://github.com/L1ghtmann/llvm-project/releases/download/test-210562a/iOSToolchain-x86_64.tar.xz \
      | tar -xJ -C $THEOS/toolchain; \
    git clone --depth 1 --filter=blob:none --sparse https://github.com/theos/sdks.git /tmp/sdks; \
    git -C /tmp/sdks sparse-checkout set iPhoneOS16.5.sdk; \
    mkdir -p $THEOS/sdks; mv /tmp/sdks/iPhoneOS16.5.sdk $THEOS/sdks/; rm -rf /tmp/sdks; \
    test -x $THEOS/toolchain/linux/iphone/bin/clang

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt lief capstone
COPY bot.py .

# The bot is root; commands the AI runs use this account, so they can't read the bot's keys.
RUN useradd --create-home agent
ENV RUN_AS_USER=agent PYTHONUNBUFFERED=1
# tini cleans up finished background processes. Without it fakeroot (used to package tweaks) waits forever.
ENTRYPOINT ["tini", "--"]
CMD ["python", "bot.py"]
