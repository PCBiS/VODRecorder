# 치지직 채팅 수집 작업기

수집 채널은 녹화기 설정의 채팅 탭에서 관리한다. 작업기는 별도 프로세스로 실행한다.
원본에는 닉네임, 사용자 식별값, 채팅 본문과 후원 관련 정보가 들어갈 수 있다.
공유 폴더는 녹화기와 작업기만 접근할 수 있게 한다.

## Docker Compose

채팅은 선택 기능이다. 저장소 루트에서 치지직 컨테이너와 같은 판의 작업기 이미지를 사용한다.
두 전용 폴더를 새로 만들고 UID 10001만 접근하도록 준비한다. 기존 폴더의 권한은 변경하지 않는다.

```sh
mkdir -m 700 chatq chat && sudo chown 10001:10001 chatq chat
docker compose -f compose.yaml -f compose.chat.yaml up -d
```

이후 설정에서 채팅 확장을 켠다. 처음 추가할 때 치지직 컨테이너가 다시 만들어지므로
녹화가 없는 시간에 적용한다. 이미지가 공개되기 전에는 소스에서 직접 빌드하고 두 서비스의
이미지 이름을 빌드한 태그로 바꾼다. 채팅 원본과 색인의 용량을 함께 모니터링한다.

## Podman

rootless Podman에서는 두 컨테이너에 같은 keep-id 설정을 사용한다. 호스트 실행 사용자가 소유한 전용 폴더를 준비하고 저장소 루트에서 이미지를 만든다. `QUEUE`와 `ARCHIVE`에는 컨테이너 안에서 UID 10001로
쓸 수 있는 서로 다른 전용 폴더의 절대 경로를 지정한다. SELinux를 쓰는 환경에서
아래의 `:z`는 두 컨테이너가 공유하는 전용 폴더에만 적용한다.

```sh
podman build -f Dockerfile.chat -t localhost/chat-worker:dev .
podman run --rm --userns=keep-id:uid=10001,gid=10001 --read-only --cap-drop=all --security-opt=no-new-privileges \
  -v "$QUEUE:/chatq:z" -v "$ARCHIVE:/chat:z" localhost/chat-worker:dev
```

Compose로 띄웠다면 `compose.podman.yaml`을 함께 적고 `compose.chat.yaml`의 `userns_mode` 줄을 켜면 된다.
직접 띄웠다면 치지직 녹화기에도 같은 두 폴더를 같은 위치로 연결하고 환경변수 `CHAT_WORKER_QUEUE=/chatq`,
`CHAT_DATA=/chat`을 지정한다. 확장 목록에서 채팅을 켠다. 자료 폴더에는 작업기 하나만
쓰고 녹화기는 검색 DB와 원본을 읽는다. 녹화기를 잠시 꺼도 작업기는 마지막 설정으로
계속 수집한다. 수집을 멈추려면 채널별로 중지하거나 작업기도 함께 중지한다.

## 채널과 로그인

- 치지직 녹화 채널은 기본으로 따라간다. 개별 채널을 제외하거나 따라가기를 끌 수 있다.
  팔로우만 한 채널은 직접 선택할 때까지 수집하지 않는다. 직접 등록한 채널은 수집 시작을 눌러야 한다.
- 개발용 녹화기에서만 처음 설정을 만들 때 `CHAT_DEV_CHANNEL`에 채널 ID를,
  `CHAT_DEV_NAME`에 표시 이름을 지정하면 그 채널을 켜 둔다. 저장한 설정이 있으면 덮어쓰지 않는다.
- 녹화기에 치지직 로그인 쿠키를 한 번 등록한다. 채팅은 먼저 익명으로 연결하고
  연령 제한 응답(42601)을 받았을 때만 같은 쿠키로 재시도한다. 쿠키는 공유 폴더의
  `cookie.inbox`(0600)로 전달하고 작업기가 읽은 뒤 지운다. 이 폴더는 백업·로그 수집에서 제외한다.
- 수집에는 API 접근 키가 필요 없다. 외부 프로그램에서 저장한 채팅을 조회하려면
  관리자가 기존 키나 새 키에 채팅 읽기를 허용한다. [API 안내](../docs/API.md)를 참고한다.

## 공유 폴더 규약 1

녹화기는 `config.json`에 채널 표, 동시 수집 상한(1~100), 삭제 허용 여부와 로그인 변경 식별값을 쓴다.
작업기는 기존 단일 채널 설정도 읽는다. 설정은 512 KiB 이내로 제한하며 임시 파일을 완성한 뒤 교체한다.
`status.json`은 채널별 상태와 대기 목록을, `events.json`은 최근 상태 변화를 담는다.
표준 출력의 `gap_start`, `gap_end`는 수신 누락 가능 구간을 나타낸다.

## 범위와 제약

- 방송 시작 시각은 한국 시각으로 해석한다. 방송 밖 기록은 직전 방송의 식별값과
  시작 시각을 확인할 수 있을 때 수집하며 파일명에는 방송 밖 수집 시작 시각을 쓴다.
  다시 시작했을 때 다음 방송이 아직 없었으면 마지막 방송 밖 파일에 이어 쓴다.
- 연결마다 최근 50건을 요청한다. 중복 판정은 메모리에 최근 5천 건만 유지한다.
  다시 시작하면 그 채널 폴더에서 수정 시각이 최신인 `.jsonl` 파일 최대 3개의 끝
  8 MiB(`.gz` 제외)를 읽어 판정 목록을 채우므로, 접속 직후 받는 최근 기록이 다른 방송·종류
  파일에 있어도 다시 저장하지 않는다. 방송 전환 감지까지
  약 30초 동안 이전 파일에 기록될 수 있다.
- 인증할 수 없는 연령 제한 방송은 restricted 상태로 표시한다. 채팅을 보내는 기능은 없다.
  요청 제한 시 조회를 늦춘다. 디스크 여유가 10 GiB 미만이면 쓰기를 멈추고 12 GiB 이상에서
  재개한다. 긴급 압축은 아직 지원하지 않는다.
- 시험은 전용 Python 환경에서 chat_worker/requirements.lock의 순수 Python 휠을
  설치한 뒤 tests/chzzk/test_chat_worker.py를 실행한다. 웹소켓 의존성이 없으면
  모의 서버 시험은 건너뛴다.

## 검색과 보관

작업기가 켜져 있으면 채널 수집을 끈 동안에도 전용 자료 폴더의 보관 작업을 계속한다.
방송별 JSONL과 gzip 원본을 기준으로 약 3초 간격으로 바뀐 파일을 확인한다.
검색 DB는 `.chat-index/search.sqlite3`이다. DB가 없으면 원본에서 만들며,
마지막 줄은 줄바꿈까지 기록된 뒤 색인한다. 열린 원본은 끝에만 추가하는 것을 전제로 한다.
`chat_worker.catalog.search`는 DB를 읽기 전용으로 열어 본문, 닉네임, 사용자 식별값
중 한 필드에서 부분 문자열을 찾는다. 녹화기 채팅 탭은 같은 색인을 읽어 조회한다. 삭제는 관리자가 설정에서 허용한 경우에만 압축이 끝난 파일에 요청할 수 있다.

같은 채널에서 더 늦게 시작한 별도 방송의 실시간 기록이 있어야 이전 방송을 압축한다.
마지막 기록과 파일 수정 시각이 모두 7일 이상 지난 완전한 파일만 대상으로 한다.
gzip 9로 압축하고 해제한 내용과 원본을 다시 읽어 SHA-256과 길이를 확인한다.
검증이 끝난 압축본을 게시하고 디렉터리를 동기화한 뒤에만 원본을 지운다.
압축본과 원본이 함께 있으면 자동 정리를 보류한다.

이모티콘은 두 허용 호스트의 HTTPS 이미지만 별도로 받아 `.chzzk-emoji/files`에 저장한다.
리다이렉트를 따르지 않으며 최대 2 MiB까지 PNG, GIF, JPEG, WebP 헤더를 확인한다.
실패하면 한 시간 뒤부터 다시 시도한다. 새 색인을 만들면 보관된 이미지 사본을 우선 사용한다.

닉네임 앞뒤에 보이는 배지는 원본 기록의 `badges`에 이미지 주소와 이름만 남긴다. 일반 수집 채널의 배지 이미지는 이모티콘과 같은 허용 호스트·형식·크기 검사를 거쳐 `.chzzk-emoji/files`에 저장한다. 채널 업적 배지는 미해결 항목이 있을 때만 한 시간에 최대 한 번 공개 배지 목록 API로 주소를 찾아 같은 방식으로 받는다.

공유 폴더의 `storage.json`에서 색인 오류 파일 수, 압축본 수, 이미지 대기·실패 건수와
디스크 여유를 확인할 수 있다. `degraded`는 일부 파일 처리 보류, `error`는 보관 작업 오류,
`low_space`는 디스크 여유 부족이다. 상태 파일에는 채팅 본문과 식별값을 넣지 않는다.

## 이중 수신

채널마다 채팅 접속(링크)을 둘 연다. 접속 하나는 서버 전달에서 0.1~0.8%를 놓치므로 두 접속이 받은 기록을 합친다.
환경변수 `CHAT_LINKS`가 1이면 접속 하나만 연다(기존 동작). 그 밖의 값이나 없음은 2다.

- 방송 조회·방 전환·디스크 확인은 채널당 하나의 반복에서 하고, 접속 둘이 같은 방에 붙어 같은 저장 함수로 쓴다.
  같은 기록은 기존 중복 판정으로 한 번만 저장된다.
- 두 접속은 각자 접근 토큰을 받는다. 접속 시도는 서로 20초 이상 떼어 같은 시점에 붙지 않게 한다.
  (동시에 붙은 두 접속은 같은 기록을 함께 놓치는 일이 잦았다.) 두 번째 접속은 첫 접속보다 20초 늦게 시작한다.
- 한 접속이 끊겨도 다른 접속은 계속 받고, 끊긴 쪽만 2초부터 120초까지 두 배씩 늘리며 다시 붙는다.
- 연령 제한·요청 제한(`restricted`·`throttled`)은 접속 하나에서 나와도 두 접속을 모두 닫고 채널 전체에 적용한다.
  디스크 부족과 저장 실패도 세션 전체를 끝낸다.
- 여러 채널: 세션 중 방송 재확인이 실패해도 접속은 유지하고 표준 출력에 `lookup_failed`(`channel`, `error`, `seconds`=실패가 이어진 초)를 남긴다. 10분 이어지면 세션을 다시 시작한다.
  창구 줄은 첫 확인·복구·힌트 변동을 정기 재확인보다 먼저 처리한다. 토큰 요청은 작업기 전체에서 1초 간격이고 창구가 요청 제한으로 멈춘 동안 새 접속을 열지 않는다.
  녹화기 채널이 아닌 채널은 방송 중일 때만 접속하고(꺼지면 10분 뒤 놓음) 그동안은 확인만 한다(`status.json`의 `idle`).
  재접속 대기는 0.5~1.5배로 흩는다. 예외로 끝난 채널 작업은 30초부터 최대 10분 간격으로 다시 만들고 `channel_crash`(`channel`, `error`, `retry`)를 남긴다.
- 상태: 접속이 하나라도 연결되면 `connected`다. 마지막으로 연결돼 있던 접속이 끊길 때만 끊김 구간(`gap_start`)이 시작되고
  다시 하나가 연결되면 끝난다(`gap_end`). 상태·`status.json` 형식은 접속별로 바뀌지 않는다. 로그인(`authenticated`)은 한 접속이라도 로그인이면 참이다.

## 수신 진단과 대조

기준 수집기와 기록을 한 건씩 대조할 때만 환경변수 `CHAT_DIAG=1`로 진단을 켠다. 기본은 꺼져 있고,
꺼져 있으면 파일을 만들지 않으며 수집 동작도 같다. 켜면 작업기가 시작할 때 채널별로
`$CHAT_DATA/.chat-diag/<채널 ID>/`(폴더 0700, 파일 0600)를 만든다.

- `key`는 무작위 32바이트이며 폴더에 없을 때 한 번 만들고 재시작해도 그대로 쓴다.
- `events-YYYYMMDD.jsonl`(UTC 날짜별)에는 연결 수명(`connect`, `connected`, `disconnect`, `error`의 예외 클래스 이름,
  상태 전환), 최근 50건 묶음의 크기, 항목마다 수신 줄(`recv`)과 저장 결과 줄(`save`)이 들어간다.
  수명·`recv`·`reject`·`batch`·`save` 줄에는 접속 번호 `link`(0·1)가 붙는다(이중 수신, 접속이 하나여도 0).
  저장할 수 없는 항목은 수신 줄 대신 거부 사유(`reject`)가 남는다. 접속 응답 전에 온 항목(`before_connected`)은
  기준 수집기가 저장하는 경우라 필드를 읽을 수 있으면 거부 줄에도 지문을 남긴다. 사유는 `frame_not_object`,
  `before_connected`, `payload_not_list`, `not_dict`, `unknown_code`, `bad_type`, `bad_time`이다.
  저장 결과는 `saved`, `duplicate`, `encode_error`, `sealed`, `append_error`, `low_space`다.
- 항목 지문 `fp`는 `[messageAt, 사용자 ID 또는 닉네임, 저장되는 본문, 이벤트]`를 키로 HMAC-SHA256한 앞 16바이트다.
  JSONL 기록에서 같은 값을 다시 계산할 수 있다.
- `counters.json`에 사유별 누적 횟수를 둔다. 처리하지 않는 프레임 cmd는 `frame_other_cmd`와 함께 번호별 `frame_cmd_<번호>`로도 센다
  (0~999999만, 서로 다른 번호는 32개까지, 그 밖은 `frame_cmd_invalid`·`frame_cmd_overflow`, 개별 줄은 남기지 않는다). 기록이 있을 때 5초 이상 지나거나 연결 상태가 바뀔 때 갱신한다.
- 본문, 닉네임, 사용자 식별값, 쿠키, 토큰은 쓰지 않는다. 지문과 코드, 건수, 시각, 방·방송 식별값만 남는다.
  진단 파일이 쓰기에 실패해도 수집은 계속하며 `counters.json`의 `diag_error`로 센다.
- 시작할 때 7일이 지난 `events-*.jsonl`을 지운다. `key`는 지우지 않는다. 진단을 끈 뒤에는 폴더를 직접 지운다.

대조는 `python -m chat_worker.compare`로 한다. 전체 파일(실시간·방송 밖 모두)을 messageAt 구간
`[--from, --to)`로 합쳐 `(messageAt, 사용자 ID 또는 닉네임, 본문, 이벤트)` 다중집합으로 비교한다.
`recent` 여부와 무관하게 포함하고 쪽별 개수만 따로 센다. 새 작업기에만 있는 기록(`only_new`)은 기준 수집기가
놓친 것인지 사람이 확인할 대상이라 `only_new_review`에 건수를 두고, 양쪽 모두 없으면 `exact_match`가 true다.

판정은 도구가 낸다. 방송(`broadcasts[]`)마다 기준 쪽 건수 `ref`를 분모로 `only_ref`가 0.2% 이하(`only_ref * 500 <= ref`, 정수 비교)면
`verdict`가 `pass`, 넘으면 `fail`, `ref`가 0이면 `hold`이고 `only_ref_pct`를 함께 낸다. `--diag`를 주면 비교 구간 안의 거부 줄(`t`가 정수면 `t`, 아니면 `ts`로 구간을 본다)을
`diag.rejects`에 분류한다. `supported`는 저장하는 종류 코드(1·10·11·30)의 거부(접속 응답 전 항목이 다른 링크나 최근 기록으로 저장된 경우는 제외),
`unclassified`는 코드가 없고 프레임 사유·`before_connected`도 아닌 거부(예: `not_dict`), `unsupported`는 그 밖의 코드다. 둘 다 건수만 보고하며 사유별 건수는 `by_reason`에 남긴다.
`diag_error`는 진단 폴더의 `counters.json`에서 읽는다(파일이 없으면 `null`).

- 전체 `verdict`는 어느 방송이든 `fail`이거나 `supported`가 0보다 크면 `fail`이다.
- `fail`이 아니면서 방송이 없거나, 어느 방송이든 `hold`이거나, `--diag` 없이 실행했거나, `diag_error`가 0이 아니거나 `null`이면 `hold`다. 나머지는 `pass`다. 이유는 `verdict_reasons`에 남는다.
- `relative`는 참고용이다. 두 수집기의 합집합 기준으로 `new_missing`(`only_ref` 건수), `ref_missing`(`only_new` 건수), `new_not_worse`를 낸다.
- 종료 코드는 `pass` 0, `fail` 1, `hold` 3이다. 같은 키는 같은 방송끼리 먼저 짝지어 방송별 건수를 센다.
- 한쪽에 같은 키가 더 많이 있고 다른 쪽에도 그 키가 한 번 이상 있으면(예: 수집기를 다시 시작하며 최근 기록을 한 번 더 저장) 놓친 것이 아니므로 `only_ref`·`only_new`에 넣지 않고 `ref_copies`·`new_copies`(방송별 건수 포함)로 따로 낸다. 판정에는 넣지 않고 `exact_match`에만 반영한다.

```sh
python -m chat_worker.compare --new /chat/채널폴더 --ref /ref/data/채널폴더 \
  --channel "$CHANNEL_ID" --from 2026-12-15T00:00:00Z --to 2026-12-15T06:00:00Z \
  --diag /chat/.chat-diag/"$CHANNEL_ID" --out /tmp/compare.json
```

- `--new`, `--ref`는 파일이나 폴더를 여럿 받으며 `*.jsonl`, `*.jsonl.gz`를 하위까지 읽는다. 깨진 줄은 세고 건너뛴다.
- 결과에는 쪽별 합계·이벤트별 건수·내부 중복, 공통 건수, `only_new`·`only_ref`(시각, 이벤트, recent, 방송 식별값과 종류),
  기준 쪽 방송 식별값별 건수가 들어간다. 본문과 닉네임은 `--show`를 줄 때만 넣는다.
- `--diag`를 주면 `only_ref` 항목마다 지문을 계산해 `received_and_saved`(이상: 저장됐는데 입력에 없음),
  `received_then_dropped`(수신했으나 저장 결과가 `saved`가 아님), `received_no_save_result`(저장 줄 없음, 예: 같은 묶음 중 공간 부족),
  `received_then_rejected`(지문이 남은 거부 줄과 일치, 지금은 `before_connected`만 지문을 남긴다),
  `rejected_candidate`(지문 없는 거부 줄 중 `t`가 같은 것, 후보일 뿐),
  `rejected_candidate_untimed`(`t`가 없는 거부 줄, 예: `bad_time`이 기록 시각 앞뒤 5초 안에 있음, 후보일 뿐), `not_received_while_connected`,
  `not_received_while_disconnected`로 나눈다. 연결 구간은 `connected`부터 다음 `disconnect`까지다. 작업기가 강제로 끝나 `disconnect`가 없으면
다음 `connect`나 실행 식별값(`run`)이 바뀐 줄에서 구간을 닫는다. 구간은 (실행, 접속 번호)마다 따로 만들어 합집합으로 합친다.
`not_received_while_connected`는 접속이 하나라도 연결돼 있었다는 뜻이다. `link`가 없는 옛 로그의 줄은 접속 0으로 본다. 서버 시각과 작업기 시계 차이는 보정하지 않는다.

### 다자 수신 손실 지도

여러 수집기의 원본을 지우기 전에 한 번 돌려 누락 구조를 숫자로 남긴다. 출력에는 본문 없이 건수·시각·지문만 있다. 종료 코드는 0이고 입력 오류만 2다.

```sh
python -m chat_worker.lossmap --side ref=/ref/채널폴더 --side single=/s/채널폴더 --side dual=/d/채널폴더 \
  --channel "$CHANNEL_ID" --from 2026-12-15T00:00:00Z --to 2026-12-15T06:00:00Z \
  --diag dual=/d/.chat-diag/"$CHANNEL_ID" --recv ref=/ref/recv.jsonl:/ref/recv.key --out /tmp/lossmap.json
```

- `--side NAME=DIR[,DIR...]`: 수집기마다 JSONL 폴더. 읽는 방식은 대조 도구와 같고 같은 키 두 건은 두 건이다. 합집합 `union`은 키마다 수집기별 개수의 최댓값만큼 원소를 둔다.
- `sides`(건수·받은 비율 %), `missed_by`(놓친 수집기 조합별 건수, 아무도 안 놓치면 `none`), `pairs`(쌍별 각자 놓친 수, 함께 놓친 수 `both_missed`,
  독립 기대값, 10초 구간 보정 기대값, 관측/기대 비율), `events`(놓친 조합별 messageAt을 100 ms·1 s·10 s 이하 간격으로 묶은 사건 수와 `largest_10s`), `timeline`(조합별 1분 구간 건수).
- `--diag NAME=DIAGDIR`: 원소마다 지문을 계산해 링크별 수신을 `receipts.<이름>.per_link`(`link0_only`·`link1_only`·`both`·`neither`)로, 다른 링크가 실시간으로 받지 못한 최근 기록 보충을 `recent_fill`로 낸다.
  진단 상태 `diag_error`, 거부 사유별 건수 `rejects`, `frame_cmd_*` 칸도 함께 낸다.
- `--recv NAME=RECV_JSONL:KEYFILE`: 기준 수집기 시험 컨테이너의 수신 기록(`ts`, `cmd`, `code`, `t`, `fp`)을 같은 지문 방식(키 32바이트)으로 대조한다. `cmd`가 15101이면 최근 기록으로 본다.
- `arrival_ms`: 수신 시각을 가진 수집기 쌍마다, 둘 다 실시간으로 받은 원소의 `ts_a - ts_b`(각자 최초 수신)의 중앙값·p1·p99·최솟값·최댓값(`diff`)과,
  한쪽만 놓친 원소의 messageAt ±2초 안 공통 원소들의 중앙값 분포(`around_missing`). 같은 키가 둘 이상인 원소는 이 진단 계산에서 제외한다.

## 응답 없음 판정 근거

작업기는 표준 출력에 JSON 한 줄을 남긴다. `slow_cycle`은 설정 반영과 1초 대기를 합친 한 바퀴가 10초 이상 걸렸을 때(`seconds`, `reconcile`), `loop_stall`은 감시 작업의 1초 대기가 예정보다 5초 이상 늦었을 때(`seconds`는 초과분)다. 진단 설정과 무관하게 항상 나온다.
녹화기 로그에는 채팅 작업기 응답 없음을 판정한 순간 `chat_worker_offline`(경고. `status_age`, `status_problem`, `worker_state`, `notify_result`)과 풀린 순간 `chat_worker_online`(정보. `offline_seconds`, `status_age`)이 한 줄씩 남는다.
`status_problem`(화면 API의 `problem`과 같은 값)은 `missing`, `os:<예외 이름>`, `invalid`, `schema`(상태 파일 읽기 실패), `no_at`, `stale`, `future`(읽었으나 시각이 어긋남) 중 하나다. 이 로그와 출력으로 이벤트 루프 정지와 상태 파일 읽기 실패를 가른다.

## 사건 기록

작업기는 문제를 좇을 때 쓸 사건을 채팅 자료 폴더의 `.chat-log/worker-YYYYMMDD.jsonl`에 남긴다. 7일 두고, 하루 2 MiB를 넘으면 그날은 더 쓰지 않는다. 채팅 본문·닉네임·제목·토큰·주소·예외 문장은 쓰지 않는다. 폴더에 쓰지 못하면 줄만 버리고 수신은 계속하며, 버린 수는 `status.json`의 `log`(`dropped`, `failed`)에 싣는다. 녹화기의 "로그 내려받기"가 최근 줄을 함께 묶는다. 사건 이름과 필드는 [LOG-EXPORT.md](../docs/LOG-EXPORT.md)에 있다.

## 이전 시험

Chat Archive 0.7.4가 정상 종료한 뒤 만든 일관된 사본만 사용한다. 사본의 상위 폴더에
`config/streamers.json`과 `data`가 있어야 한다. 기존 검색 DB는 파일별 건수 대조에만,
압축 상태 DB는 원문 길이와 SHA-256 대조에만 쓴다. 계정, 키, 쿠키는 읽지 않는다.
별도 시험 컨테이너에서 사본을 읽기 전용으로 연결하고 결과용 빈 폴더를 따로 연결한다.

```sh
python -m chat_worker.migrate /snapshot --dry-run
python -m chat_worker.migrate /snapshot --stage /result/trial --recording "$CHANNEL_ID"
```

녹화 채널마다 `--recording`을 반복한다. 해당 채널은 녹화 목록에서 따라오며 이전에 수집을
끄던 채널은 제외 목록에 넣는다. 나머지는 직접 등록으로 보존한다. 첫 명령은 파일 수, 크기,
상대 경로와 파일별 해시를 합친 SHA-256, 기존 행 수를 보여 준다. 둘째 명령은 새로 색인한 뒤
대조가 끝나야 `trial/chat`, `trial/channels.json`, `trial/report.json`을 공개한다.
두 보고서의 해시와 건수를 비교한다. 실행 중인 작업기의 폴더에는 자동으로 적용하지 않는다.
