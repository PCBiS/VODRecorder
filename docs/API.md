# VOD Recorder API 안내

화면에서 하는 일 가운데 상태 보기와 녹화·다운로드 운영을 프로그램(스크립트, AI 도구 등)이 API로 할 수 있습니다. 이 글은 서버의 `GET /api/guide`에서도 같은 내용으로 받을 수 있습니다. 기계가 읽는 문서(OpenAPI)는 `GET /api/openapi.json`에 있습니다.

## 인증

1. 화면의 설정 > 계정·보안 > "접근 키"에서 키를 발급합니다. 이름, 권한(보기·운영), 만료(없음·30일·90일·1년)를 정합니다.
2. 키 값(`vr_`로 시작)은 발급한 그때 한 번만 보입니다. 서버는 값을 저장하지 않고 해시만 두므로 다시 볼 수 없습니다. 잃어버리면 폐기하고 새로 발급하십시오.
3. 요청마다 머리글 `Authorization: Bearer <키>`를 붙입니다. 이 머리글이 있으면 로그인 세션과 CSRF 토큰을 보지 않고, 응답에 쿠키를 심지 않습니다.
4. 키가 없거나 틀리거나 만료·폐기됐으면 401입니다(까닭은 구분해 알리지 않습니다). 틀린 키를 여러 번 보내면 그 주소에서 오는 시도를 잠시 막습니다(로그인 실패 제한과 같은 규칙, 10분에 5번, IPv6는 /64 묶음 단위). 맞는 키는 세지 않으므로 같은 키로 동시에 여러 요청을 보내도 됩니다(요청 수 제한은 아래 표를 따릅니다).
5. 키는 최대 10개까지 만들 수 있고, 화면에서 바로 폐기할 수 있습니다(폐기는 곧바로 먹습니다).
   비밀번호를 바꿀 때 "접근 키도 모두 폐기"를 고르면 모든 키가 함께 폐기됩니다(비밀번호 변경 화면에서는 기본으로 켜져 있습니다). 명령줄로 관리자 계정을 지우면 모든 키를 폐기합니다. 관리자 계정이 없는 동안에는 남아 있는 키도 받지 않습니다(401).
   `Authorization` 머리글이 `Bearer`가 아니면(예: `Basic`) 키 요청으로 보지 않습니다.

키를 가진 프로그램은 화면 없이 녹화를 시작·중지하고 채널을 지울 수 있습니다(운영 권한). 키 값은 비밀번호처럼 다루십시오.

## 주소

플랫폼의 경로는 그 플랫폼의 접두 뒤에 붙입니다. 치지직 채널 목록은 `/p/chzzk/api/channels`입니다. 접두 없이 뿌리에서 부르는 것은 이 안내와 기계용 문서(`/api/guide`, `/api/openapi.json`), 아래 "허브 전용 아카이브"뿐입니다. 플랫폼의 기계용 문서는 `/p/chzzk/api/openapi.json`에 있습니다. 서버를 한 프로세스로 띄웠다면(`--role all`) 접두 없이 뿌리에서 부릅니다.

## 권한

보기·운영 키에는 확장이 선언한 권한을 더할 수 있습니다. 관리자가 로그인한 상태에서 `GET /api/keys`의 `extras`로 선택 가능한 이름을 확인하십시오. 발급할 때는 `extras`에 이름 목록을 넣고, 수정할 때는 `PUT /api/keys/{key_id}`에 새 목록을 보냅니다. 목록에서 뺀 권한은 회수됩니다. 기존 `chat_read` 참·거짓으로 채팅 읽기만 바꿀 수도 있습니다.

채팅 확장을 켠 경우에만 발급 화면에 **채팅 읽기**(`chat_read`)와 **채팅 원본 내보내기**(`chat_export`)가 표시됩니다. 두 권한은 서로를 포함하지 않으며 기존 키와 새 키 모두 기본값은 꺼짐입니다. 관리자는 설정의 계정·보안 → 접근 키 목록에서 기존 키를 재발급하지 않고 각각 허용하거나 회수할 수 있습니다. 채팅 읽기를 허용하면 보기·운영 키로 방송 목록, 채팅 검색, 참여자 집계와 이모티콘을 조회할 수 있습니다. 사용자 식별값으로 찾는 검색(`field=uid`), 설정 변경, 개별 원본 다운로드, 삭제는 로그인한 관리자 화면에서만 가능합니다.

보관용 사본을 받으려면 **채팅 원본 내보내기** 권한이 필요합니다. 채팅 읽기만 허용한 키는 403을 받습니다. `GET /api/chat/exports`는 최근 60일 녹화에 연결된 종료 방송의 사본 목록(`files`)과 보류 건수(`pending`)를 돌려줍니다. 각 항목에는 영상 상대 경로(`video`), 제안 파일명과 폴더(`path`), 크기(`bytes`), SHA-256(`sha256`), 내려받기 식별자(`id`)가 있습니다. `GET /api/chat/exports/{ident}`에 해당 식별자를 넣어 gzip 사본을 받습니다. 식별자는 새 목록에서 빠진 뒤에도 최대 15분 동안 쓸 수 있습니다. 404를 받거나 서버가 재시작하면 목록을 다시 조회하세요. 목록은 한 번 만들면 최대 60초 동안 같은 결과를 돌려주므로 방금 끝난 방송은 잠시 뒤에 나타날 수 있습니다. 방종 후 기록은 수신 시각 기준 한국 날짜로 나누며 오늘 것은 제외합니다. 사본에는 원본의 사용자 식별값 원문과 후원 정보가 포함될 수 있습니다. 저장 전 길이와 해시를 확인하세요.

MCP 주소는 `/api/chat/mcp`입니다. Bearer 키를 사용하며 POST 요청은 읽기 제한을 적용합니다. `list_broadcasts`, `chat_activity`, `get_chat`, `search_chat`, `top_chatters`를 지원합니다. 연결한 AI 서비스에 채팅 본문과 닉네임이 전달될 수 있습니다. 네이버 로그인 쿠키는 이 키와 별도로 녹화기가 관리합니다.

- **보기**: 상태, 채널, 세션 기록(`file_exists` 파일 존재 여부 포함)·지울 수 있는 파일 없는 기록 수, 다운로드 작업, 수집 목록, 파일 목록과 파일 내려받기, 플랫폼(지금 끌 수 없는 까닭 `disable_blocked` 포함)과 확장의 상태, API 문서를 읽습니다.
- **운영**: 보기에 더해 채널 추가·수정·삭제, 녹화 시작·중지와 지금 확인, 파일 없는 기록 정리, 다운로드의 분석·작업 추가·일시정지·재개·취소·재시도, 다시보기 목록 수집을 합니다.

경로마다 키로 열 수 있는지와 필요한 권한이 정해져 있습니다. 아래 표에 없는 경로는 키로 부르면 403입니다. 다운로드(`/api/replay/…`) 경로는 그 기능의 확장이 켜져 있을 때만 있습니다(꺼져 있으면 404).

| 방법 | 경로 | 권한 |
|---|---|---|
| GET | /status | 보기 |
| GET | /api/mode | 보기 |
| GET | /api/display | 보기 |
| GET | /api/channels | 보기 |
| GET | /api/view/channels | 보기 |
| GET | /api/sessions | 보기 |
| GET | /api/sessions/missing | 보기 |
| GET | /api/view/sessions | 보기 |
| GET | /api/platforms | 보기 |
| GET | /api/extensions | 보기 |
| GET | /api/files/roots | 보기 |
| GET | /api/files/list | 보기 |
| GET | /api/files/download | 보기 |
| POST | /api/files/download-zip | 보기 |
| GET | /api/merges | 보기 |
| GET | /api/merges/fragments | 보기 |
| GET | /api/merges/{merge_id} | 보기 |
| POST | /api/merges/check | 보기 |
| GET | /api/openapi.json | 보기 |
| GET | /api/guide | 보기 |
| POST | /api/channels/resolve | 운영 |
| POST | /api/channels | 운영 |
| PATCH | /api/channels/{channel_id} | 운영 |
| DELETE | /api/channels/{channel_id} | 운영 |
| POST | /api/channels/{channel_id}/start | 운영 |
| POST | /api/channels/{channel_id}/stop | 운영 |
| POST | /api/channels/{channel_id}/past/stop | 운영 |
| POST | /api/merges | 운영 |
| POST | /api/merges/fragments/delete | 운영 |
| POST | /api/sessions/clean-missing | 운영 |
| GET | /api/replay/kinds | 보기 |
| GET | /api/replay/status | 보기 |
| GET | /api/replay/analyses/{ident} | 보기 |
| GET | /api/replay/jobs | 보기 |
| GET | /api/replay/jobs/{ident} | 보기 |
| GET | /api/replay/jobs/{ident}/logs | 보기 |
| GET | /api/replay/jobs/{ident}/file | 보기 |
| PUT | /api/replay/control | 운영 |
| POST | /api/replay/cancel-active | 운영 |
| POST | /api/replay/analyze | 운영 |
| POST | /api/replay/jobs | 운영 |
| POST | /api/replay/jobs/{ident}/cancel | 운영 |
| POST | /api/replay/jobs/{ident}/retry | 운영 |
| POST | /api/replay/jobs/{ident}/pause | 운영 |
| POST | /api/replay/jobs/{ident}/resume | 운영 |
| POST | /api/replay/jobs/remove-unfinished | 운영 |
| DELETE | /api/replay/jobs/{ident} | 운영 |
| GET | /api/replay/channels | 보기 |
| GET | /api/replay/channels/{channel_id}/months | 보기 |
| GET | /api/replay/channels/{channel_id}/videos | 보기 |
| POST | /api/replay/channels | 운영 |
| POST | /api/replay/channels/{channel_id}/collect | 운영 |
| POST | /api/replay/channels/{channel_id}/collect/cancel | 운영 |
| DELETE | /api/replay/channels/{channel_id} | 운영 |
| POST | /api/replay/select | 운영 |

채널은 채널 ID로 가리킵니다. 한 프로세스로 띄운 서버에서는 치지직이 아닌 채널의 주소 끝에 `?platform=youtube`처럼 플랫폼을 붙입니다.

## 키로 할 수 없는 일

사람이 화면에서만 합니다: 설정 변경과 설정 읽기, 쿠키 입력·삭제·파일 올리기, 플랫폼과 확장 켜고 끄기, 플랫폼별 확인 간격, 파일 관리자에서 이름 변경·이동·삭제·폴더 만들기, 계정과 비밀번호, 접근 키 관리, 로그 보기와 내려받기, 외부 도구(yt-dlp) 갱신·되돌리기와 도구 상태, 텔레그램 설정과 테스트 전송.

키로 받는 응답에는 쿠키, 텔레그램 토큰, 접근 키, 설정 코드 같은 비밀값이 들어 있지 않습니다.

## 자주 하는 일

### 채널 추가 → 상태 보기 → 녹화 중지

```sh
KEY=vr_…   # 발급한 운영 키
BASE=http://127.0.0.1:8080/p/chzzk   # 플랫폼마다 /p/<이름>입니다(chzzk, youtube, cime)

# 채널 칸의 글(주소나 @핸들)을 채널 ID로 바꿉니다(플랫폼에 한 번 묻습니다)
curl -s -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  -d '{"text": "https://chzzk.naver.com/live/<채널ID>"}' $BASE/api/channels/resolve

# 채널을 더합니다. output_dir(녹화 폴더 아래의 저장 폴더)은 생략할 수 있습니다.
# 생략하거나 비우면 <플랫폼 식별자>/<채널 이름>(예: chzzk/채널 이름)에 저장합니다. 이름의 파일 이름에 못 쓰는 글자는 _로 바뀌고,
# 같은 폴더를 다른 채널이 쓰고 있으면 끝에 _<채널 ID 앞 8자>가 붙습니다. 폴더는 더할 때 한 번 정해지고 이름을 바꿔도 그대로입니다
curl -s -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  -d '{"channel_id": "<채널ID>", "name": "채널 이름"}' $BASE/api/channels

# 상태를 봅니다(state: watching·recording·backoff·stopped 등, error: 지금 남아 있는 문제)
curl -s -H "Authorization: Bearer $KEY" $BASE/api/channels

# 지금 확인(방송 중이면 녹화를 시작합니다)과 녹화 중지
curl -s -X POST -H "Authorization: Bearer $KEY" $BASE/api/channels/<채널ID>/start
curl -s -X POST -H "Authorization: Bearer $KEY" $BASE/api/channels/<채널ID>/stop
```

### 주소로 받기 → 진행 보기

```sh
# 주소를 분석합니다(한 번에 10개까지). 분석은 기다려야 끝납니다
curl -s -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  -d '{"urls": ["https://chzzk.naver.com/video/<번호>"]}' $BASE/api/replay/analyze
# → {"id": "<분석 ID>", ...}
curl -s -H "Authorization: Bearer $KEY" $BASE/api/replay/analyses/<분석 ID>
# status가 completed가 되면 items[].qualities[].id 가운데 하나를 골라 작업을 더합니다.
# key는 같은 요청을 두 번 보내도 한 번만 더하게 하는 임의의 글입니다
curl -s -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  -d '{"analysis_id": "<분석 ID>", "items": [{"url": "<items[].url>", "quality": "<화질 ID>"}], "key": "my-request-0001"}' \
  $BASE/api/replay/jobs
# 진행: status(queued·running·paused·completed·failed), progress(백분율)
curl -s -H "Authorization: Bearer $KEY" $BASE/api/replay/jobs/<작업 ID>
```

## 오류와 요청 제한

키로 부른 요청의 오류는 모두 같은 꼴의 JSON입니다.

```json
{"detail": "사람이 읽는 문장", "code": "짧은 이름"}
```

| 상태 | code | 뜻 |
|---|---|---|
| 401 | unauthorized | 키가 없거나 틀리거나 만료·폐기됨 |
| 403 | forbidden | 키의 권한이 모자라거나 키로 열 수 없는 경로 |
| 404 | not_found | 없는 채널·작업·경로, 꺼진 확장의 경로 |
| 409 | conflict | 지금은 할 수 없음(녹화 중, 꺼진 플랫폼 등) |
| 422 | invalid_input | 입력이 맞지 않음(`errors`에 칸별 까닭이 붙을 수 있습니다) |
| 413 | too_large | 요청 본문이 너무 큼(기본 1 MiB) |
| 429 | rate_limited | 요청 제한을 넘음. `Retry-After` 머리글의 초만큼 기다린 뒤 다시 보내십시오 |

허브를 거치는 주소(`/p/<플랫폼>/…`)에서는 허브가 같은 꼴로 내는 코드가 더 있습니다: 400 `duplicate_header`·`disconnected`, 404 `not_found`, 405 `method_not_allowed`, 408 `body_timeout`(본문을 30초 안에 다 보내지 못함), 413 `too_large`(이 주소의 상한은 2 MiB), 502 `platform_unreachable`·`link_version`·`link_refused`·`link_error`·`bad_target`·`bad_status`·`redirect_blocked`·`platform_unauthorized`·`cookie_blocked`·`disconnected`, 503 `platform_waiting`·`platform_busy`·`shutting_down`·`not_ready`. 응답을 받기 전에 연결을 끊은 요청도 실행된 것으로 보고 요청 한도에서 한 번 차감합니다.

요청 제한은 키마다 1분에 읽기 60번, 바꾸는 요청 20번입니다. 플랫폼으로 요청이 나가는 동작(지금 확인, 분석, 채널 조회)은 서버의 플랫폼 요청 간격을 그대로 따릅니다. 키로 불러도 그 간격보다 빨리 나가지 않으므로 응답이 늦어질 수 있습니다.

## 기록

키로 한 바꾸는 요청은 서버 로그에 키 이름과 값의 앞 8자, 방법, 경로의 꼴, 결과 코드가 남습니다(본문과 키 값은 남기지 않습니다). 읽기 요청은 키의 마지막 사용 시각과 횟수만 바뀝니다. 화면의 접근 키 목록에서 볼 수 있습니다.

## 허브 전용 아카이브

전역설정에서 계정·보안 → 접근 키를 열고 **아카이브**(`archive`)를 고르십시오. 이 키는 아래 네 주소에서만 쓰며 덧붙은 권한을 줄 수 없습니다. 모든 주소는 허브의 뿌리에서 시작합니다. 플랫폼 접두를 붙이지 마십시오. 로그인 세션과 보기·운영 키는 이 주소들을 열 수 없습니다. 채팅 보관용 사본에는 채팅 원본 내보내기를 허용한 보기 키를 따로 쓰십시오.

| 방법 | 경로 | 권한 |
|---|---|---|
| GET | /api/archive/candidates | 아카이브 |
| GET | /api/archive/recording | 아카이브 |
| POST | /api/archive/delete | 아카이브 |
| POST | /api/archive/notify | 아카이브 |

### 후보 조회

`platforms`는 플랫폼별 녹화·마무리 상태이고 `recording`은 전체 상태입니다. 하나라도 진행 중이면 `yes`, 진행 중인 곳은 없지만 모르는 곳이 있으면 `unknown`, 모두 쉬고 있으면 `no`입니다. 조회가 끊긴 플랫폼은 `errors`에 사유를 표시하고 그 플랫폼의 후보를 전부 뺍니다. 허브 폴더를 읽을 수 없으면 503입니다.

`items`의 각 항목에는 `platform`, `path`, 채널 이름 `channel`, 채널 저장 폴더 `folder`, 종류 `kind`, 방송 날짜 `date`, 잠금 `locked`, 파일 식별값 `stamp`가 있습니다. 플랫폼 파일 경로는 녹화 루트 기준이며 허브 폴더는 `platform`이 `hub`이고 경로는 절대 경로입니다. `folder`는 `플랫폼/폴더` 꼴이며, 채널의 저장 폴더에 있는 파일, 녹화·합친 파일, 등록된 채널에서 받은 파일에만 있습니다. 정할 수 없으면 빈 글자입니다. 채널이나 종류를 확인하지 못하면 `unknown`입니다. 파일 이름에서 날짜를 읽을 수 없으면 수정일을 씁니다. 최근 30분 동안 바뀐 파일과 임시 파일은 제외합니다.

### 녹화 상태

`GET /api/archive/recording`은 `recording`과 `platforms`만 답합니다. 값의 뜻은 후보 조회와 같습니다. 파일을 훑지 않으므로 복사하는 동안 되풀이해 묻는 데 쓰십시오.

### 복사 후 원본 삭제

잠겼거나 `folder`가 비어 있는 파일은 건너뛰십시오. 사본을 검증한 뒤에만 `{"ids":["후보번호"]}` 형식으로 후보의 `id`를 한 번에 1~100개 보내십시오. 경로는 받지 않습니다. 이 요청은 휴지통 설정과 관계없이 원본을 완전히 지웁니다. 번호는 발급 후 24시간 동안 유효하며 `expires_at`은 유닉스 시각(초)입니다. 허브 전체에서 지난 한 시간 동안 새로 요청한 번호가 1,000개를 넘으면 요청 전체를 429로 거절합니다.

`results`에는 요청 순서로 `id`, 성공 여부 `ok`, 사유 `reason`을 담습니다. `mode`는 새 요청에서는 항상 `permanent`(완전 삭제)입니다. `trash`는 옛 판이 남긴 결과에서만 나옵니다. 성공 여부를 먼저 확인하십시오. `changed`는 파일 변경, `in_use`는 잠금, `expired`는 만료, `unknown`은 번호나 처리 결과를 확인할 수 없다는 뜻입니다. 유효한 번호를 다시 보내면 처음 결과를 돌려줍니다. `unsent`는 첫 연결에 실패해 삭제 요청을 보내지 못했다는 뜻입니다. 이때만 자동으로 다시 시도할 수 있습니다. 연결이 돌아오면 후보를 다시 조회하고 사본과 식별값을 확인한 뒤 새 번호를 쓰십시오. 실패하거나 답이 없으면 원본을 직접 지우지 마십시오.

### 결과 알림

`{"text":"보관을 마쳤습니다"}`처럼 제목 없이 1~2,000자 글을 보내십시오. `queued`는 대기열 접수 여부입니다. `reason`이 `disabled`이면 알림이 꺼져 있고 `missing_secret`이면 봇 설정이 없으며 `full`이면 대기열이 가득 찼습니다. 모든 키를 합해 1분에 5건까지 접수하며 넘으면 429입니다.
