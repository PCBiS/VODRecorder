# 컨테이너 이미지에 들어 있는 다른 프로젝트의 소프트웨어

이 저장소가 `ghcr.io`에 올리는 VOD Recorder 컨테이너 이미지에는 VOD Recorder 말고도 아래 소프트웨어가 들어 있습니다. VOD Recorder 자체는 [Unlicense](../LICENSE)이지만, 아래 소프트웨어는 각자의 라이선스를 따릅니다. 이미지를 다시 배포할 때는 이 문서를 함께 두십시오.


## FFmpeg (LGPL 2.1 이상)

이미지의 `/usr/local/bin/ffmpeg`와 `/usr/local/bin/ffprobe`는 [FFmpeg](https://ffmpeg.org) 프로젝트의 소프트웨어입니다. FFmpeg는 [GNU Lesser General Public License 2.1](https://www.gnu.org/licenses/old-licenses/lgpl-2.1.html) 또는 그 이후 판으로 배포됩니다. FFmpeg의 저작권은 FFmpeg 개발자들에게 있습니다.

| 항목 | 값 |
|---|---|
| 판 | 9.0.3 |
| 소스 | <https://ffmpeg.org/releases/ffmpeg-9.0.3.tar.xz> |
| 소스 SHA-256 | `ca9648b3add91f598ae8fecdddc18d8e58adc210efff22fd14a3ed39664aa7da` |
| 고친 곳 | 없음. 공식 소스를 그대로 빌드합니다 |
| 빌드 옵션 | `--disable-autodetect --disable-doc --disable-debug --disable-ffplay --disable-everything --enable-protocol=file,pipe,https,tls,tcp,crypto,http --enable-demuxer=hls,mpegts,mov,concat,matroska,aac --enable-muxer=mp4,mpegts --enable-decoder=h264,hevc,av1,vp9,aac,opus --enable-parser=h264,hevc,av1,vp9,aac,opus --enable-bsf=aac_adtstoasc,h264_mp4toannexb,hevc_mp4toannexb,vp9_superframe --enable-openssl --enable-zlib --enable-pthreads` |

- `--enable-gpl`, `--enable-version3`, `--enable-nonfree`는 쓰지 않습니다. 외부 코덱 라이브러리도 넣지 않습니다. 따라서 결과물은 LGPL 2.1 이상입니다.
- VOD Recorder는 영상을 다시 인코딩하지 않고 옮겨 담기만 하므로, 모든 구성요소를 끈 뒤(`--disable-everything`) 쓰는 것만 켭니다. 인코더는 없고, 디코더는 H.264·H.265·AV1·VP9·AAC·Opus뿐입니다. 다른 형식이 필요하면 아래 "바꿔 쓰기"처럼 다른 FFmpeg를 쓸 수 있습니다.
- VOD Recorder는 FFmpeg를 별도 프로그램으로 실행할 뿐 FFmpeg의 코드를 자기 안에 넣지 않습니다.
- **소스를 받는 방법**: 이미지를 올린 판마다 그 이미지에 쓴 FFmpeg 소스 묶음(`ffmpeg-9.0.3.tar.xz`)을 이 저장소의 릴리스에 함께 올립니다. 위 공식 주소에서도 받을 수 있고, 이 저장소의 `Dockerfile`로 같은 판을 같은 옵션으로 직접 빌드할 수 있습니다.
- **라이선스 전문**: 이미지 안의 `/usr/share/licenses/ffmpeg/`에 FFmpeg가 배포하는 `COPYING.LGPLv2.1`과 `LICENSE.md`가 들어 있습니다. VOD Recorder의 라이선스와 이 문서는 `/usr/share/licenses/vodrecorder/`에 있습니다.
- **바꿔 쓰기**: 다른 FFmpeg를 쓰려면 이미지 안의 두 파일을 바꾸거나, 환경변수 `LIVE_RECORDER_FFMPEG`·`LIVE_RECORDER_FFPROBE`에 다른 경로를 적습니다.

## 후처리 작업기 이미지 (GPL 2 이상)

후처리(재인코딩)를 쓸 때만 함께 띄우는 작업기 이미지(`Dockerfile.worker`)에는 인코더가 든 FFmpeg가 따로 들어 있습니다. 녹화기 이미지에는 들어가지 않습니다.

| 항목 | 값 |
|---|---|
| 판 | 9.0.3 (녹화기와 같은 공식 소스, 같은 SHA-256) |
| 위치 | 작업기 이미지의 `/opt/reencode/bin/ffmpeg`, `/opt/reencode/bin/ffprobe` |
| 고친 곳 | 없음. 공식 소스를 그대로 빌드합니다 |
| 빌드 옵션 | `--disable-autodetect --disable-doc --disable-debug --disable-ffplay --disable-network --enable-gpl --enable-libx264 --enable-libx265 --enable-libsvtav1 --enable-vaapi --enable-libdrm --enable-ffnvcodec --enable-nvenc --enable-libvpl --enable-zlib --enable-pthreads` (`--enable-libvpl`은 amd64만) |
| 외부 라이브러리 | x264(GPL 2 이상), x265(GPL 2 이상), SVT-AV1(BSD-3-Clause-Clear), libva·libdrm(MIT), libvpl(MIT), nv-codec-headers(MIT, 빌드 때 헤더만). 모두 Debian 13 저장소의 묶음입니다 |
| GPU 드라이버 | Mesa VA-API 드라이버(MIT), Intel Media Driver(MIT·BSD-3-Clause), Intel oneVPL GPU 런타임(MIT, amd64만) |

- x264·x265를 쓰므로 작업기 이미지의 FFmpeg는 **GPL 2 이상**입니다(`--enable-gpl`). 작업기 이미지를 다시 배포할 때는 GPL이 정한 대로 소스를 함께 내어 주어야 합니다.
- **소스를 받는 방법**: FFmpeg 소스는 위 녹화기 절과 같은 묶음입니다. 외부 라이브러리와 드라이버의 소스는 Debian이 제공합니다(<https://sources.debian.org>, 작업기 이미지 안에서 `dpkg -l`로 판을 볼 수 있습니다).
- **라이선스 전문**: 작업기 이미지 안의 `/usr/share/licenses/ffmpeg/`에 `COPYING.GPLv2`와 `LICENSE.md`가, `/usr/share/doc/<패키지>/copyright`에 각 라이브러리의 고지가 있습니다.
- 작업기는 녹화기와 별도 프로그램(별도 컨테이너)이며 녹화기 코드와 섞이지 않습니다. VOD Recorder 자체의 라이선스(Unlicense)는 바뀌지 않습니다.

## 치지직 자동 시청 작업기 이미지 (직접 빌드)

자동 시청을 쓸 때만 직접 빌드하는 이미지 두 개입니다. 저장소는 이 이미지를 올리지 않습니다. 녹화기 이미지에는 아래 소프트웨어가 들어가지 않습니다.

| 구성요소 | 위치 | 라이선스 |
|---|---|---|
| Google Chrome | 작업기 이미지 | Google Chrome 서비스 약관. **재배포할 수 없습니다.** 빌드할 때 Google 저장소에서 받습니다 |
| 시청 핵심 소스 | `vendor/chzzk-log-ssalmuk/`, 이미지의 `/opt/ssalmuk/lib/chzzk_log_ssalmuk` | [MIT](../vendor/chzzk-log-ssalmuk/LICENSE). 이미지의 `/usr/share/licenses/chzzk-log-ssalmuk/`에도 있습니다 |
| Playwright(파이썬) | 작업기 이미지 | Apache-2.0. 드라이버의 고지는 꾸러미 안에 있습니다 |
| Node.js | 작업기 이미지 | MIT와 포함된 구성요소의 라이선스. [공식 배포본](https://nodejs.org/en/blog/release/v26.15.1)의 고지는 이미지의 `/usr/share/licenses/nodejs/LICENSE`에 있습니다 |
| greenlet | 작업기 이미지 | MIT, PSF-2.0 |
| Xvfb, PulseAudio, tini, Noto CJK 글꼴 | 작업기 이미지 | Debian 꾸러미. 각 고지는 이미지의 `/usr/share/doc/<패키지>/copyright` |
| Squid | 프록시 이미지 | GPL 2 이상. Debian 꾸러미 |
| `seccomp/chrome-docker.json` | 저장소(이미지에 넣지 않음) | Apache-2.0(`seccomp/LICENSE-Apache-2.0`). moby 프로젝트의 Docker 기본 seccomp 프로필에 규칙 하나를 더했습니다 |

## 기반 이미지 (Debian, Python)

이미지는 Docker 공식 이미지 `python:3.15.3-slim-trixie`를 바탕으로 합니다. 여기에는 Debian 13의 기본 패키지(GNU C 라이브러리, coreutils, bash, OpenSSL, zlib 등)와 CPython이 들어 있습니다. 이미지를 만들 때 `apt-get upgrade`로 그 시점까지 나온 Debian 보안 갱신을 받습니다.

- 패키지마다 라이선스가 다릅니다(GPL, LGPL, BSD, Apache-2.0 등). 패키지별 저작권과 라이선스 고지는 이미지 안의 `/usr/share/doc/<패키지>/copyright`에 있습니다.
- 소스는 Debian이 제공합니다: <https://sources.debian.org>. 이미지에 든 패키지 목록과 판은 `docker run --rm --entrypoint dpkg <이미지> -l`로 볼 수 있습니다.
- CPython은 [PSF 라이선스](https://docs.python.org/3/license.html)입니다.
- 이 저장소는 이 패키지들을 고치지 않습니다.

## 파이썬 라이브러리

`/opt/venv`에 PyPI에서 받은 그대로 들어 있습니다. 각 라이브러리의 라이선스 파일은 이미지 안의 `/opt/venv/lib/python3.15/site-packages/<이름>-<판>.dist-info/`에 있습니다.

| 라이브러리 | 라이선스 |
|---|---|
| FastAPI, Pydantic, pydantic-core, anyio, h11, annotated-types, typing-inspection | MIT |
| Starlette, Uvicorn, httpx, httpcore, click, idna | BSD-3-Clause |
| typing_extensions | PSF-2.0 |
| certifi | MPL-2.0 |
| yt-dlp (유튜브 포함 이미지·`[youtube]` 선택 설치) | Unlicense |
| yt-dlp-ejs (유튜브 포함 이미지·`[youtube]` 선택 설치) | Unlicense, MIT, ISC |
| deno (PyPI 꾸러미에 든 Deno 실행 파일, 유튜브 포함 이미지·`[youtube]` 선택 설치) | MIT. Deno가 포함하는 구성요소(V8 등)는 각자의 라이선스 |

정확한 목록과 판은 `docker run --rm --entrypoint /opt/venv/bin/pip <이미지> list`로 볼 수 있습니다.

## 보증

위 소프트웨어는 모두 각 라이선스가 정한 대로 보증 없이 제공됩니다.

## 치지직 채팅 작업기

치지직 채팅 프로토콜 동작은 kimcore/chzzk를 참고했습니다.
[저작권과 MIT 허락 문구](../THIRD_PARTY_NOTICES)를 소스와 작업기 이미지에 포함합니다.
웹소켓 연결에는 websockets를 사용합니다. 패키지의 라이선스는 작업기 이미지의 설치 메타데이터에 있습니다.
