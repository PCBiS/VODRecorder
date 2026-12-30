# 치지직 자동 시청 (통나무 파워)

녹화기에 등록한 네이버 로그인으로 치지직 방송을 계속 시청해 통나무 파워 보상을 받는 선택 기능입니다. 시청은 녹화기와 따로 도는 작업기 컨테이너가 Google Chrome으로 합니다. 작업기를 설치하고 "시청" 확장을 켜야 동작하며, 그러지 않으면 아무것도 바뀌지 않습니다.

> [!CAUTION]
> **이 기능은 네이버 계정 전체의 로그인을 컨테이너 안의 브라우저에 맡깁니다. 아래를 모두 읽으시고, 위험을 받아들일 수 없으면 쓰지 마십시오.**
>
> - 치지직 쿠키(`NID_AUT`, `NID_SES`)는 치지직 전용이 아니라 **네이버 계정 로그인 그 자체**입니다. 확장을 켜면 쿠키 탭에 저장한 쿠키가 작업기로 자동으로 넘어갑니다. 이 쿠키나 작업기의 자료 폴더(`watch-data`: 쿠키 파일과 로그인된 Chrome 프로필)를 손에 넣은 사람은 그 계정으로 로그인한 것과 같습니다. 메일·블로그·카페·개인정보는 물론 **네이버페이(결제·포인트·송금)** 같은 돈이 걸린 기능에도 닿습니다. 결제에는 2차 인증 같은 관문이 더 있지만 그것만 믿지 마십시오.
> - 바깥 웹 콘텐츠(방송 페이지, 광고)를 받는 브라우저가 로그인된 채로 하루 종일 돕니다. 브라우저나 이 도구의 결함, 잘못된 배포는 곧 계정 유출로 이어질 수 있습니다. 보안 대책을 넣었지만 위험이 없어지지는 않습니다.
> - 자동 시청으로 보상을 받는 것은 치지직·네이버 이용약관이나 운영 정책에 어긋날 수 있습니다. **약관은 직접 읽고 판단해 주십시오.**
> - 계정 제재, 보상 회수, 계정 도용, 금전 피해를 포함해 **이 기능을 써서 생기는 모든 결과의 책임은 전적으로 사용자에게 있습니다.** 이 소프트웨어는 어떤 보증도 없이 있는 그대로 제공됩니다.
>
> 피해를 줄이려면: 결제 수단을 등록하지 않은 계정을 써 주십시오. 녹화기 화면은 내부망이나 인증된 경로로만 열어 주십시오. 더 쓰지 않으면 [끄기와 지우기](#끄기와-지우기)대로 작업기를 멈추고 `watch-data`까지 지워 주십시오. 이상하면 네이버 비밀번호를 바꾸고 네이버의 로그인 기기 관리에서 세션을 끊어 주십시오.

## 하는 일

- 방송 중인 채널을 고정한 채널 → 자동 녹화가 켜진 치지직 녹화 채널 → 팔로우한 채널 순서로 하나 골라 시청합니다.
- 화질은 플레이어의 가장 낮은 항목(360p)이 기본이고 음량은 작게 둡니다. **광고는 건너뛰지 않고 끝날 때까지 기다립니다.**
- 5분 적립을 확인하고, 1시간 보상 버튼이 뜨면 받습니다. 그 채널에 쌓인 다른 보상(팔로우 등)은 화면 버튼이 아니라 치지직 웹이 쓰는 비공식 API로 받습니다(설정 > 시청의 "1시간 보상 외 다른 보상도 받기"로 끕니다). 재생이 멈추면 다시 재생, 새로고침, Chrome 재시작 순으로 복구합니다.
- 통나무는 통나무 기능을 켠 채널에서만 쌓입니다. 치지직이 화면이나 정책을 바꾸면 언제든 동작하지 않을 수 있습니다.
- **한 계정은 한 번에 한 방송만 적립됩니다.** 작업기가 시청하는 동안 같은 계정으로 다른 기기에서 치지직을 보면 한쪽에만 적립됩니다. 작업기를 두 곳에서 함께 돌리지 마십시오. 여러 계정을 쓰는 기능은 없습니다.
- 녹화와 따로 돕니다. 녹화기를 멈춰도 시청은 이어지고, 시청이 고장 나도 녹화는 그대로 진행됩니다.

## 필요한 것

- linux/amd64 호스트. Google Chrome이 다른 아키텍처의 리눅스 컨테이너를 지원하지 않습니다.
- Docker 28 이상과 Docker Compose. rootless Podman은 아래 [Podman](#podman) 절을 따라 주십시오.
- 비특권 user namespace를 허용하는 호스트(Chrome 샌드박스). 컨테이너 안에서 이 기능을 열어 주므로 호스트 커널을 최신으로 유지해 주십시오.
- 작업기에 메모리 1.5GB 정도, CPU 2개, 이미지에 디스크 2GB 정도. 360p로 하루 종일 시청하면 약 7.5GB를 내려받습니다. CPU가 1개인 호스트에서는 compose 파일의 `cpus`를 1로 낮춰야 컨테이너가 뜹니다.
- 컨테이너로 돌리는 녹화기 0.5.0 이상(허브와 치지직). pipx로 직접 설치한 녹화기에서는 쓸 수 없습니다.

## 설치 (Docker)

녹화기와 작업기의 판이 같아야 합니다. 저장소를 받아 그 폴더에서 진행합니다. 녹화기를 설치할 때 만든 `.env`와 자료 폴더(`vodrecorder`, `recordings`)도 그 폴더에 있어야 합니다.

1. 작업기 이미지 두 개를 빌드합니다.

   ```sh
   docker compose -f compose.yaml -f compose.watch.yaml build --pull --build-arg REFRESH=$(date +%Y%m%d) ssalmuk-worker ssalmuk-proxy
   ```

   **미리 만든 이미지는 제공하지 않습니다.** 이미지에 들어가는 Google Chrome은 재배포가 허락되지 않기 때문입니다. 빌드한 이미지를 공개 레지스트리에 올리지 마십시오.

2. 공유 폴더와 자료 폴더를 만들고 주인을 컨테이너 사용자(UID 10001)로 맞춥니다.

   ```sh
   mkdir -m 700 watchq watch-data && sudo chown 10001:10001 watchq watch-data
   ```

3. 녹화가 없는 시간에 띄웁니다. 치지직 컨테이너가 다시 만들어집니다.

   ```sh
   docker compose -f compose.yaml -f compose.watch.yaml up -d
   ```

   채팅 작업기를 함께 쓴다면 `-f compose.chat.yaml`도 같이 적습니다.

4. 작업기가 뜰 수 있는 환경인지 확인합니다. 마지막 줄 JSON이 `"pass": true`여야 합니다. 계정과 네트워크를 쓰지 않는 점검입니다.

   ```sh
   docker compose -f compose.yaml -f compose.watch.yaml run --rm --no-deps \
     --entrypoint "tini -- python -m ssalmuk_worker.selfcheck" ssalmuk-worker
   ```

5. 화면의 쿠키 탭에 치지직 쿠키를 저장합니다. 이미 있으면 그대로 씁니다.
6. 설정 > 일반 > 치지직의 "이 플랫폼의 확장"에서 **시청**을 켜고 치지직 컨테이너를 다시 시작합니다(`docker compose -f compose.yaml -f compose.watch.yaml restart chzzk`). 이때부터 시청을 시작합니다.

확장을 켜기 전에도 작업기 컨테이너는 떠 있지만 설정을 기다리기만 합니다. 쿠키를 받지 않고 Chrome으로 방송을 열지도 않습니다.

## 쓰는 법

- **시청 탭**: 지금 보는 채널과 화면, 오늘 적립, 기록을 봅니다. "쉬기"로 1·2·4시간 멈출 수 있습니다. 다른 기기에서 직접 볼 때 쓰십시오.
- **설정 > 시청**: 채널마다 통나무를 모을지, 팔로우한 채널을 넣을지, 고정 채널, 화질, 시청 시간대, 알림을 정합니다. "시청 멈춤"은 직접 풀 때까지 유지됩니다.
- **알림**: 로그인 필요, 버튼 깨짐, 복구 실패, 작업기 응답 없음은 늘 텔레그램으로 알립니다. 일일 요약과 1시간 보상 알림은 고를 수 있습니다.

## 갱신

**Chrome 보안 갱신을 받으려면 이미지를 주기적으로(적어도 한 달에 한 번) 다시 빌드해 주십시오.** 실행 중인 컨테이너의 Chrome은 스스로 갱신되지 않습니다. 오래된 Chrome에는 알려진 취약점이 있습니다. 위 1번과 3번 명령을 다시 실행하면 됩니다. 녹화기를 새 판으로 올릴 때는 저장소를 같은 판으로 맞추고 작업기도 다시 빌드합니다.

## 끄기와 지우기

**확장을 끄는 것만으로는 시청이 멈추지 않습니다.** 작업기는 녹화기가 꺼져 있어도 마지막 설정으로 계속 시청합니다(녹화기를 다시 시작해도 시청이 끊기지 않게 하려는 동작입니다). 잠깐 멈추려면 시청 탭의 "쉬기"나 설정 > 시청의 "시청 멈춤"을 쓰십시오. 완전히 끄려면 아래 순서로 합니다.

1. 작업기 컨테이너를 멈춥니다. 이때 시청이 끝납니다.

   ```sh
   docker compose -f compose.yaml -f compose.watch.yaml stop ssalmuk-worker
   ```

2. 설정에서 시청 확장을 끕니다. 그다음 두 컨테이너를 지우고 치지직 컨테이너를 원래 구성으로 다시 만듭니다(녹화가 없는 시간에 합니다).

   ```sh
   docker compose -f compose.yaml -f compose.watch.yaml rm -sf ssalmuk-worker ssalmuk-proxy
   docker compose -f compose.yaml up -d
   ```

3. **`watch-data` 폴더에는 네이버 로그인이 그대로 남아 있습니다.** 작업기가 멈춘 동안 쿠키 탭에서 쿠키를 지워도 이 폴더의 로그인은 지워지지 않습니다. 더 쓰지 않으면 `watch-data`와 `watchq`를 지워 주십시오.

## 보안 구성

| 대책 | 내용 |
|---|---|
| Chrome 샌드박스 | 켜져 있어야만 방송을 엽니다. 확인되지 않으면 멈춥니다. Docker 기본 seccomp 프로필로는 뜨지 않아 규칙 하나를 더한 [프로필](../seccomp/README.md)을 씁니다 |
| 컨테이너 권한 | 비루트 사용자, 모든 권한 제거, `no-new-privileges`, 읽기 전용 루트. 여는 포트가 없습니다 |
| 네트워크 | 작업기는 바깥으로 나가는 길이 없는 내부 망에만 붙습니다. 프록시가 이름을 푼 뒤 사설·루프백·링크 로컬 주소와 80·443 밖의 포트를 거부합니다. 녹화기와도 망이 나뉘어 있습니다 |
| 녹화기와의 연결 | 공유 폴더 `watchq`의 파일뿐입니다. 양쪽 모두 상대가 쓴 파일의 크기와 형식을 검사합니다 |
| 소스 확인 | Chrome은 Google 저장소의 서명 키 지문을 확인한 뒤 설치하고, 파이썬 의존성은 해시를 고정합니다 |

샌드박스는 웹 페이지를 그리는 프로세스만 가둡니다. 그것을 뚫고 브라우저 본체까지 간 공격은 쿠키에 닿을 수 있습니다. 샌드박스가 뜨지 않는다고 `privileged`, `cap_add`, `seccomp=unconfined`, root 실행으로 바꾸지 마십시오.

`watch-data`와 `watchq`는 계정 비밀번호처럼 다뤄 주십시오. 백업하거나 다른 사람과 같이 쓰는 저장소에 두지 마십시오. `watchq`에도 쿠키를 넘기는 동안 쿠키 파일이 잠깐 놓입니다. 시청 탭에서 가져온 화면 그림에는 로그인한 계정의 별명이 보일 수 있고, 로그 내려받기 묶음에는 시청한 채널과 통나무 기록이 들어갑니다. 공개된 곳에 올리기 전에 확인해 주십시오.

## 문제 해결

| 증상 | 확인할 것 |
|---|---|
| 확장 목록에 "시청"이 없다 | `compose.watch.yaml`을 함께 적어 띄웠는지, `watchq`의 주인이 UID 10001인지 |
| 작업기 상태가 "소식 없음"이다 | `docker compose -f compose.yaml -f compose.watch.yaml logs ssalmuk-worker`. `watchq`와 `watch-data`의 주인 |
| "작업기 샌드박스가 켜져 있지 않습니다" | 위 4번 점검의 `fail` 항목. 호스트의 `cat /proc/sys/user/max_user_namespaces`가 0이면 샌드박스가 뜨지 않습니다 |
| 망을 만들지 못한다(`gateway_mode`) | Docker 28 이상인지 |
| "치지직 로그인 갱신이 필요합니다" | 쿠키 탭에서 치지직 쿠키를 새로 넣습니다 |

## Podman

rootless Podman에서는 `compose.watch.yaml` 대신 `compose.watch.podman.yaml`을 씁니다. 샌드박스를 켜는 방법과 사용자 매핑이 다릅니다. 두 파일을 함께 적지 마십시오.

```sh
podman build --pull=newer --build-arg REFRESH=$(date +%Y%m%d) -f Dockerfile.ssalmuk -t localhost/vodrecorder-watch:local .
podman build --pull=newer --build-arg REFRESH=$(date +%Y%m%d) -f Dockerfile.ssalmuk-proxy -t localhost/vodrecorder-watch-proxy:local .
mkdir -m 700 watchq watch-data                  # 내 계정 소유로 둡니다. chown하지 않습니다
podman compose -f compose.yaml -f compose.podman.yaml -f compose.watch.podman.yaml up -d
```

- `compose.podman.yaml`이 허브와 플랫폼에 `keep-id`를 줍니다. `vodrecorder`, `recordings` 폴더가 내 계정 소유가 아니면 쓰지 못합니다. SELinux 라벨도 그 파일의 안내대로 맞춥니다.
- `watchq`는 두 컨테이너가 함께 쓰므로 `:z`입니다. `:Z`로 바꾸면 한쪽이 읽지 못합니다.
- 설치 4번 점검은 `podman exec <작업기 컨테이너> python -m ssalmuk_worker.selfcheck`로 합니다. `compose run`으로 새 컨테이너를 띄우면 SELinux 호스트에서 `watch-data`의 라벨이 바뀌어 돌고 있던 작업기가 자료를 읽지 못합니다.
- Podman의 내부 망에는 호스트 쪽 주소가 남습니다. Chrome은 정책으로 프록시만 쓰지만, 작업기 안의 다른 프로세스는 호스트에서 모든 주소로 연 포트에 닿을 수 있습니다. 호스트 방화벽으로 막아 두기를 권합니다.

## 라이선스

작업기가 쓰는 시청 핵심 소스 `vendor/chzzk-log-ssalmuk/`는 [MIT 라이선스](../vendor/chzzk-log-ssalmuk/LICENSE)입니다. `seccomp/chrome-docker.json`은 [Apache License 2.0](../seccomp/LICENSE-Apache-2.0)입니다. 나머지는 저장소와 같은 [Unlicense](../LICENSE)입니다. 빌드한 이미지에는 Google Chrome이 들어 있으며, Chrome에는 Google의 약관이 적용됩니다.
