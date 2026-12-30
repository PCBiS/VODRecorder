# syntax=docker/dockerfile:1.7
# VOD Recorder(코드 이름 live-recorder) 컨테이너 이미지.
#
# 버전 고정:
#   - Python 3.15.3 slim(Debian trixie). 태그와 다중 아키텍처 인덱스 다이제스트를 함께 적는다.
#   - FFmpeg 9.0.3을 공식 원본에서 받아 SHA-256을 확인한 뒤 빌드한다.
#   - Python 의존성은 requirements.lock(기본 묶음과 하위 의존성까지 판과 SHA-256 고정, 최상위 판은 requirements.txt). 유튜브 도구(yt-dlp, yt-dlp-ejs, deno)는
#     PLATFORMS에 youtube가 들어 있을 때만 깐다. Dockerfile에도 판과 SHA-256을 함께 적는다(requirements-youtube.txt·.lock).
#     /opt/venv는 root 소유라 실행 사용자(10001)가 쓸 수 없다. 풀린 크기 약 107MB(deno 96MB)
ARG PYTHON_IMAGE=python:3.15.3-slim-trixie@sha256:0f67aa500f18586fe4e9bb124c4431661e28e5254fddab76027fc8b8fc751b8a
ARG FFMPEG_VERSION=9.0.3
ARG FFMPEG_SHA256=ca9648b3add91f598ae8fecdddc18d8e58adc210efff22fd14a3ed39664aa7da
# 넣을 플랫폼. 비우면 허브만 든 이미지, 하나면 그 플랫폼의 이미지다
ARG PLATFORMS=chzzk,youtube,cime

# ---- 넣을 플랫폼 ----
# 값을 여기서 한 번만 해석한다. 아래 단계는 이 단계가 적은 목록 파일만 본다
FROM ${PYTHON_IMAGE} AS platforms
ARG PLATFORMS
COPY scripts/assemble.py /assemble.py
RUN python /assemble.py list "$PLATFORMS" /assembly.json

# ---- FFmpeg ----
FROM ${PYTHON_IMAGE} AS ffmpeg
ARG FFMPEG_VERSION
ARG FFMPEG_SHA256
RUN apt-get update \
 && apt-get install --no-install-recommends -y build-essential nasm pkg-config libssl-dev zlib1g-dev xz-utils curl ca-certificates \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /src
RUN curl -fsSLo ffmpeg.tar.xz "https://ffmpeg.org/releases/ffmpeg-${FFMPEG_VERSION}.tar.xz" \
 && echo "${FFMPEG_SHA256}  ffmpeg.tar.xz" | sha256sum -c - \
 && tar xJf ffmpeg.tar.xz --strip-components=1 \
 && rm ffmpeg.tar.xz
# 외부 코덱 라이브러리 없이 FFmpeg 자체 구성요소만 쓴다. https는 OpenSSL로 한다(9.0.3 configure에서 OpenSSL은 nonfree·version3 목록에 없다. 결과물은 LGPL 2.1 이상).
# 자동 탐지를 끄므로 압축된 moov와 gzip 응답에 쓰는 zlib은 직접 켠다. 실행 이미지에는 libssl·zlib이 기본으로 있다.
# 이 도구는 다시 인코딩하지 않고(-c copy) 녹화·받은 파일을 옮겨 담기만 한다. 그래서 모든 구성요소를 끄고(--disable-everything)
# 쓰는 것만 켠다. 켜는 목록은 tests/common/test_ffmpeg_build.py가 doctor의 필수 목록과 견준다.
#   코덱(디코더·파서): H.264·H.265·AV1(치지직), VP9(유튜브 영상 1080p 초과), AAC, Opus(유튜브에 AAC가 없을 때). 인코더는 없다
#   디먹서: hls, mpegts, mov(mp4·m4a), concat, matroska(유튜브 WebM 영상 합치기), aac(ADTS 조각)
#   먹서: mp4, mpegts. 비트스트림 필터: aac_adtstoasc(TS→MP4), h264·hevc_mp4toannexb(MP4→TS), vp9_superframe
#   프로토콜: file, pipe, https, tls, tcp, crypto(암호화 HLS), http(시험용 로컬 서버. 앱은 평소 허용 목록에 넣지 않는다)
# 다른 구성요소가 꼭 필요로 하는 것은 configure가 함께 켠다(예: ffmpeg 프로그램의 기본 필터, hls가 쓰는 ac3 파서)
RUN ./configure --prefix=/opt/ffmpeg --disable-autodetect --disable-doc --disable-debug --disable-ffplay \
      --disable-everything \
      --enable-protocol=file,pipe,https,tls,tcp,crypto,http \
      --enable-demuxer=hls,mpegts,mov,concat,matroska,aac \
      --enable-muxer=mp4,mpegts \
      --enable-decoder=h264,hevc,av1,vp9,aac,opus \
      --enable-parser=h264,hevc,av1,vp9,aac,opus \
      --enable-bsf=aac_adtstoasc,h264_mp4toannexb,hevc_mp4toannexb,vp9_superframe \
      --enable-openssl --enable-zlib --enable-pthreads \
 && make -j"$(nproc)" \
 && make install \
 && strip /opt/ffmpeg/bin/ffmpeg /opt/ffmpeg/bin/ffprobe \
 && /opt/ffmpeg/bin/ffmpeg -hide_banner -version | head -1

# ---- Python 의존성 ----
FROM ${PYTHON_IMAGE} AS deps
# 유튜브를 넣을 때만 유튜브 도구 세 가지를 PyPI의 공식 묶음 해시로 고정해 먼저 깐다(의존 없이, 해시가 다르면 빌드가 멈춘다).
# 판은 requirements-youtube.txt와 같아야 한다(tests/youtube/test_youtube_enable.py가 견준다). deno는 아키텍처마다 휠이 달라 두 해시를 함께 적는다
# (PyPI 묶음 정보 2026-11-13: manylinux_2_27_x86_64, manylinux_2_27_aarch64). 기본 묶음은 requirements.lock으로 깐다:
# 하위 의존성까지 모든 판과 SHA-256을 고정하고(--require-hashes), 묶음이 스스로 다른 묶음을 끌어오지 않게 한다(--no-deps).
# 빠진 의존이 있으면 pip check가 빌드를 멈춘다
ARG YTDLP_VERSION=2026.12.12
ARG YTDLP_SHA256=76b13e5485f34841bf10807be1103bb9d8e0551c0aef9aedbfd0e8eb69d9d974
ARG YTDLP_EJS_VERSION=0.9.0
ARG YTDLP_EJS_SHA256=26645e3c6ef8cf9fe1ecd99fbbc56c4e2571ee00d0e405bf042b8ceeed55659b
ARG DENO_VERSION=2.9.8
ARG DENO_SHA256_X86_64=b1d1318e7deda8efd593aefa8b565a827fe71cf83aeff09d3a5ceb047444ca18
ARG DENO_SHA256_AARCH64=3e286918a36f436134336c5c6ef37dfe3a27f16ea22cd6af452ab7daa4ef1da4
COPY requirements.txt requirements.lock /tmp/
COPY --from=platforms /assembly.json /tmp/
RUN set -eu; \
    has_youtube=0; \
    if grep -q '"youtube"' /tmp/assembly.json; then has_youtube=1; fi; \
    python -m venv /opt/venv; \
    if [ "$has_youtube" = 1 ]; then \
      printf '%s\n' \
        "yt-dlp==${YTDLP_VERSION} --hash=sha256:${YTDLP_SHA256}" \
        "yt-dlp-ejs==${YTDLP_EJS_VERSION} --hash=sha256:${YTDLP_EJS_SHA256}" \
        "deno==${DENO_VERSION} --hash=sha256:${DENO_SHA256_X86_64} --hash=sha256:${DENO_SHA256_AARCH64}" \
        > /tmp/youtube-tools.txt; \
      /opt/venv/bin/pip install --no-cache-dir --no-compile --no-deps --only-binary=:all: --require-hashes -r /tmp/youtube-tools.txt; \
    fi; \
    /opt/venv/bin/pip install --no-cache-dir --no-compile --no-deps --only-binary=:all: --require-hashes -r /tmp/requirements.lock; \
    /opt/venv/bin/pip check; \
    if [ "$has_youtube" = 1 ]; then \
      /opt/venv/bin/deno --version; \
    fi

# ---- 앱 소스 조립 ----
FROM ${PYTHON_IMAGE} AS assemble
COPY live_recorder /app/live_recorder
# 후처리가 쓰는 작업 폴더 규약·검사 모듈. 인코더는 넣지 않는다(작업기 이미지 Dockerfile.worker에만 있다)
COPY reencode_worker /app/reencode_worker
# 채팅·시청 확장이 쓰는 규약 모듈. 작업기 본체는 Dockerfile.chat·Dockerfile.ssalmuk에만 있다
COPY chat_worker/__init__.py chat_worker/protocol.py /app/chat_worker/
COPY ssalmuk_worker/__init__.py ssalmuk_worker/protocol.py ssalmuk_worker/follow.py /app/ssalmuk_worker/
# 고르지 않은 플랫폼의 소스를 최종 이미지로 넘기기 전에 지운다(최종 이미지의 어느 층에도 남지 않게 한다)
COPY --from=platforms /assemble.py /assembly.json /
RUN python /assemble.py prune /app /assembly.json
# 소스 파일의 원래 권한(예: 0600)이 따라와도 실행 사용자 10001이 읽을 수 있게 한다(0600 파일이면 기동하지 못한다).
# 쓰기는 root만 남긴다. COPY --chmod는 폴더에도 같은 값을 주므로 쓰지 않는다
RUN chmod -R u=rwX,go=rX /app

# ---- 실행 이미지 ----
FROM ${PYTHON_IMAGE}
ARG FFMPEG_VERSION
# 저장소 주소(예: https://github.com/<계정>/<저장소>). 주면 source·url·documentation 라벨에 들어가고, 없으면 빈 라벨이다
ARG SOURCE_URL=""
LABEL org.opencontainers.image.title="VOD Recorder" \
      org.opencontainers.image.description="치지직·유튜브·씨미 실시간 녹화와 다시보기·영상 받기 도구" \
      io.github.vodrecorder.ffmpeg.version="${FFMPEG_VERSION}" \
      org.opencontainers.image.licenses="Unlicense AND LGPL-2.1-or-later" \
      org.opencontainers.image.source="${SOURCE_URL}" \
      org.opencontainers.image.url="${SOURCE_URL}" \
      org.opencontainers.image.documentation="${SOURCE_URL:+${SOURCE_URL}/blob/main/docs/THIRD-PARTY.md}"
# 기반 이미지가 만들어진 뒤에 나온 Debian 보안 갱신을 받는다(기반 이미지는 다이제스트로 고정돼 있어 스스로 새로워지지 않는다).
# 이 줄은 바뀌지 않아 빌드 캐시가 옛 층을 다시 쓴다. 보안 갱신을 받으려면 --no-cache로 빌드한다
# FFmpeg는 libssl·zlib을 공유 라이브러리로 쓰므로 여기서 받은 판을 그대로 쓴다
RUN apt-get update \
 && apt-get upgrade -y --no-install-recommends \
 && rm -rf /var/lib/apt/lists/*
RUN groupadd --system --gid 10001 recorder \
 && useradd --system --uid 10001 --gid recorder --home-dir /nonexistent --no-create-home --shell /usr/sbin/nologin recorder \
 && mkdir -p /data /recordings /logs \
 && chown recorder:recorder /data /recordings /logs
COPY --from=ffmpeg /opt/ffmpeg/bin/ffmpeg /opt/ffmpeg/bin/ffprobe /usr/local/bin/
# 라이선스 전문: FFmpeg(LGPL 2.1 이상)가 소스와 함께 배포하는 두 파일, 이 프로그램의 LICENSE(Unlicense)와 다른 소프트웨어 고지
COPY --from=ffmpeg /src/COPYING.LGPLv2.1 /src/LICENSE.md /usr/share/licenses/ffmpeg/
COPY LICENSE docs/THIRD-PARTY.md /usr/share/licenses/vodrecorder/
COPY --from=deps /opt/venv /opt/venv
COPY --from=assemble /app /app
RUN chmod -R a=rX /usr/share/licenses/ffmpeg /usr/share/licenses/vodrecorder
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONPATH=/app \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/tmp \
    LIVE_RECORDER_DATA_DIR=/data \
    LIVE_RECORDER_RECORD_ROOT=/recordings \
    LIVE_RECORDER_LOG_DIR=/logs \
    LIVE_RECORDER_HOST=0.0.0.0 \
    LIVE_RECORDER_PORT=8080
WORKDIR /app
USER 10001:10001
VOLUME ["/data", "/recordings", "/logs"]
EXPOSE 8080
# SIGTERM을 받으면 녹화 프로세스를 정상 종료시키고 파일을 닫는다. 실행할 때 유예 시간을 120초로 준다(docs/INSTALL.md)
STOPSIGNAL SIGTERM
HEALTHCHECK --interval=30s --timeout=10s --start-period=30s --retries=3 \
  CMD ["python", "-m", "live_recorder.healthcheck"]
ENTRYPOINT ["python", "-m", "live_recorder"]
CMD ["web", "--quiet"]
