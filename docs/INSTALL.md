# VOD Recorder 설치

VOD Recorder는 치지직·유튜브·씨미의 실시간 방송을 녹화하고 다시보기·영상을 받는 도구입니다. 웹 화면으로 씁니다. 컨테이너 이미지로 쓰거나, 리눅스·macOS에 직접 설치해 쓸 수 있습니다.

## 시험한 조합

| 운영체제 | 파이썬 | 비고 |
|---|---|---|
| 리눅스 x86_64 | 3.13, 3.15 | 전체 시험 통과 |
| 리눅스 arm64 | 3.15(컨테이너 이미지) | 이미지는 두 아키텍처를 가리지 않게 만듭니다. 실기 확인 전입니다 |
| macOS(Apple Silicon) | 3.13 이상 | 운영체제에 기대는 부분을 맞춰 두었습니다. 실기 확인 전입니다 |

필요한 파이썬은 **3.13 이상**입니다. 3.12 이하에서는 설치되지 않습니다.

## 1. 컨테이너로 쓰기

### Docker Compose

허브 하나와 플랫폼마다 하나씩, 모두 네 컨테이너로 띄웁니다. 웹 화면은 허브가 내고 포트도 허브만 엽니다. 플랫폼 컨테이너는 허브와만 이어지는 망에 있고 자기 폴더만 씁니다. 한 플랫폼에 문제가 생기거나 다시 띄워도 다른 플랫폼의 녹화는 이어집니다.

저장소의 `compose.yaml`을 새 폴더에 두고 그 폴더에서 실행합니다.

```sh
mkdir -p vodrecorder/{data,logs}/{hub,chzzk,youtube,cime} recordings/{chzzk,youtube,cime}
sudo chown -R 10001:10001 vodrecorder recordings
(umask 077; for p in CHZZK YOUTUBE CIME; do echo "LINK_SECRET_$p=$(openssl rand -hex 32)"; done > .env)
docker compose up -d
docker compose logs hub          # 첫 설정 코드가 찍힙니다
```

브라우저로 `http://127.0.0.1:8080`에 들어가 코드와 관리자 이름·비밀번호를 넣고, 쓸 플랫폼을 켭니다.

- `.env`에는 허브와 플랫폼이 서로를 확인하는 값이 들어갑니다. 비밀번호처럼 다루십시오. 바꾸면 네 컨테이너를 함께 다시 만듭니다. 파일로 넘길 때(`LIVE_RECORDER_LINK_SECRET_FILE_<플랫폼>`)는 소유자만 읽도록 권한을 `0600` 또는 `0400`으로 맞추십시오(더 넓으면 기동 시 플랫폼 이름만 담은 경고 로그를 남깁니다).
- 쓰지 않는 플랫폼은 켜지 않으면 됩니다. 컨테이너까지 없애려면 `compose.yaml`에서 그 서비스와 망, 허브 쪽의 그 이름을 함께 지웁니다.
- 멈출 때는 녹화를 닫고 파일을 정리하도록 120초까지 기다립니다(`stop_grace_period`).
- 명령줄은 다룰 컨테이너에서 씁니다. 계정은 `docker compose exec hub python -m live_recorder account status`, 채널은 `docker compose exec chzzk python -m live_recorder channel list`처럼 합니다.

새 판으로 올릴 때는 릴리스에 나온 판 번호로 `compose.yaml`과 `compose.chat.yaml`(쓰는 경우)의 이미지 태그를 모두 맞춥니다. 같은 덧붙임 파일을 지정해 `docker compose pull`이 성공한 뒤 `docker compose up -d`를 실행합니다. 현재 예시는 0.5.2로 고정되어 있습니다.

**rootless Podman**에서는 `chown` 대신 `compose.podman.yaml`을 함께 적습니다. 폴더를 내 계정 소유 그대로 씁니다. SELinux를 쓰는 호스트에서는 처음 한 번 라벨을 맞춥니다.

```sh
chcon -Rt container_file_t vodrecorder recordings
podman compose -f compose.yaml -f compose.podman.yaml up -d
```

### 컨테이너 하나로 쓰기

직접 빌드한 이미지에는 세 플랫폼이 모두 들어가고, 컨테이너 하나 안에서 허브와 플랫폼이 나뉘어 뜹니다.

```sh
docker build -t vodrecorder .
docker run -d --init --name vodrecorder -p 127.0.0.1:8080:8080 \
  -v "$PWD/vodrecorder/data:/data" -v "$PWD/vodrecorder/logs:/logs" -v "$PWD/recordings:/recordings" \
  --stop-timeout 120 vodrecorder
docker logs vodrecorder   # 첫 설정 코드가 찍힙니다
```

이미지 안의 위치는 자료 `/data`, 로그 `/logs`, 녹화 `/recordings`입니다(이미지가 환경변수로 정합니다).

### 넣을 플랫폼 고르기

넣을 플랫폼은 빌드 인자 `PLATFORMS`로 고를 수 있습니다(기본값 `chzzk,youtube,cime`). 고르지 않은 플랫폼의 코드와 도구는 이미지에 넣지 않습니다(`youtube`를 빼면 `yt-dlp`·`yt-dlp-ejs`·`deno`도 빠집니다). 값을 비우면 허브만 든 이미지가 되고, 하나만 적으면 그 플랫폼의 이미지가 됩니다. 모르는 이름이 있으면 빌드를 거부합니다. Compose에 쓸 이미지 넷을 직접 만들려면 다음처럼 합니다.

```sh
docker build --build-arg PLATFORMS= -t ghcr.io/pcbis/vodrecorder:0.5.2 .
for p in chzzk youtube cime; do docker build --build-arg PLATFORMS=$p -t ghcr.io/pcbis/vodrecorder-$p:0.5.2 .; done
```

### 0.4.1에서 올리기

0.5.0부터 자료 폴더를 허브와 플랫폼마다 나눠 씁니다. 옮기는 도구는 옛 자료를 읽기만 하고 새 폴더에 따로 만들므로, 문제가 생기면 옛 폴더와 옛 이미지로 돌아갈 수 있습니다. 녹화 파일은 옮기지 않습니다.

먼저 옛 화면에서 다음을 확인합니다.

- 0.4.1보다 낮은 판이면 0.4.1로 올려 한 번 띄웁니다.
- 녹화, 마무리, 합치기, 후처리가 모두 끝났고, 받는 중·대기·일시정지인 다운로드가 없어야 합니다. 남아 있으면 옮기는 도구가 까닭을 알리고 멈춥니다.
- 채널의 저장 폴더는 `chzzk/`처럼 그 플랫폼의 폴더 안이어야 합니다. 따로 정하지 않은 채널은 이미 그렇습니다. 밖에 둔 채널은 올린 뒤 채널 수정에서 저장 폴더를 바꿀 때까지 녹화하지 않습니다.

옛 설치에서 `LIVE_RECORDER_YOUTUBE=off` 또는 `LIVE_RECORDER_CIME=off`로 플랫폼을 껐다면, 아래 변환과 대조에 같은 옵션을 넣습니다. 두 플랫폼 모두 껐다면 예시의 `#`을 뗍니다. 하나만 껐다면 그 플랫폼의 `--disable-platform <이름>`만 남깁니다.

#### Docker로 쓰던 경우

`docker run`으로 띄웠든 Compose로 띄웠든 아래 순서로 올립니다. 올린 뒤에는 Compose로 씁니다(`docker compose version`이 답해야 합니다). 명령은 `bash`에서 실행합니다. macOS처럼 기본 셸이 다르면 먼저 `bash`를 입력하고, `docker` 앞에 `sudo`를 붙여 쓰던 분은 `sudo bash`를 입력합니다. 윈도우의 Docker Desktop은 WSL 안에서 합니다.

**1. 옛 자료의 위치를 확인하고 새 이미지를 받습니다.** 옛 서버는 켜 둔 채로 합니다. 컨테이너 이름이 `vodrecorder`가 아니면 아래에서도 바꿉니다.

```sh
docker inspect -f '{{range .Mounts}}{{.Destination}} = {{.Source}}{{println}}{{end}}' vodrecorder
docker port vodrecorder
for i in vodrecorder vodrecorder-chzzk vodrecorder-youtube vodrecorder-cime; do docker pull ghcr.io/pcbis/$i:0.5.2; done
```

`/data`와 `/recordings`의 오른쪽에 나온 폴더를 3단계에서 씁니다.

**2. 옛 서버를 끝냅니다.** 옛 자료가 있는 폴더(Compose로 띄웠다면 옛 `compose.yaml`이 있는 폴더)로 옮겨 갑니다. 띄운 방법에 맞는 것 하나만 실행합니다.

`docker run`으로 띄웠다면 옛 컨테이너를 지우지 않고 이름만 바꿔 둡니다.

```sh
docker update --restart=no vodrecorder
docker stop -t 120 vodrecorder
docker rename vodrecorder vodrecorder-0.4.1
```

Compose로 띄웠다면 다음과 같이 합니다. 작업기를 함께 띄웠다면 그때 쓴 `-f` 옵션을 `down` 앞에 그대로 붙입니다. 빠뜨리면 옛 작업기가 남아 새 작업기와 함께 돕니다.

```sh
docker compose down
mv compose.yaml compose-0.4.1.yaml
```

이제 옛 자료 폴더를 통째로 복사해 백업해 둡니다(예: `sudo cp -a data data-backup`).

**3. 자료를 옮기고 새 `compose.yaml`을 만듭니다.** 같은 폴더에서 실행합니다. 맨 위의 두 폴더를 1단계에서 확인한 값으로 고칩니다.

```sh
(
  set -e
  old_data="$PWD/data"            # 1단계에서 /data 오른쪽에 나온 폴더
  recordings="$PWD/recordings"    # 1단계에서 /recordings 오른쪽에 나온 폴더(예: /srv/recordings)
  set --
  # set -- --disable-platform youtube --disable-platform cime
  if ! sudo test -d "$old_data" || ! sudo test -d "$recordings"; then
    echo '옛 자료 폴더나 녹화 폴더가 없습니다. 맨 위의 두 줄을 고칩니다.' >&2
    exit 1
  fi
  if [ -e compose.yaml ]; then
    echo 'compose.yaml이 이미 있습니다. 2단계를 마쳤는지 보고, 필요 없는 파일이면 이름을 바꿉니다.' >&2
    exit 1
  fi
  curl -fsSL -o compose.yaml.new https://raw.githubusercontent.com/PCBiS/VODRecorder/v0.5.2/compose.yaml
  mkdir -p vodrecorder
  sudo chown 10001:10001 vodrecorder
  docker run --rm -v "$old_data:/old:ro" -v "$PWD/vodrecorder:/new" --entrypoint python ghcr.io/pcbis/vodrecorder:0.5.2 \
    -m live_recorder.splitmigrate convert --source /old --out /new/data "$@"
  docker run --rm -v "$old_data:/old:ro" -v "$PWD/vodrecorder:/new" --entrypoint python ghcr.io/pcbis/vodrecorder:0.5.2 \
    -m live_recorder.splitmigrate verify --source /old --out /new/data "$@"
  for p in hub chzzk youtube cime; do
    sudo mkdir -p "vodrecorder/data/$p" "vodrecorder/logs/$p"
  done
  sudo chown -R 10001:10001 vodrecorder
  for p in chzzk youtube cime; do
    sudo mkdir -p "$recordings/$p"
    sudo chown 10001:10001 "$recordings/$p"
  done
  if [ -e .env ]; then mv .env .env-0.4.1; fi
  umask 077
  for p in CHZZK YOUTUBE CIME; do
    secret="$(openssl rand -hex 32)"
    echo "LINK_SECRET_$p=$secret"
  done > .env
  umask 022
  sed "s|- \./recordings|- $recordings|" compose.yaml.new > compose.yaml
  rm compose.yaml.new
  echo '옮기기를 마쳤습니다.'
)
```

`결과=통과`와 `옮기기를 마쳤습니다.`가 모두 나온 뒤에만 다음으로 갑니다. 도중에 멈추면 까닭을 해결하고 `sudo rm -rf vodrecorder/data`로 새로 만든 자료만 지운 뒤 같은 묶음을 다시 실행합니다. 옛 자료는 읽기만 하므로 그대로 있습니다.

치지직 자동 시청을 쓰고 있었다면 `convert`가 `ext/chzzk_log_ssalmuk`에 정리되지 않은 DB가 있다며 멈출 수 있습니다. 0.4.1은 정상으로 끝나도 시청 기록 일부를 옆 파일에 남기기 때문입니다. 아래 명령으로 합친 뒤 3단계를 다시 실행합니다. `(0, 0, 0)`이 나와야 합니다. 옛 자료를 고치는 명령이므로 먼저 2단계의 백업을 해 둡니다. `$PWD/data`는 3단계의 `old_data`와 같은 폴더로 고칩니다.

```sh
docker run --rm -v "$PWD/data:/old" --entrypoint python ghcr.io/pcbis/vodrecorder:0.5.2 \
  -c 'import sqlite3; print(sqlite3.connect("/old/ext/chzzk_log_ssalmuk/watch.sqlite3").execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone())'
```

**4. 설정을 옮기고 새 서버를 띄웁니다.** 1단계에서 본 포트가 `127.0.0.1:8080`이 아니었다면 `compose.yaml`의 `ports`를 옛 값으로 고칩니다. 아래의 환경변수와 작업기도 확인합니다.

옛 `compose.yaml`이나 `docker run -e`에 직접 적은 환경변수는 용도에 맞는 서비스에 옮깁니다.

- 웹 접속·역방향 프록시 관련 값(`LIVE_RECORDER_ALLOWED_WEB_HOSTS`, `LIVE_RECORDER_TRUSTED_PROXIES`, `LIVE_RECORDER_PROXY_SECRET`)과 알림 이름(`LIVE_RECORDER_NOTIFY_LABEL`)은 `hub`에 적습니다.
- 녹화에 쓰는 값은 해당 플랫폼 서비스에 적습니다. 예를 들어 `LIVE_RECORDER_API_BASE`와 `LIVE_RECORDER_USER_STATUS_URL`은 `chzzk`에 적습니다. 녹화 폴더는 3단계에서 새 Compose에 넣었습니다.
- `LIVE_RECORDER_YOUTUBE=off`와 `LIVE_RECORDER_CIME=off`는 앞에서 지정한 변환 옵션으로 반영합니다. 이후에는 허브의 전역설정 > 플랫폼에서 켜거나 끕니다.

채팅·시청·후처리 작업기를 쓰고 있었다면 그 덧붙임 파일을 같은 판의 것으로 바꾸고, 아래 두 명령에 같은 `-f` 옵션을 넣습니다. 작업기의 자료 폴더는 그대로 씁니다. 시청·후처리 작업기는 각 설치 안내에 따라 먼저 빌드합니다. 후처리 작업기의 덧붙임 파일에 적힌 `./recordings`도 3단계의 녹화 폴더로 바꿉니다.

다 맞췄으면 띄웁니다. 로그인은 옛 계정 그대로입니다.

```sh
docker compose up -d
docker compose ps          # 넷이 모두 healthy가 되는지 봅니다
```

#### 직접 설치해 쓰던 경우

서버를 끝내고 새 판을 설치한 뒤, 옛 자료 폴더의 이름을 바꾸고 그것을 원본으로 옮깁니다. 서비스로 등록했다면 서비스 파일도 새 것으로 바꿉니다([갱신과 제거](#갱신과-제거)). 아래는 리눅스의 기본 위치입니다.

```sh
(
  set -e
  set --
  # set -- --disable-platform youtube --disable-platform cime
  mv ~/.local/share/vod-recorder ~/.local/share/vod-recorder-0.4.1
  py="$(pipx environment --value PIPX_LOCAL_VENVS)/vod-recorder/bin/python"
  "$py" -m live_recorder.splitmigrate convert --source ~/.local/share/vod-recorder-0.4.1 --out ~/.local/share/vod-recorder "$@"
  "$py" -m live_recorder.splitmigrate verify --source ~/.local/share/vod-recorder-0.4.1 --out ~/.local/share/vod-recorder "$@"
)
```

직접 설치한 서버도 `verify`가 `결과=통과`라고 답한 뒤에 띄웁니다.

#### 올린 뒤 달라지는 것

- 계정, 알림 설정, 접근 키, 채널, 녹화 기록, 쿠키는 그대로 이어집니다. 플랫폼은 이전의 켜짐·꺼짐 상태로 뜹니다. 옛 로그 파일은 옮기지 않습니다.
- API를 쓰는 프로그램은 주소를 바꿔야 합니다. `/api/channels`가 `/p/chzzk/api/channels`처럼 플랫폼마다 나뉩니다([API 안내](API.md)).
- 새 다운로드는 `recordings/<플랫폼>/downloads/`에 저장합니다. 예전에 받은 파일은 그 자리에 남습니다. 허브의 **전역설정 > 파일 관리자 > 추가 폴더**에 옛 다운로드 폴더(기본 `/recordings/replay`)를 넣어야 허브의 파일 탭과 아카이브 후보에 나옵니다. 추가 폴더에 녹화 폴더 전체(예: `/recordings`)를 넣어 뒀다면 그 항목을 빼야 설정을 저장할 수 있습니다. 플랫폼의 작업 목록에서도 내려받으려면 옛 다운로드 폴더(기본 `recordings/replay`)를 `- ./recordings/replay:/recordings/replay:ro`처럼 그 플랫폼의 `volumes`에 더합니다.

#### 0.4.1로 되돌리기

그 사이의 녹화 파일은 남지만 새 기록과 설정 변경은 옛 자료에 없습니다. `docker run`으로 쓰던 서버는 이름만 바꿔 둔 옛 컨테이너를 다시 띄웁니다.

```sh
docker compose down
docker start vodrecorder-0.4.1
```

Compose로 쓰던 서버는 먼저 `compose-0.4.1.yaml`의 이미지를 `:0.4.1`로 고칩니다. 보관한 `.env-0.4.1`이 있으면 `.env`로 되돌립니다.

```sh
docker compose down
docker compose -f compose-0.4.1.yaml up -d
```

새 판을 계속 쓰기로 했으면 옛 컨테이너(`docker rm vodrecorder-0.4.1`)와 옛 자료, 백업을 지웁니다.

### 치지직 채팅 작업기

채팅을 함께 수집하려면 [채팅 설치 안내](../chat_worker/README.md)에 따라 별도 공유 폴더와
작업기를 준비하세요. 녹화기는 작업기가 없어도 실행됩니다. 채팅을 쓰지 않으면 기본 구성만 사용합니다.

### 치지직 자동 시청 작업기

치지직 자동 시청은 네이버 계정 전체의 로그인을 다루는 선택 기능입니다. `docs/WATCH.md`의 경고를 읽은 뒤
그 문서의 설치 절차를 따라 주십시오. linux/amd64의 컨테이너 설치에서만 쓸 수 있습니다.

### ARM(arm64)으로 빌드하기

Dockerfile은 아키텍처를 가리지 않습니다. 기반 이미지는 여러 아키텍처를 담은 것이고, FFmpeg는 소스에서 빌드하며, deno는 x86_64와 aarch64 두 해시를 모두 고정해 둡니다.

```sh
# ARM 장비(예: Apple Silicon Mac, 라즈베리 파이 64비트)에서는 그대로
docker build -t vodrecorder .
# x86_64 장비에서 arm64 이미지를 만들 때(QEMU 에뮬레이션이 필요하고 오래 걸립니다)
docker buildx build --platform linux/arm64 -t vodrecorder:arm64 --load .
```

## 2. 설치해 쓰기 (리눅스·macOS)

### 준비: 파이썬과 FFmpeg

- **리눅스**: 배포판 꾸러미로 설치합니다. 예: `sudo apt install python3 pipx ffmpeg`(Debian·Ubuntu), `sudo dnf install python3 pipx ffmpeg`(Fedora).
  배포판의 파이썬이 3.13보다 낮으면 `uv python install 3.13`이나 배포판의 새 판 꾸러미로 3.13 이상을 준비합니다.
- **macOS**: [Homebrew](https://brew.sh)로 설치합니다. `brew install python@3.13 pipx ffmpeg`, 그다음 `pipx ensurepath`.

FFmpeg는 https와 hls·mp4·mpegts·aac 구성요소가 들어 있어야 합니다. 배포판과 Homebrew의 FFmpeg에는 들어 있습니다. 다른 자리에 둔 FFmpeg를 쓰려면 `LIVE_RECORDER_FFMPEG`, `LIVE_RECORDER_FFPROBE`에 경로를 적습니다.

### pipx로 설치

```sh
# 기본 설치(치지직·씨미 등 기본 의존만 포함. 유튜브 도구는 깔지 않음)
pipx install --python python3.13 ./vod-recorder    # 소스 폴더에서(또는 만든 휠 파일 경로)

# 유튜브까지 쓰려면 [youtube] 선택 의존을 함께 설치(yt-dlp·yt-dlp-ejs·deno 포함)
pipx install --python python3.13 './vod-recorder[youtube]'

vod-recorder --version
vod-recorder doctor                                 # 실행 환경 점검
```

`vod-recorder` 명령은 `python -m live_recorder`와 같은 일을 합니다. 유튜브에 쓰는 `yt-dlp`·`yt-dlp-ejs`·`deno`는 선택 의존 `[youtube]`에 들어 있어 기본 설치에서는 받지 않습니다.

`vod-recorder doctor`는 파이썬 판, ffmpeg·ffprobe와 필요한 구성요소, 유튜브용 도구, 저장 위치의 쓰기 권한과 여유 공간, 포트를 보고 모자란 것을 고치는 방법과 함께 알려 줍니다. 허브와 플랫폼마다의 폴더, 옛 자료, 소켓 경로 길이, 서버에 전달할 수 없는 `LIVE_RECORDER_` 환경변수도 봅니다. 아무것도 만들거나 고치지 않으며, 서버가 실행 중이어도 돌릴 수 있습니다. 유튜브용 도구가 없으면 서버는 뜨고, `doctor`에는 선택 항목으로 나오며 유튜브를 켤 때 자체 점검에서 막힙니다.

### 처음 실행과 첫 설정

```sh
vod-recorder web            # 기본은 127.0.0.1:8080
```

웹 화면을 맡는 허브와 플랫폼(치지직·유튜브·씨미)마다의 녹화 프로세스가 따로 뜹니다. 접속하는 주소는 하나입니다. 끝나 버린 프로세스는 간격을 늘려 가며 다시 띄우고, 그동안 다른 프로세스는 계속 돕니다. ffmpeg·ffprobe가 없거나 저장 위치에 쓸 수 없는 프로세스는 까닭을 표준 오류에 알리고 뜨지 않습니다. 0.4.1까지 쓰던 자료가 자료 폴더에 있으면 서버는 뜨지 않고 옮기는 방법을 안내합니다([0.4.1에서 올리기](#041에서-올리기)).

1. 표준 오류(터미널)에 **첫 설정 코드**가 한 번 찍힙니다. 다시 보려면 `vod-recorder account setup-code`.
   컨테이너 로그나 표준 오류를 중앙 로그 수집기로 모으는 환경에서는 첫 설정 코드가 수집기 보관소에 남을 수 있습니다. 계정을 만든 뒤 곧바로 코드가 삭제되는지 확인하고, 외부로 모이는 로그는 접근 권한과 보관 기간을 짧게 제한하십시오.
2. 브라우저로 `http://127.0.0.1:8080`에 들어가 첫 설정 화면에서 코드와 관리자 이름·비밀번호를 넣습니다.
   설정 코드 단계가 필요 없으면 환경변수 `LIVE_RECORDER_SETUP_CODE=off`로 끌 수 있습니다. 끄면 코드 없이 계정을 만들 수 있으므로, 이 주소에 접속할 수 있는 누구나 먼저 계정을 만들 수 있습니다. 서버를 띄운 뒤 곧바로 계정을 만드십시오.
3. 처음에는 모든 플랫폼이 꺼져 있습니다. 전역설정 > 플랫폼에서 쓸 플랫폼의 "켜기"를 누릅니다. 고지가 있으면 읽고 동의합니다. 위쪽 줄에서 그 플랫폼 이름을 누른 뒤 채널을 추가합니다.
4. 다른 기기에서 쓰려면 역방향 프록시(HTTPS) 뒤에 두고, 직접 열어야 하면 `--host 0.0.0.0`(또는 `LIVE_RECORDER_HOST`)을 씁니다.
5. 이름(도메인)으로 열어 쓴다면 환경변수 `LIVE_RECORDER_ALLOWED_WEB_HOSTS`에 그 이름을 쉼표로 나눠 적어 두기를 권합니다(예: `rec.example.org`). 적어 두면 다른 이름의 `Host`로 온 요청은 400으로 거절합니다. IP 주소와 `localhost`는 늘 받습니다. 비워 두면 모든 이름을 받습니다. 악성 사이트가 자기 이름을 이 서버의 주소로 바꿔 가리키게 하는 공격(DNS 리바인딩)을 막는 데 쓰입니다.

요청 본문은 1 MiB까지 받습니다(쿠키 파일 올리기는 2 MiB). 넘으면 413으로 거절합니다. 동시 연결은 200개까지 받고 넘으면 503입니다. `LIVE_RECORDER_MAX_CONNECTIONS`(20 이상)로 바꿀 수 있습니다.
로그인 실패 제한은 주소마다 셉니다(IPv6는 /64 묶음 단위). 여러 곳에서 틀린 시도가 몰리면 로그인 확인을 조금 늦추고, 확인을 기다리는 요청이 16개를 넘으면 잠시 429로 돌려보냅니다.
녹화·다운로드 하위 프로세스에는 필요한 환경변수만 넘깁니다. 나가는 프록시(`HTTP_PROXY`·`HTTPS_PROXY`·`NO_PROXY`·`ALL_PROXY`)와 사설 인증서(`SSL_CERT_FILE`·`SSL_CERT_DIR`·`REQUESTS_CA_BUNDLE`) 설정은 넘깁니다. 역방향 프록시 뒤에서 쓸 때의 설정은 바로 아래 절에 모아 두었습니다.

### 역방향 프록시 설정

다른 기기에서 열어 쓸 때는 TLS를 끝내는 역방향 프록시 뒤에 두고, 허브(`hub`)에 아래 환경변수를 한 묶음으로 지정하십시오.

| 환경변수 | 기본값 | 설명 |
|---|---|---|
| `LIVE_RECORDER_TRUSTED_PROXIES` | 비어 있음 | 신뢰할 프록시 IP/CIDR(쉼표 구분). 비어 있으면 `X-Forwarded-For`·`X-Forwarded-Proto`를 무시하고 프로세스당 한 번 경고를 남깁니다 |
| `LIVE_RECORDER_PROXY_SECRET` | 비어 있음 | 공백 없는 ASCII 32자 이상. 프록시가 `X-Proxy-Secret` 헤더로 같은 값을 보낼 때만 전달 헤더를 믿습니다(같은 호스트의 다른 프로세스가 주소를 흉내 내는 배치에서 권장) |
| `LIVE_RECORDER_ALLOWED_WEB_HOSTS` | 비어 있음 | 허용할 `Host` 도메인(쉼표 구분, 예: `rec.example.org`). IP와 `localhost`는 늘 받으며 목록 밖 이름은 400으로 거절합니다 |
| `LIVE_RECORDER_COOKIE_SECURE` | `auto` | `always`(`1`·`true`도 가능)면 `HTTPS` 판별과 무관하게 세션 쿠키에 `Secure` 속성을 강제합니다. `auto`는 직접 `HTTPS`이거나 신뢰 프록시의 마지막 `X-Forwarded-Proto`가 `https`일 때만 붙입니다 |
| `LIVE_RECORDER_HSTS` | 꺼짐 | `1`로 두고 요청이 `HTTPS`로 들어올 때만 `Strict-Transport-Security: max-age=31536000; includeSubDomains` 응답 헤더를 붙입니다 |
| `LIVE_RECORDER_SESSION_MAX_HOURS` | `0`(제한 없음) | 양의 정수를 주면 계속 쓰더라도 로그인 뒤 그 시간이 지나면 세션을 만료시킵니다 |

외부 프록시에서는 허브·플랫폼 내부 제어 경로(`/internal` 및 `/internal/`)를 반드시 차단하고, `X-Forwarded-For`·`X-Forwarded-Proto`·`X-Forwarded-Host`·`X-Proxy-Secret`을 덮어써서 넘기십시오.

**Caddy 예시**

```caddy
rec.example.org {
    @internal path /internal /internal/*
    respond @internal 404

    reverse_proxy 127.0.0.1:8080 {
        header_up X-Forwarded-Proto {scheme}
        header_up X-Forwarded-Host {hostport}
        header_up X-Proxy-Secret {$LIVE_RECORDER_PROXY_SECRET}
    }
}
```

**Nginx 예시**

```nginx
server {
    listen 443 ssl http2;
    server_name rec.example.org;

    location = /internal { return 404; }
    location ^~ /internal/ { return 404; }

    location / {
        proxy_pass http://127.0.0.1:8080;
        proxy_set_header Host $http_host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header X-Forwarded-Host $http_host;
        proxy_set_header X-Proxy-Secret "YOUR_PROXY_SECRET";
    }
}
```

- 비-443 포트(예: `https://rec.example.org:8443`)에서 출처 검사가 포트가 빠져 403으로 거절하지 않도록 Caddy는 `{hostport}`, Nginx는 `$http_host`를 쓰십시오.
- 전달 헤더가 여러 줄로 들어와도 앱은 신뢰 프록시에서 온 경우 마지막 값을 씁니다. 다만 출처 검사의 `https://` 스킴 강제는 신뢰 프록시에서 `X-Forwarded-Proto` 값이 정확히 1개(`https`)로 올 때만 동작하므로, 여러 값을 이어 붙이지 않게 하십시오.
- `X-Forwarded-Proto`가 빠지면 외부 스킴을 단정하지 못해 일부 스킴 검사가 동작하지 않으므로 프록시가 항상 채우게 하십시오.
- `LIVE_RECORDER_HSTS=1`은 실제로 모든 접속을 `HTTPS`로 돌린 뒤에만 켜십시오.

### 추가 선택 환경변수

| 환경변수 | 기본값 | 설명 |
|---|---|---|
| `LIVE_RECORDER_FM_ALLOWED_BASES` | 비어 있음(제한 없음) | 파일 관리자 허용 루트를 이 절대 경로 목록(쉼표 구분) 하위만으로 제한합니다 |
| `LIVE_RECORDER_TELEGRAM_ALLOWED_USERS` | 비어 있음(채팅방만 확인) | 허브 전용. 텔레그램 알림 단추(`callback_query`) 누름을 허용할 정수 사용자 ID 목록(쉼표 구분). 오타·비정수·빈 목록만 주면 기동을 거부합니다 |
| `LIVE_RECORDER_ARCHIVE_HOURLY_LIMIT` | `1000` | 허브 아카이브 API의 시간당 원본 삭제 한도(`0` 이상 정수) |
| `LIVE_RECORDER_ARCHIVE_CANDIDATE_TTL` | `86400`(초) | 허브 아카이브 삭제 후보 ID의 유효 시간(`1` 이상 정수) |
| `LIVE_RECORDER_ARCHIVE_ALLOWED_CIDRS` | 비어 있음(제한 없음) | 허브 아카이브 API 접속을 허용할 IP/CIDR 목록(쉼표 구분). 잘못된 CIDR만 설정되면 fail-closed로 403 거부됩니다 |

### 명령줄

명령이 볼 곳을 정해 줍니다. `account`는 그대로 쓰고, `settings`·`diagnostics`에는 `--hub`나 `--platform <이름>`을, `channel`·`cookie`·`status`·`sessions`·`start`·`stop`·`refinalize`에는 `--platform <이름>`(`chzzk`, `youtube`, `cime`)을 붙입니다.

```sh
vod-recorder status --platform chzzk
vod-recorder channel list --platform chzzk
vod-recorder settings show --hub
vod-recorder restart --platform chzzk    # 실행 중인 서버에서 그 플랫폼만 다시 시작
```

화면에서 플랫폼의 확장을 켜거나 끈 것은 `restart`로 그 플랫폼을 다시 시작하면 적용됩니다. 녹화 중이면 거부하며 `--force`를 붙이면 녹화를 닫고 다시 시작합니다.

### 자료 위치

정하지 않으면 운영체제 관례를 따릅니다.

| | 리눅스 | macOS |
|---|---|---|
| 자료(설정·기록·비밀 저장소) | `$XDG_DATA_HOME/vod-recorder` (기본 `~/.local/share/vod-recorder`) | `~/Library/Application Support/VOD Recorder` |
| 로그 | `$XDG_STATE_HOME/vod-recorder/logs` (기본 `~/.local/state/vod-recorder/logs`) | `~/Library/Logs/VOD Recorder` |
| 녹화 | `~/Videos/vod-recorder` | `~/Movies/VOD Recorder` |

그 아래는 다음과 같이 나뉩니다. `<이름>`은 `chzzk`, `youtube`, `cime`입니다.

| 위치 | 담는 것 |
|---|---|
| `<자료>/hub/` | 관리자 계정, 알림, 허브 설정 |
| `<자료>/<이름>/` | 그 플랫폼의 설정·채널·녹화 기록·쿠키 |
| `<로그>/hub/`, `<로그>/<이름>/` | 로그 파일 |
| `<녹화>/<이름>/` | 녹화한 파일 |

자료 폴더의 경로가 길어 `<자료>/<이름>/link.sock`이 103바이트를 넘으면 뜨지 않습니다. 명령줄(`--data-dir`, `--log-dir`, `--record-root`)이나 환경변수(`LIVE_RECORDER_DATA_DIR`, `LIVE_RECORDER_LOG_DIR`, `LIVE_RECORDER_RECORD_ROOT`)로 바꿀 수 있습니다. 자료 폴더만 정하면 로그는 그 아래 `logs`에 둡니다. 만든 폴더와 파일은 실행한 사용자만 읽을 수 있습니다. 서버의 위치를 바꿨으면 `doctor`·`account` 같은 명령에도 같은 값을 주어야 같은 자료를 봅니다.

### 서비스로 등록

**리눅스(systemd 사용자 서비스)**: 저장소의 `packaging/systemd/vod-recorder.service`를 씁니다.

```sh
mkdir -p ~/.local/share/vod-recorder ~/.local/state/vod-recorder ~/Videos/vod-recorder ~/.config/systemd/user
cp packaging/systemd/vod-recorder.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now vod-recorder
loginctl enable-linger "$USER"          # 로그아웃한 뒤에도 돌게
journalctl --user -u vod-recorder       # 첫 설정 코드와 서버 메시지
```

이 단위 파일은 새 권한을 얻지 못하게 하고(`NoNewPrivileges`), 시스템을 읽기 전용으로 두며(`ProtectSystem=strict`), 쓸 수 있는 경로를 위의 세 폴더로 한정하고(`ReadWritePaths`), 전용 임시 폴더(`PrivateTmp`)를 씁니다. 위치를 바꾸면 `Environment`와 `ReadWritePaths`를 함께 고칩니다. 쓸 경로는 미리 만들어 두어야 합니다.

서비스를 멈추면(`systemctl --user stop vod-recorder`) 녹화를 닫고 플랫폼, 허브 순서로 끝냅니다. 플랫폼은 75초, 허브는 15초까지 기다리며, 그동안 명령이 돌아오지 않을 수 있습니다. 단위 파일의 대기 시간은 120초입니다.

**macOS(launchd, 실기 확인 전)**: 저장소의 `packaging/launchd/dev.vodrecorder.plist`에서 `USERNAME`을 바꾼 뒤 씁니다. 멈출 때는 120초까지 기다립니다.

```sh
mkdir -p ~/Library/Logs/"VOD Recorder"
cp packaging/launchd/dev.vodrecorder.plist ~/Library/LaunchAgents/
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/dev.vodrecorder.plist
cat ~/Library/Logs/"VOD Recorder"/launchd.err.log   # 첫 설정 코드
launchctl bootout gui/$(id -u)/dev.vodrecorder      # 멈추기
```

### 갱신과 제거

0.4.1까지의 판에서 올린다면 먼저 [0.4.1에서 올리기](#041에서-올리기)를 봅니다.

```sh
pipx upgrade vod-recorder            # 또는 새 판의 소스·휠로 pipx install --force
pipx install --force --python python3.13 './vod-recorder[youtube]'   # 유튜브를 계속 쓰거나 나중에 더할 때
pipx uninstall vod-recorder          # 프로그램만 지웁니다. 자료·로그·녹화 폴더는 남습니다
```

예전 판에서 `pipx install vod-recorder`로 유튜브를 쓰다가 올릴 때는 위처럼 `[youtube]`를 붙여 다시 설치하십시오. 서비스로 등록했다면 갱신한 뒤 서비스 파일(단위 파일·plist)도 새 것으로 다시 복사하고(systemd는 `systemctl --user daemon-reload`) `systemctl --user restart vod-recorder`(macOS는 bootout 뒤 bootstrap)로 다시 시작합니다. 유튜브용 yt-dlp는 설정 화면에서 더 새 판으로 바꿔 쓸 수 있고, 되돌리면 설치된 기본 판을 씁니다.

## 후처리(재인코딩) 작업기 (선택)

녹화가 끝난 파일을 HEVC 같은 다른 코덱으로 다시 인코딩하려면 작업기 컨테이너를 하나 더 띄웁니다. 작업기가 없으면 "후처리"는 설정·확장 목록에 나오지 않습니다. 인코딩은 CPU(또는 GPU)를 많이 쓰므로 녹화와 같은 서버에서 돌린다면 "녹화 중 동작"을 "멈춤"(기본)으로 두십시오.

작업기 이미지는 저장소의 `Dockerfile.worker`로 만듭니다. 인코더가 든 FFmpeg를 소스에서 빌드하므로 처음 빌드는 오래 걸립니다. 작업기 이미지의 FFmpeg는 GPL 2 이상입니다([다른 소프트웨어 고지](THIRD-PARTY.md)).

```sh
mkdir -p reencode-queue recordings/.reencode-staging
sudo chown 10001:10001 reencode-queue recordings/.reencode-staging
docker compose -f compose.yaml -f compose.reencode.yaml build reencode
docker compose -f compose.yaml -f compose.reencode.yaml up -d
```

- 허브와 작업기가 같은 `recordings` 폴더와 `reencode-queue` 폴더를 씁니다. 결과를 같은 파일 시스템 안에서 옮기므로 `.reencode-staging`은 녹화 폴더 안에 두어야 합니다.
- rootless Podman에서는 `chown`을 하지 않고, `compose.podman.yaml`을 함께 적고, `compose.reencode.yaml`의 `userns_mode` 줄을 켭니다. SELinux를 쓰면 두 폴더의 라벨도 위와 같이 맞춥니다.
- 작업기는 뜰 때 쓸 수 있는 인코더와 장치를 짧은 시험 인코딩으로 찾습니다. 설정 > 후처리에서 결과를 볼 수 있습니다.
- 직접 적은 FFmpeg 인자(고급)는 허브에 `REENCODE_ALLOW_CUSTOM: "1"`, 작업기에 `REENCODE_WORKER_ALLOW_CUSTOM: "1"`을 둘 다 넣어야 쓸 수 있습니다.

## 3. 윈도우

윈도우는 직접 지원하지 않습니다. 실행하면 안내를 보이고 끝납니다. WSL(Windows Subsystem for Linux)에 리눅스를 설치해 그 안에서 위의 리눅스 방법을 따르거나, Docker Desktop으로 컨테이너 이미지를 쓰십시오.

## 라이선스

VOD Recorder는 [Unlicense](../LICENSE)입니다. 컨테이너 이미지에는 FFmpeg(LGPL 2.1 이상) 등 다른 프로젝트의 소프트웨어가 들어 있으며, 그 고지는 [THIRD-PARTY.md](THIRD-PARTY.md)와 이미지 안의 `/usr/share/licenses/`에 있습니다. 이미지를 만들 때 `--build-arg SOURCE_URL=<저장소 주소>`를 주면 이미지 라벨에 소스 주소와 고지 문서의 주소가 들어갑니다.
