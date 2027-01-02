# 로그 내려받기 묶음에 들어가는 것

## 로그를 보내기 전에 읽어 주십시오

설정 > 정보의 "로그 내려받기"는 문제를 알려 주실 때 원인을 바로 볼 수 있도록, 로그를 거의 그대로 묶습니다. 많이 가리기보다 무엇이 들어가는지 알려 드리는 쪽을 택했습니다.

**들어가는 정보**

- 녹화하는 채널의 이름과 채널 ID, 다시보기 채널의 이름과 ID
- 방송·영상 제목, 녹화 파일 이름과 서버 안의 경로
- 녹화 시각과 길이, 파일 크기, 영상 번호와 방송 번호(liveId)
- 설정값(비밀이 아닌 것), 오류 내용과 오류 문장
- 프로그램·Python·ffmpeg 버전, 운영체제 문자열, 디스크 용량
- 치지직 주소(서명·토큰 값은 가립니다), 유튜브 영상 ID와 주소의 호스트·꼴(서명·만료 등 값은 가립니다)
- yt-dlp 판과 yt-dlp가 낸 경고 문장(`live_recorder.youtube`)
- 채팅 작업기의 사건 기록(`ext/chzzk_chat/worker.jsonl`): 사건 이름, 시각, 채널 ID, 방송 번호, 횟수·초, 예외 형식 이름
- 접근 키로 한 바꾸는 요청의 기록(`api_key_request`: 키 이름, 키 값의 앞 8자, 방법, 경로의 꼴, 결과 코드)과 키 발급·채팅 읽기 변경·폐기·실패 사건(`api_key_chat_changed`·`api_key_created`·`api_key_revoked`·`api_key_failed`). 키 값과 요청 본문은 남기지 않습니다

**들어가지 않는 정보**

- 쿠키(`NID_AUT`·`NID_SES`, 씨미 `mauth-authorization-code`와 다시보기·클립의 서명 쿠키 `CloudFront-Policy`·`CloudFront-Signature`·`CloudFront-Key-Pair-Id`, 유튜브 `SID`·`SAPISID`·`__Secure-3PAPISID`·`LOGIN_INFO` 등. 유튜브 쿠키 파일 글 전체), 관리자 비밀번호, 텔레그램 봇 토큰과 chat_id, 첫 설정 코드, 로그인 세션·CSRF 토큰, 접근 키 값(`vr_…`, `Authorization` 머리글). 로그에 섞여 있더라도 `[가림]`으로 바꿉니다.
- 접속한 쪽의 주소(IPv4·IPv6)는 `[주소]`, 관리자 사용자 이름은 `관리자`로 바꿉니다.
- 영상 파일, DB 파일(`recorder.sqlite3`·`replay.sqlite3`), 비밀 저장소 파일(`secrets/`)은 넣지 않습니다.
- 채팅 본문, 닉네임, 채팅 사용자 ID, 채팅 접속 토큰·주소는 넣지 않습니다. 작업기는 이런 값을 사건 기록에 쓰지 않고, 묶을 때도 아래 표에 있는 필드만 옮깁니다.

**올리기 전에**

- 이슈 게시판처럼 공개된 곳에 올리면 누구나 볼 수 있습니다. 위의 "들어가는 정보"가 모두 보입니다.
- 꺼려지면 내려받기 전에 "더 가리기"를 켜십시오. 채널·제목·파일 이름·주소를 대신 이름으로 바꾸고 문장을 뺍니다. 대신 문제 분석이 어려워집니다.
- 또는 올리기 전에 zip을 직접 열어 보십시오. 로그와 진단 요약은 메모장에서 열 수 있습니다. 허브 묶음에서는 플랫폼별 zip도 열어 보십시오. 아래 "보내기 전에 볼 것"을 참고하십시오.

## 이 문서를 고칠 때

로그에 새 필드나 새 이벤트를 더하면 이 문서의 표와 가리기 규칙(`live_recorder/logmask.py`의 `FIELDS`)을 함께 고칩니다. `tests/common/test_logexport.py`가 코드의 로그 호출에 쓰인 `extra` 필드 이름과 `event` 값이 모두 이 문서에 있는지 확인합니다.

## 만드는 방식

| 항목 | 내용 |
|---|---|
| 요청 | `POST /api/logs/export`, 본문 `{"range": "1"\|"3"\|"7"\|"all", "strict": true\|false}`. 기본은 최근 3일, 더 가리기 꺼짐(`strict` 생략 = `false`) |
| 권한 | 로그인이 필요합니다. CSRF 검사를 거칩니다. 계정이 없는 보기 전용 모드에서는 거부합니다 |
| 파일 이름 | `vodrecorder-logs-YYYYMMDD-HHMMSS.zip`. 플랫폼 역할에서는 `vodrecorder-logs-<플랫폼>-YYYYMMDD-HHMMSS.zip`입니다. 시각은 Asia/Seoul입니다 |
| 서버에 남는 것 | 없습니다. 묶음은 메모리에서 만들어 응답으로만 보냅니다. 임시 파일을 쓰지 않습니다. 로그에 `log_export` 이벤트 한 줄이 남습니다 |
| 동시 요청 | 한 번에 하나만 만듭니다. 만드는 중에 다시 누르면 409로 거부합니다. 묶음은 별도 스레드에서 만들어 녹화 감시를 막지 않습니다 |
| 크기 | 압축 전 64 MiB를 넘으면 두 로그 파일의 줄을 시각 순으로 보아 오래된 줄부터 뺍니다. 뺀 줄 수는 `manifest.json`의 `trimmed`에 적습니다 |
| 기간 | 로그 줄의 `ts`, 다시보기 작업 로그의 `at`이 (지금 − 고른 일수) 이후인 줄만 넣습니다. "전체"는 남아 있는 모든 줄입니다. 진단 요약(`diagnostics/`)은 기간과 상관없이 지금 상태입니다(세션은 최근 200개) |
| 화면 | 기간, "더 가리기" 칸(기본 꺼짐), 내려받기 단추. 단추 옆에 무엇이 들어가고 무엇이 빠지는지와 이 문서 안내를 늘 보입니다. "더 가리기"를 켤 때 "값이 빠져 문제 분석이 어려워진다"는 확인을 한 번 받고, 취소하면 꺼진 채로 둡니다. 끌 때는 묻지 않습니다 |

## 묶음의 파일

| 파일 | 내용 | 원본 |
|---|---|---|
| `manifest.json` | 만든 시각, 프로그램 이름·버전, 고른 기간, 가리기 수준, 파일별 줄 수·크기, 가린 건수, 대신 이름 개수, 읽지 못한 로그 줄 수, 잘라 낸 줄 수, 넣지 않은 것 목록 | 묶음을 만들며 적습니다 |
| `logs/live-recorder.jsonl` | 서버 로그 파일(`live-recorder.log`와 순환된 `live-recorder.log.1`~`.5`)에서 고른 기간의 줄. 플랫폼 역할에서는 `logs/<플랫폼>.jsonl`에 `<로그>/<플랫폼>/<플랫폼>.log*`를 담습니다. 한 줄에 JSON 하나, 오래된 것부터 | 로그 폴더. 5 MiB씩 5개 순환 |
| `replay/job-logs.jsonl` | 다시보기·클립·유튜브 영상 작업별 로그에서 고른 기간의 줄. **downloads 확장이 켜져 있을 때만** 들어갑니다(로그 내려받기는 확장이 내놓은 줄을 묶기만 합니다) | `replay/replay.sqlite3`의 `logs` 표. 작업마다 최근 200줄 |
| `ext/chzzk_chat/worker.jsonl` | 채팅 작업기의 사건 기록에서 고른 기간의 줄. **chzzk_chat 확장이 켜져 있고 기록이 있을 때만** 들어갑니다 | 채팅 자료 폴더의 `.chat-log/worker-YYYYMMDD.jsonl`(7일, 하루 2 MiB까지). 녹화기가 1분마다 끝부분 2,000줄·512 KiB까지 읽어 둔 사본 |
| `diagnostics/summary.json` | 만든 시각, 버전(live_recorder, Python, 운영체제 문자열, ffmpeg·ffprobe의 `-version` 첫 줄), 디스크 사용량(데이터·녹화·로그 폴더의 전체·사용·여유 바이트) | 진단팩과 같은 함수 |
| `diagnostics/settings.json` | 설정값(비밀 아닌 것), 채널별 화질·확장자·자동 녹화·코덱 우선순위, 비밀 저장소 파일이 있는지 여부. 켠 확장의 설정(예: downloads의 `replay_*`)도 같은 자리에 들어갑니다(경로는 설정 여부만) | 진단팩과 같은 함수 |
| `diagnostics/sessions.json` | 최근 세션 200개의 시각·채널·종료 사유·종료코드·길이·크기·수신 방식·마무리 결과·주소 갱신 횟수 | 녹화 저장소의 세션 기록 |
| `diagnostics/log_summary.json` | 고른 기간의 로그에서 경고·오류를 (수준, 로거, 이벤트, 문장 틀, 예외 형식)으로 묶은 횟수와 처음·마지막 시각, 수준별 줄 수 | 진단팩과 같은 함수 |

넣지 않는 것: 쿠키(`secrets/chzzk-cookies.json`), 계정(`secrets/account.json`), 텔레그램 봇 토큰·chat_id(`secrets/telegram.json`), 첫 설정 코드 파일, DB 파일 자체(`recorder.sqlite3`, `replay.sqlite3`), 녹화·다시보기 영상 파일, 진단팩 zip. 묶음의 파일 목록은 위 여덟 개로 정해져 있습니다. downloads 확장이 꺼져 있으면 `replay/job-logs.jsonl`이 없고, `manifest.json`의 넣지 않은 것 목록에서도 `replay.sqlite3`·다시보기 영상이 빠집니다. 진단 요약을 내놓는 확장이 켜져 있으면 `diagnostics/extensions.json`이 더해집니다(들어 있는 세 확장은 내놓지 않습니다).

진단 요약(`diagnostics/`)은 원래 진단팩처럼 채널 이름과 ID를 넣지 않고 채널을 `채널-N`으로 적습니다. 두 수준 모두 같습니다. 로그 줄의 `channel_id`와 이어 보려면 더 가리기를 켭니다(그때 같은 채널은 모든 파일에서 같은 `채널-N`입니다).

## 허브의 묶음

설정 > 정보 > 로그 내려받기에서 같은 기간과 가리기 수준을 고릅니다. 로그인 세션과 CSRF 값이 필요합니다. 파일 이름은 `vodrecorder-logs-hub-YYYYMMDD-HHMMSS.zip`이며 시각은 Asia/Seoul입니다.

| 파일 | 내용 |
|---|---|
| `logs/hub.jsonl` | 허브의 현재 로그와 순환된 로그에서 고른 기간의 줄. 가린 줄을 오래된 파일부터 담습니다 |
| `diagnostics/summary.json` | 프로그램·Python·운영체제 버전, 데이터·녹화·로그 폴더의 디스크 사용량 |
| `diagnostics/log_summary.json` | 가린 허브 로그의 수준별 개수와 경고·오류 요약 |
| `platforms/<플랫폼>.zip` | 열린 플랫폼이 같은 기간·가리기 수준으로 내준 묶음의 원래 바이트. 안의 파일은 위의 플랫폼 묶음 형식을 따릅니다 |
| `manifest.json` | 마지막 파일입니다. 허브 파일·가린 수·잘라 낸 줄 수와 플랫폼별 결과(`sources`)를 담습니다. 받은 묶음의 파일명은 `file`에, 넣지 못한 까닭은 `reason`에 적습니다 |

허브도 세션·CSRF, 텔레그램 봇 토큰과 chat_id, 첫 설정 코드, 역프록시 비밀, 접근 키 값을 가립니다. 허브 비밀 저장소, DB 파일, 녹화 파일은 넣지 않습니다. 허브 자신의 줄은 압축 전 64 MiB 한도에 맞춰 오래된 줄부터 뺍니다.

열린 플랫폼에 하나씩 요청하며 출처별로 압축된 크기 32 MiB와 60초까지 기다립니다. 꺼진 플랫폼에는 요청하지 않고 `sources`에 `off`로 적습니다. 열린 플랫폼이 상태를 보고하지 않았거나 보고가 끊겼거나 판이 다르면 `waiting`·`lost`·`version`을 적습니다. 응답 실패(`http_<상태>`), 크기 초과(`too_large`), 시간 초과(`timeout`), 받다가 끊김(`incomplete`), ZIP이 아님(`invalid_zip`)은 각각 해당 출처를 빼고 다음으로 넘어갑니다.

허브는 임시 파일을 쓰지 않고 묶음을 응답으로 흘려보냅니다. 겹친 요청은 409로 거부합니다. 브라우저에서 다운로드 연결이 끊기면 받던 플랫폼 요청을 취소하고 묶음을 만들던 자리를 풉니다.

## 로그 줄(`logs/live-recorder.jsonl`)의 필드

모든 줄은 `live_recorder/logs.py`의 `JsonFormatter`가 씁니다. 기본 수준에서는 모든 필드가 그대로 남고 늘 가리는 것(아래 "가리기" 절)만 바뀝니다. 표의 "더 가리기" 열은 더 가리기를 켰을 때 그 필드가 어떻게 되는지입니다.

### 모든 줄에 있는 필드

| 필드 | 내용 | 더 가리기 |
|---|---|---|
| `ts` | 기록 시각. UTC ISO 8601, 밀리초까지 | 남는다 |
| `level` | `INFO`·`WARNING`·`ERROR`·`CRITICAL` | 남는다 |
| `logger` | 로거 이름: `live_recorder.instance.state_link`(플랫폼의 허브 접점), `live_recorder.instance.handoff`(플랫폼의 후처리 인계 전송), `live_recorder.hub.handoffs`(허브의 후처리 인계 수신), `live_recorder.engine`(감시·녹화), `live_recorder.receiver`(녹화 수신 프로세스의 표준 오류 출력), `live_recorder.finalize`(마무리), `live_recorder.merge`(나뉜 녹화 합치기), `live_recorder.maintenance`(점 폴더 격리·파일 없는 기록 점검), `live_recorder.notify`(텔레그램), `live_recorder.web`(웹·로그인), `live_recorder.store`(설정 저장소), `live_recorder.replay.store`(downloads 확장의 다시보기 저장소 옮기기. 이름은 그대로 둡니다), `live_recorder.events`(사건 알림), `live_recorder.extensions`(확장 등록), `live_recorder.youtube`(유튜브 플랫폼 모듈의 yt-dlp 글), `live_recorder.ext.<이름>`(확장이 남기는 줄) | 남는다 |
| `msg` | 값이 채워진 문장. 파일 이름, 방송 제목, 오류 문장, 도구 출력이 들어 있을 수 있다 | 빠진다 |
| `tmpl` | 값을 채우기 전의 문장 틀(예: `녹화 시작 %s`). 인자가 있는 호출에만 있다 | 남는다. 인자가 없는 호출의 고정 문장(예: `종료 시작`)도 더 가리기에서는 `tmpl`로 남긴다. 코드에 적힌 고정 문장이 아닌 `msg`(수신기 출력, 값을 미리 채운 문장)는 틀 없이 빠진다 |
| `exc` | 예외가 있을 때의 전체 traceback. 서버의 파일 경로와 예외 문장(값이 들어 있을 수 있다)이 들어 있다 | 빠지고 `exc_type`(예외 형식 이름, 예: `ValueError`)만 남는다 |
| `exc_type` | 더 가리기에서만 생긴다. `exc`의 마지막 줄에서 형식 이름만 뗀 것 | (더 가리기에서 생김) |

### 호출이 더하는 필드(`extra`)

| 필드 | 내용 | 더 가리기 |
|---|---|---|
| `event` | 이벤트 이름(아래 표). 프로그램이 정한 영문 이름 | 남는다 |
| `channel_id` | 채널 ID(치지직은 32자리 16진수). 어느 플랫폼의 채널인지는 `platform`에 있다 | `채널-N`. 묶음 안에서 같은 채널은 모든 파일에서 같은 번호다. 녹화 채널을 채널 목록 순서로 먼저 번호를 매기고(진단 요약의 채널 순서와 같다), 다시보기 채널, 그 밖에 나온 ID 순이다 |
| `platform` | 채널에 관한 줄의 플랫폼 식별자(예: `chzzk`). 프로그램이 정한 값이다 | 남는다. 식별 정보가 아니고, 빼면 채널 번호가 어느 플랫폼의 것인지 알 수 없다 |
| `session_id` | 녹화 저장소의 세션 번호(정수) | 남는다 |
| `merge_id` | 나뉜 녹화 합치기 작업 번호(정수) | 남는다 |
| `live_id` | 방송 ID(치지직 방송 번호 liveId, 유튜브 영상 ID) | `방송-N` |
| `client` | 로그인·첫 설정을 한 접속 주소(IPv4·IPv6. 신뢰한 프록시 뒤면 전달된 주소) | `[주소]`(기본 수준에서도 늘 `[주소]`입니다) |
| `fails` | 같은 채널의 연속 실패 횟수 | 남는다 |
| `error_flag` | 연속 실패가 한도에 닿았으면 1, 아니면 0 | 남는다 |
| `header_present` | 프록시 비밀 헤더가 요청에 있었는지(true/false). 값은 남기지 않는다 | 남는다 |
| `source` | 녹화 수신 방식: `live`(일반), `timemachine`(타임머신) | 남는다 |
| `pid` | 녹화 수신 프로세스 번호 | 남는다 |
| `rewind` | 되감기 초(타임머신) | 남는다 |
| `kind` | 녹화가 끝난 방식: `ended`, `user_stop`, `shutdown`, `stalled`, `endlist_again`, `start_failed`, `disconnected` | 남는다 |
| `exit_code` | 녹화 수신 프로세스의 종료코드 | 남는다 |
| `bytes` | 받은 파일 크기(바이트) | 남는다 |
| `end_reason` | 세션 종료 사유: `broadcast_end`, `user_stop`, `stalled`, `error`, `server_shutdown` | 남는다 |
| `result` | 쿠키 확인 결과: `valid`, `expired`, `missing`, `failed` | 남는다 |
| `reason` | 쿠키 확인을 한 까닭: `daily`(하루 한 번), `button`(화면의 확인 단추). 저장소 옮기기 실패(`store_migration_failed`)에서는 SQLite 예외 형식 이름. 지난 부분 받기 사건(`past_*`)에서는 받지 않은·다시 받는·끝난 까닭. 유튜브 HLS 빠짐은 `no_hls`·`no_formats`·`drm`. `url_refresh`·`record_end`·`live_not_recorded`에서도 정해진 까닭 코드만 남긴다 | 남는다 |
| `ok` | `url_refresh`의 성공 여부(참·거짓) | 남는다 |
| `error_type` | `url_refresh` 실패 시 예외 형식 이름 | 남는다 |
| `error_code` | `url_refresh` 실패 시 플랫폼 오류 코드(예: `playback_id_mismatch`) | 남는다 |
| `kept` | `url_refresh` 실패 시 기존 주소로 계속 받는지(참·거짓) | 남는다 |
| `track` | `segment_token_400`의 트랙(`video`·`audio`) | 남는다 |
| `init` | `segment_token_400`이 초기화 조각인지(참·거짓) | 남는다 |
| `segments`, `audio_segments`, `gaps`, `refreshes`, `segment_token_400`, `segment_4xx`, `segment_5xx`, `segment_gone`, `init_dropped` | `record_end`의 영상·음성 조각 수, 누락, 주소 갱신 성공 수, 토큰을 붙인 400·그 밖의 4xx·5xx 응답 수, 404·410으로 건너뛴 조각 수, 미디어 없이 버린 초기화 조각 수(보고된 값만 남긴다) | 남는다 |
| `stalled_track` | `record_end`가 정체로 끝났을 때 멈춘 트랙(`video`·`audio`·`both`) | 남는다 |
| `exit_reported` | `record_end`에서 수신기 종료 사건을 받았는지(참·거짓) | 남는다 |
| `notify_event` | 텔레그램 알림 종류: `start_failed`, `abnormal_end`, `timemachine_fallback`, `codec_changed`, `finalize_failed`, `disk_low`, `cookie_expired`, `record_start`, `record_end`, `user_stop`, `finalize_done`, `merge_done`, `merge_failed` 등 | 남는다 |
| `attempt` | 텔레그램 알림을 다시 보낸 횟수(몇 번째 시도인지). `past_started`·`past_retry`에서는 덩어리 하나 없이 이어서 실패한 횟수 | 남는다 |
| `status` | 마무리 결과: `done`, `skipped`, `failed`, `pending`. 접근 키 요청(`api_key_request`)에서는 HTTP 결과 코드. `past_ended`에서는 `done`·`gave_up`·`stopped` | 남는다 |
| `tool` | 채팅 MCP 조회 도구 이름 | 남는다 |
| `status_age` | 채팅 수집기 `status.json`의 나이(초). 시각이 없으면 비어 있다 | 남는다 |
| `status_problem` | 채팅 수집기 상태를 응답 없음으로 본 근거: `missing`, `os:<예외 형식>`, `invalid`, `schema`, `no_at`, `stale`, `future` | 남는다 |
| `worker_state` | 채팅 수집기가 상태 파일에 적은 상태(예: `running`, `invalid_config`, `stopped`) | 남는다 |
| `notify_result` | 확장 알림 요청 결과: `queued`, `off`, `repeat`, `full`, `limited`, `error` | 남는다 |
| `offline_seconds` | 채팅 수집기를 응답 없음으로 본 뒤 회복까지 걸린 초 | 남는다 |
| `quiet_seconds` | 텔레그램 수신처를 바꾼 뒤 알림을 쉬는 초(`notify_target_changed`) | 남는다 |
| `key_name` | 접근 키에 관리자가 붙인 이름 | 더 가리기의 값 규칙을 따른다 |
| `key_prefix` | 접근 키 값의 앞 8자(`vr_` + 5자. 키로 쓸 수 없는 길이) | 남는다 |
| `scope` | 접근 키의 권한(`view`·`operate`) | 남는다 |
| `method` | 접근 키 요청의 HTTP 방법 | 남는다 |
| `route` | 접근 키 요청의 경로 꼴(`/api/channels/{channel_id}`처럼 값 없이) | 남는다 |
| `quality_wanted` | 채널의 화질 설정(`best`, `1080p` …). `record_start`에만 | 남는다 |
| `codec_prefer` | 채널의 영상 코덱 우선순위(`h264`·`hevc`·`av1`·`any`). `record_start`에만 | 남는다 |
| `track_height`, `track_fps`, `track_codec`, `track_bitrate` | 플랫폼 화질 목록에서 고른 트랙의 높이·프레임레이트·코덱·비트레이트. 모르면 `null`. `record_start`에만 | 남는다 |
| `codec` | 실제로 받은 영상 코덱(`h264`·`hevc`·`av1`). `stream_selected`에만 | 남는다 |
| `codecs` | 고른 변형의 재생목록 `CODECS` 원문(`hvc1.1.2.L123.90,mp4a.40.2`). 영문·숫자·`.,_ -`만 든 100자 이하일 때만 있다 | 남는다 |
| `width`, `height`, `frame_rate`, `bandwidth` | 고른 변형의 해상도·`FRAME-RATE`·대역폭(bit/s). 재생목록에 없으면 `null` | 남는다 |
| `separate_audio` | 음성을 따로 받는지(참·거짓) | 남는다 |
| `start_seq` | 처음 받은 영상 조각 번호 | 남는다 |
| `offered` | 마스터 재생목록이 내놓은 변형 요약 목록(`1080p60 HEVC 8.2Mbps` 꼴, 최대 20개). 주소는 없다 | 남는다 |
| `from_version` | 저장소를 옮기기 전 형식 번호(정수) | 남는다 |
| `db` | 옮긴 저장소: `replay`(다시보기 저장소). 녹화 저장소의 줄에는 없다 | 남는다 |
| `event_name` | 사건 알림의 사건 이름: `server_started`, `server_stopping`, `channel_added`, `channel_updated`, `channel_removed`, `record_started`, `record_ended`, `finalize_started`, `finalize_ended`, `settings_changed` | 남는다 |
| `extension` | 확장 이름. 프로그램이 정한 영문 이름이다. `extensions_migrated`에서는 켠 확장들을 쉼표로 이은 것 | 남는다 |
| `keys` | `extensions_migrated`에서 확장 설정으로 옮긴 설정 키 수 | 남는다 |
| `platform_counts` | 시작할 때 발견된 다른 플랫폼의 녹화 DB 행 수. 플랫폼 ID마다 `channels`·`sessions` 개수 | 남는다 |
| `channels` | 요청 창구 사건의 감시 중인 채널 수 | 남는다 |
| `interval` | 요청 창구 사건의 채널 사이 간격(초) | 남는다 |
| `cycle` | 요청 창구 사건의 한 바퀴 시간(초) | 남는다 |
| `file_count` | 일괄 ZIP 다운로드(`files_zip_start`·`files_zip_end`)에 담은 파일 수 | 남는다 |
| `missing_count` | 일괄 ZIP 다운로드에서 잠김·열기 실패로 뺀 파일 수 | 남는다 |
| `disconnected` | 일괄 ZIP 다운로드가 끝까지 가지 못하고 연결이 끊겼는지(참·거짓) | 남는다 |
| `timeout` | 일괄 ZIP 다운로드 전송 유휴 제한 시간(초) | 남는다 |
| `option` | 잘못된 값이 들어와 기본값으로 돌리거나 무시한 환경변수 이름(예: `LIVE_RECORDER_ARCHIVE_HOURLY_LIMIT`) | 남는다 |
| `path` | 점 폴더 격리(`dotdir_*`)나 파일 없는 기록 점검(`file_missing`·`file_reappeared`)의 대상 경로 | 더 가리기에서 `[파일]`로 바꾼다 |
| `count` | 파일 없는 기록 정리(`missing_records_cleaned`)에서 지운 기록 수, 채팅 방송 상태 확인이 실패하거나 풀린 채널 수(`chat_lookup_failing`·`chat_lookup_recovered`), 유튜브 HLS가 연속으로 빠진 확인 횟수, 텔레그램 수신처를 바꿀 때 버린 알림 수(`notify_target_changed`) | 남는다 |
| `ytdlp_version` | 사용한 yt-dlp 판 번호 | 남는다 |
| `hls` | 받은 HLS 종류: `split+muxed`·`split`·`muxed`·`none` | 남는다 |
| `protocols` | 프로토콜별 형식 개수, 이름순 최대 8종 | 남는다 |
| `max_height` | 영상의 최대 높이 또는 없음 | 남는다 |
| `missing_seconds` | HLS가 연속으로 빠진 초 | 남는다 |

이 표에 없는 필드가 줄에 있으면 더 가리기에서는 빼고 `manifest.json`의 `masked.unknown_field`에 센다.

### 이벤트와 문장

`tmpl`의 `%s`·`%d`·`%r` 자리에 들어가는 값은 `msg`에만 있다(더 가리기에서는 빠진다). "값" 열은 기본 수준에서 `msg`에 보이는 것이다.

| 로거 | `event` | 수준 | 문장 틀(`tmpl` 또는 고정 문장) | 값(`msg`에만) | 더하는 필드 |
|---|---|---|---|---|---|
| engine | `started` | INFO | `기동 완료. 채널 %d개` | 채널 수 | — |
| engine | `platform_rows_skipped` | WARNING | `다른 플랫폼의 녹화 DB 행을 건너뛴다: %s` | 플랫폼별 채널·세션 수 | `platform_counts` |
| engine | `platform_missing` | WARNING | `이 설치본에 없는 플랫폼의 채널은 감시하지 않는다: %s` | 플랫폼 식별자 | `platform` |
| engine / finalize / merge | `output_dir_outside` | WARNING | 상한 밖 채널·세션·합본 건너뜀 문장(저장 폴더·기동 복구·마무리·합치기 복구/실행) | 채널 이름(가림)과 허용 범위 사유, 또는 세션/합치기 ID | `channel_id` 또는 `session_id` 또는 `merge_id`, `platform` |
| engine | `tool_version` | INFO | `%s: %s` | 도구 이름(ffmpeg·ffprobe·수신 도구), `-version` 첫 줄 | — |
| engine | `stopping` | INFO | `종료 시작` | — | — |
| engine | `stopped` | INFO | `종료 완료` | — | — |
| engine | `record_start` | INFO | `녹화 시작 %s (%s)` | 녹화 파일 이름(채널 이름·방송 제목이 들어 있다), 고른 화질·설정·수신 방식 문장 | `channel_id`, `platform`, `session_id`, `live_id`, `source`, `pid`, `rewind`, `quality_wanted`, `codec_prefer`, `track_height`, `track_fps`, `track_codec`, `track_bitrate` |
| engine | `stream_selected` | INFO | `받는 스트림 %s` | 받은 코덱·해상도·프레임레이트·대역폭·`CODECS`·수신 방식 문장 | `channel_id`, `platform`, `session_id`, `codec`, `codecs`, `width`, `height`, `frame_rate`, `bandwidth`, `separate_audio`, `start_seq`, `offered` |
| engine | `record_end` | INFO 또는 WARNING | `녹화 끝 %s: %s` | 끝난 방식, 상세 문장(종료코드, 까닭 코드) | `channel_id`, `platform`, `session_id`, `live_id`, `kind`, `exit_code`, `bytes`, `end_reason`, `reason`, `stalled_track`, `exit_reported`, `segments`, `audio_segments`, `gaps`, `refreshes`, `segment_token_400`, `segment_4xx`, `segment_5xx`, `segment_gone`, `init_dropped` |
| engine | `endlist_again` | INFO | `방송 종료로 본다: %s` | 상세 문장 | `channel_id`, `platform`, `live_id` |
| engine | `live_not_recorded` | INFO | `방송 중이지만 녹화하지 않음: %s` | 까닭 코드(`user_stop`·`suppressed`·`link`) | `channel_id`, `platform`, `live_id`, `reason` |
| engine | `failure` | WARNING | `실패 %d회: %s` | 실패 횟수, 실패 문장(API 오류, 시작 실패 사유) | `channel_id`, `platform`, `live_id`, `session_id`, `fails`, `error_flag` |
| engine | `disk_low` | ERROR | (값을 채운 문장. 틀 없음) `디스크 여유 부족: N MiB < M MiB` | 여유 공간·한도 | `channel_id`, `platform` |
| engine | `playback_id_mismatch` | WARNING | `방송 ID와 재생 ID가 달라 일반 수신으로 녹화를 계속합니다` | 없음 | `channel_id`, `platform` |
| engine | `timemachine_fallback` | WARNING | (값을 채운 문장. 틀 없음) `타임머신 실패(…). 일반 수신으로 전환` | API 오류 문장 | `channel_id`, `platform` |
| engine | `live_info_changed` | INFO | `녹화 중 방송 정보가 바뀌었다: %s` | 바뀐 것(`adult_on`·`adult_off`·`title`). 제목은 적지 않는다 | `reason`, `channel_id`, `platform`, `live_id` |
| engine | `codec_changed` | WARNING | `녹화 중 영상 코덱이 바뀌었다 %s → %s` | 앞뒤 코덱 이름(`h264`·`hevc`·`av1`) | `channel_id`, `platform`, `session_id` |
| engine | `codec_change_gap`, `restart_resume_gap` | WARNING | `나눈 파일 사이가 %.1f초 비었다` | 빈 시간(초). 코덱이 바뀌어 나눈 경우와, 서버가 다시 뜬 뒤 이어 받은 경우 | `channel_id`, `platform`, `session_id` |
| engine | `restart_resume` | INFO | `서버가 다시 뜬 뒤 같은 방송을 앞 파일에 이어 받는다` | — | `channel_id`, `platform`, `session_id`(앞 세션), `live_id` |
| engine | `codec_differs` | WARNING | `정한 코덱(%s)과 다른 코덱(%s)을 받는다` | 코덱 이름 | `channel_id`, `platform`, `session_id` |
| engine | `url_refresh` | INFO | `재생 주소 갱신 %s ok=%s` | 갱신 까닭, 성공 여부 | `channel_id`, `platform`, `session_id`, `reason`, `ok`, `error_type`, `error_code`, `kept` |
| engine | `segment_token_400` | INFO | `조각 토큰 400 첫 발생 (%s, init=%s)` | 트랙(`video`·`audio`), 초기화 조각 여부 | `channel_id`, `platform`, `session_id`, `track`, `init` |
| engine | `segment_gap` | WARNING | `조각 누락 %s개` | 빠진 조각 수 | `channel_id`, `platform`, `session_id` |
| engine | `past_created` | INFO | `지난 부분 받기를 만들었다: 조각 %d~%d (%.0f초)` | 받을 조각 번호 범위와 길이. 방송당 한 번 | `channel_id`, `platform`, `live_id`, `start_seq`(받을 범위의 첫 번호) |
| engine | `past_skipped` | INFO | `지난 부분을 받지 않는다: %s` | 까닭: `audio_start_differs`(영상과 소리의 첫 조각이 다름), `first_seq_missing`(첫 번호가 없는 앞 녹화가 있음), `start_time_missing`. 녹화마다 한 번 | `channel_id`, `platform`, `live_id`, `reason` |
| engine | `past_started` | INFO | `지난 부분 받기 시작: 조각 %d부터 아래로` | 받기 시작하는 조각 번호. 수신기를 띄울 때마다 | `channel_id`, `platform`, `live_id`, `pid`, `attempt` |
| engine | `past_yielded` | INFO | `실시간 녹화에 양보해 지난 부분 받기를 멈췄다` | 실시간 녹화에 조각 누락·주소 갱신·끊김·밀림이 있어 1분 쉰다 | `channel_id`, `platform`, `live_id` |
| engine | `past_retry` | WARNING / ERROR | `지난 부분 받기가 끊겨 %d초 뒤 다시 받는다: %s` / `디스크 여유가 모자라 지난 부분을 받지 않고 기다린다` / `지난 부분을 붙이지 못했다: %s` | 기다리는 초, 수신기가 끝난 까닭(`past_net`·`past_auth`·`past_throttled` 등). 붙이기 실패는 운영체제 오류 문장 | `channel_id`, `platform`, `live_id`, `reason`, `attempt` |
| engine | `past_ended` | INFO / WARNING | `지난 부분 받기 끝 %s: %s (받은 길이 %.0f초)` | 끝난 상태(`done`·`gave_up`·`stopped`), 까닭(확정된 덩어리가 없거나 온전하지 않으면 `chunk_broken`), 받은 길이 | `channel_id`, `platform`, `live_id`, `status`, `reason`, `bytes` |
| engine | `past_recovered` | WARNING | `지난 부분의 등록만 다시 했다` | 기동 복구: 붙인 파일은 있는데 등록이 사라져 다시 등록함 | `channel_id`, `platform`, `live_id` |
| engine | `past_exception` | ERROR | `지난 부분 받기 준비 중 예외` / `지난 부분 받기 관리 중 예외` / `지난 부분 받기 중 예외` / `지난 부분 받기 알림 중 예외` / `지난 부분 받기 재시각 저장 중 예외` | — (`exc`에 traceback). 실시간 녹화는 그대로 돈다 | `channel_id`, `platform`, `live_id`(있을 때) |
| engine | `worker_exception` | ERROR | `채널 감시 중 예외` | — (`exc`에 traceback) | `channel_id`, `platform` |
| engine | `recover_session` | WARNING | `닫히지 않은 세션을 정리했다` | — | `session_id`, `bytes` |
| engine | `recover_orphan` | WARNING | `기록 없는 .part를 찾았다. 손대지 않았다: %s` | 파일 이름 | `channel_id`, `platform` |
| engine | `refinalize` | INFO | `마무리 실패로 남은 원본을 다시 마무리한다` | — | `session_id` |
| engine | `finalize_exception` | ERROR | `마무리 작업 예외: %s` | 예외 형식 이름 | `session_id`, `channel_id`, `platform` |
| engine | `cookie_check` | INFO | `쿠키 확인 %s (%s)` | 결과, 까닭 | `result`, `reason`, `platform` |
| engine | `cookie_check_exception` | ERROR | `쿠키 확인 중 예외` | — (`exc`) | — |
| engine | `control` | INFO | `조작 %s: %s` | CLI 조작 이름(`start`·`stop`·`remove`·`refinalize:N`), 결과 문장 | `channel_id`, `platform` |
| engine | `gate_paused` | WARNING | `요청 창구를 멈춘다 %g초` | 멈추는 초(5·10·20분, 요청 제한·봇 확인을 받음) | `platform`, `channels`, `interval`, `cycle` |
| engine | `gate_resumed` | INFO | `요청 창구를 다시 연다` | — (찔러 본 확인이 됐다) | `platform`, `channels`, `interval`, `cycle` |
| engine | `gate_cycle_extended` | INFO | `한 바퀴가 스캔 주기보다 길어 주기를 늘렸다: 채널 %d개, 간격 %g초, 한 바퀴 %g초` | 감시 중인 채널 수, 채널 사이 간격, 한 바퀴 시간 | `platform`, `channels`, `interval`, `cycle` |
| engine | `credential_needed` | WARNING | `로그인이 필요한 방송: %s` | `needed`(쿠키 없음) 또는 `rejected`(쿠키 거부) | `channel_id`, `platform`, `reason` |
| engine | `channel_lookup` | INFO | `채널 조회 %s` | 조회로 찾은 채널 ID | `platform`, `channel_id` |
| engine | `channel_lookup_failed` | WARNING | `채널 조회 실패: %s` | 플랫폼 오류 문장 | `platform` |
| engine | `platform_enabled` | INFO | `플랫폼을 켰다` | — (관리자가 고지에 동의하고 자체 점검을 통과함, 켠 시각은 `ts`) | `platform` |
| engine | `platform_disabled` | INFO | `플랫폼을 껐다` | — | `platform` |
| engine | `platform_enable_failed` | WARNING | `플랫폼 켜기 실패: %s` | 자체 점검이 실패한 까닭 | `platform` |
| engine | `control_exception` | ERROR | `조작 처리 중 예외` | — (`exc`) | — |
| engine | `maintenance_exception` | ERROR | `기동 시 점 폴더·기록 점검 중 예외`, `점 폴더·기록 점검 중 예외` | — (`exc`) | — |
| maintenance | `dotdir_quarantined` | INFO | `앱이 만들지 않은 점 폴더를 격리했다: %s (%d bytes)` | 원래 경로, 크기(바이트) | `path`, `bytes`, `result` |
| maintenance | `dotdir_quarantine_failed` | WARNING | `점 폴더 격리에 실패했다: %s (%s)` | 원래 경로, 실패 사유 코드 | `path`, `bytes`, `result` |
| maintenance | `dotdir_purged` | INFO | `7일 지난 격리 항목을 삭제했다: %s (%d bytes)` | 원래 경로, 크기(바이트) | `path`, `bytes`, `result` |
| maintenance | `dotdir_purge_failed` | WARNING | `격리 항목 삭제에 실패했다: %s (%s)` | 원래 경로, 실패 사유 코드 | `path`, `bytes`, `result` |
| maintenance | `file_missing` | WARNING | `녹화 파일이 없어졌다: %s`, `합본 파일이 없어졌다: %s` | 파일 이름 | `session_id` 또는 `merge_id`, `channel_id`, `platform`, `path` |
| maintenance | `file_reappeared` | INFO | `없어졌던 녹화 파일이 다시 나타났다: %s`, `없어졌던 합본 파일이 다시 나타났다: %s` | 파일 이름 | `session_id` 또는 `merge_id`, `channel_id`, `platform`, `path` |
| youtube | `ytdlp_message` | WARNING 또는 INFO | `yt-dlp: %s` | yt-dlp가 낸 경고·오류 문장(최대 300자). 주소가 들어 있을 수 있다(서명·만료 값은 가린다) | — |
| youtube | `ytdlp_no_js_runtime` | WARNING | `yt-dlp를 자바스크립트 실행기 없이 씁니다(deno를 찾지 못했습니다). 생방송 확인에는 없어도 됩니다` | — (이미지의 deno를 찾지 못했을 때만, 시작할 때 한 번) | — |
| store | `past_fill_consent` | INFO | `끊긴 구간 메우기 위험 고지에 동의했습니다` | 설정에서 끊긴 구간 메우기를 켤 때 한 번 | 없음 |
| store | `past_start_consent` | INFO | `방송 처음부터 녹화 위험 고지에 동의했습니다` | 설정에서 방송 처음부터 녹화를 켤 때 한 번 | 없음 |
| youtube | `youtube_streams` | INFO | `유튜브 방송 형식: %s` | HLS 종류·최대 높이·형식별 개수. 방송마다 또는 형식 요약이 바뀔 때 | `platform`, `channel_id`, `live_id`, `ytdlp_version`, `hls`, `protocols`, `max_height` |
| youtube | `youtube_hls_missing` | WARNING | `유튜브 HLS 없음(%s, %d번째): %s` | 까닭(`no_hls` 방송 중인데 HLS만 없음, `no_formats` 형식이 하나도 없음, `drm`), 이어진 횟수, 형식 요약. 처음, 까닭·요약 변화 또는 한 시간마다 | `platform`, `channel_id`, `live_id`, `ytdlp_version`, `hls`, `protocols`, `max_height`, `reason`, `count`, `missing_seconds` |
| youtube | `youtube_hls_recovered` | INFO | `유튜브 HLS 회복: %s` | 형식 요약. HLS가 다시 보일 때 | `platform`, `channel_id`, `live_id`, `ytdlp_version`, `hls`, `protocols`, `max_height`, `count`, `missing_seconds` |
| youtube | `ytdlp_selected` | INFO 또는 WARNING | `yt-dlp 고름: %s %s %s` | 서버가 시작할 때 고른 판, 출처(설치된 기본 판·교체한 판), 까닭 문장 | `reason`(`vendor`·`default`) |
| youtube | `ytdlp_fallback` | ERROR | `교체한 yt-dlp를 불러오지 못해 기본 판으로 뜹니다: %s` 또는 `교체한 yt-dlp를 불러오지 못해 기본 판으로 내려갑니다: %s` | 점검 실패 까닭 또는 예외 형식 이름 | — |
| youtube | `ytdlp_update_start` | INFO | `yt-dlp 갱신 시작` | — (관리자가 "yt-dlp 갱신"을 누름) | — |
| youtube | `ytdlp_update_ok` | INFO | `yt-dlp 갱신 성공 %s (yt-dlp-ejs %s)` 또는 `yt-dlp 이미 최신 %s` | 받은 판(또는 최신 판), 보조 묶음 판 | `result`(`ok`·`latest`) |
| youtube | `ytdlp_update_failed` | WARNING | `yt-dlp 갱신 실패: %s` | 실패 까닭(체크섬 불일치, 다른 호스트로 넘김, 크기 초과, 휠 안의 나쁜 경로, 자체 점검 실패 등) | — |
| youtube | `ytdlp_rollback` | INFO | `yt-dlp 기본 판으로 되돌림` | — | — |
| receiver | (없음) | INFO | (틀 없음) | 녹화 수신 프로세스의 표준 오류 한 줄(최대 500자). 도구 메시지, 파일 경로가 들어 있을 수 있다. 주소는 수신 프로세스가 쓰기 전에 스킴과 호스트만 남긴다 | `channel_id`, `platform`, `session_id` |
| finalize | `finalize` | INFO 또는 ERROR | `마무리 %s session=%s %s` | 결과, 세션 번호, 상세 문장(경로·예외 문장이 있을 수 있다) | `session_id`, `channel_id`, `platform`, `status` |
| finalize | `handoff_skipped` | WARNING | `후처리 인계를 건너뛴다: …` | 결과 파일이 없거나 녹화 루트 밖·심볼릭 링크·비일반 파일이어서 인계 줄을 적지 않은 까닭 | `platform`, `reason` |
| finalize | `av_length_mismatch` | WARNING | `영상과 음성 길이가 다르다: 영상 %.1f초, 음성 %.1f초` | 합친 파일의 영상·음성 길이(음성을 따로 받은 녹화만) | — |
| finalize | `remux_retry` | INFO | `변환 결과의 길이가 달라 시각이 뛰는 자리를 다르게 다뤄 다시 변환한다: 결과 %.1f초` | 첫 변환 결과의 길이(조각이 빠졌거나 시계가 바뀐 MPEG-TS 원본만) | — |
| finalize | `audio_missing` | WARNING | `따로 받는 음성을 받지 못해 영상만 남겼다` | — (음성을 따로 받기로 했지만 음성 원본이 빈 녹화. 뒤따르는 `finalize` 줄에 세션이 있다) | — |
| finalize | `lowprio_failed` | WARNING | `변환 우선순위를 낮추지 못했다. 그대로 변환한다: %s` | 실행기 경고 문장 | — |
| finalize | `duration_scan_failed` | WARNING | `길이 측정 실패 rc=%s %s` | ffprobe 종료코드, 오류 출력 끝 200자 | `session_id`, `channel_id`, `platform` |
| finalize | `finalize_exception` | ERROR | `마무리 중 예외 session=%s` | 세션 번호 (`exc`에 traceback) | `session_id`, `channel_id`, `platform` |
| merge | `merge_recovered_done` | INFO | `합치기 최종 이름 변경 후 중단된 작업을 완료 처리했다 merge=%s` | 합치기 번호 | `merge_id` |
| merge | `merge_recover_failed` | ERROR | `합치기 재시작 복구 실패 merge=%s: %s` | 합치기 번호, 실패 사유 | `merge_id` |
| merge | `merge_requeued` | INFO | `합치기 작업을 재시작 후 다시 대기열에 넣었다 merge=%s` | 합치기 번호 | `merge_id` |
| merge | `merge_loop_error` | ERROR | `합치기 작업 루프 오류` | — (`exc`) | — |
| merge | `merge_auto_enqueued` | INFO | `자동 합치기를 대기열에 넣었다: %s %s` | 채널 ID, 방송 ID | `channel_id`, `platform` |
| merge | `merge_auto_delete_skipped` | WARNING | `조각 자동 삭제 건너뜀 merge=%s: %s` | 합치기 번호, 건너뛴 사유 | `merge_id` |
| merge | `merge_auto_deleted` | INFO | `조각 폴더를 자동 삭제했다 merge=%s` | 합치기 번호 | `merge_id` |
| merge | `merge_done` | INFO | `나뉜 녹화 합치기 완료 merge=%s %s (%d bytes)` | 합치기 번호, 파일 이름, 크기 | `merge_id`, `channel_id`, `platform` |
| merge | `lowprio_failed` | WARNING | `합치기 우선순위를 낮추지 못했다: %s` | 실행기 경고 문장 | — |
| downloads.catalog | `catalog_unexpected_error` | WARNING | `목록 수집 중 예상하지 못한 오류: %s` | 예외 형식 이름 | `platform`, `channel_id`, `reason` |
| notify | `notify_dropped` | WARNING | `알림 대기열이 가득 차 버렸다` | — | `notify_event` |
| notify | `notify_error` | WARNING | `알림 준비 실패: %s` | 예외 형식 이름 | — |
| notify | `notify_error` | WARNING | `확장 알림 준비 실패: %s` | 예외 형식 이름 (확장이 보낸 알림) | — |
| notify | `notify_error` | WARNING | `알림 결과 전달 실패: %s` | 예외 형식 이름 (전송 결과를 받는 쪽의 오류) | — |
| notify | `notify_limited` | WARNING | `확장 알림 상한을 넘어 버렸다: %d초에 %d건` | 창 길이(초), 그 창의 상한 건수 (확장 하나가 상한을 넘을 때 창마다 한 번) | `notify_event` (`ext:<확장 이름>`) |
| notify | `notify_buttons` | INFO 또는 WARNING | `알림 단추 받기: %s` | 받기 상태(`ok`, `conflict`=같은 봇의 갱신을 다른 곳이 받음, `unconfigured`, `http_<코드>`, 예외 형식 이름). 바뀔 때만 | `result` |
| notify | `notify_button` | INFO | `알림 단추 누름: %s` | 처리 결과(`handled`, `unknown`, `other_chat`, `other_user`, `handler_<예외 형식>`). 단추 값과 누른 사람은 남기지 않는다 | `result`, `notify_event` (`ext:<확장 이름>`) |
| notify | `notify_failed` | WARNING | `알림 전송 실패: %s` | 실패 상세(HTTP 상태·텔레그램 설명. 토큰이 든 주소는 찍지 않는다) | `notify_event` |
| notify | `notify_retry` | INFO | `알림 재시도 (시도 %d): %s` | 시도 번호, 실패 상세(토큰이 든 주소는 찍지 않는다) | `notify_event`, `attempt` |
| notify | `notify_target_changed` | INFO | `알림 수신처가 바뀌어 %d초 쉼(버린 알림 %d건)` | 쉬는 초, 버린 알림 수(토큰·chat_id는 남기지 않는다) | `quiet_seconds`, `count` |
| web | `setup_code_created` | INFO | `첫 설정 코드를 만들었다. 코드는 컨테이너 로그에만 찍었다` | — | — |
| web | `setup_code_disabled` | WARNING | `설정 코드를 끈 상태입니다. 이 주소에 접속할 수 있는 누구나 관리자 계정을 만들 수 있습니다. 계정을 먼저 만드십시오` | — (환경변수 `LIVE_RECORDER_SETUP_CODE=off`로 켠 채 계정 없이 시작할 때마다) | — |
| web | `account_created` | INFO | `환경변수로 관리자 계정을 만들었다` | — | — |
| web | `account_created_setup` | INFO | `첫 설정 화면에서 관리자 계정을 만들었다` | — | `client` |
| web | `setup_locked` | WARNING | `첫 설정 잠금` | — | `client` |
| web | `setup_code_failed` | WARNING | `첫 설정 코드 실패` | — | `client` |
| web / hub.app | `trusted_proxies_env` | INFO | `환경변수로 신뢰할 프록시를 정했다` | — | — |
| web | `proxy_secret_on` | INFO | `프록시 비밀 헤더를 쓴다. 헤더가 맞는 요청만 신뢰할 프록시로 본다` | — (값은 찍지 않는다) | — |
| web | `proxy_secret_mismatch` | WARNING | `신뢰할 프록시 주소에서 온 요청에 프록시 비밀 헤더가 없거나 맞지 않아 전달 헤더를 무시했다` | — (전달 헤더나 비밀 헤더가 있던 요청만, 10분에 한 번. 값은 찍지 않는다. 연동 프로그램의 직접 호출은 찍지 않는다) | `client`, `header_present` |
| web | `untrusted_proxy_headers` | WARNING | `신뢰할 프록시가 비어 있어 X-Forwarded-For·X-Forwarded-Proto 헤더를 무시했다` | — (프로세스당 한 번. 헤더 값과 주소는 남기지 않는다) | — |
| web | `login` | INFO | `로그인` | — | `client` |
| web | `login_locked` | WARNING | `로그인 잠금` | — | `client` |
| web | `login_failed`(로그인), `password_check_failed`(비밀번호 변경의 현재 비밀번호) | WARNING | `비밀번호 확인 실패` | — | `client` |
| web | `password_changed` | INFO | `비밀번호 변경` | — | — |
| web | `log_export` | INFO | `로그 묶음을 내려 줬다` | — | — |
| web | `files_zip_start` | INFO | `일괄 다운로드 시작 %s (파일 %d개, 빠진 %d개, %d bytes)` | ZIP 파일 이름, 파일 수, 빠진 수, 전체 바이트 | `file_count`, `missing_count`, `bytes` |
| web | `files_zip_end` | INFO 또는 WARNING | `일괄 다운로드 끝 %s (파일 %d개, 보낸 %d bytes, 빠진 %d개, 끊김=%s)` | ZIP 파일 이름, 파일 수, 보낸 바이트, 빠진 수, 끊김 여부 | `file_count`, `missing_count`, `bytes`, `disconnected` |
| web | `files_zip_timeout` | WARNING | `일괄 다운로드 전송 시간 초과 %s (보낸 %d bytes)` | ZIP 파일 이름, 보낸 바이트 | `bytes`, `timeout` |
| files | `fm_root_warning` | WARNING | `권장하지 않는 기존 허용 루트가 유지되고 있습니다. 다른 경로로 옮기십시오` | — (프로세스당 한 번. 경로는 남기지 않는다) | `reason` |
| web | `api_key_extras_changed` | INFO | `덧붙은 권한 변경` | — | `key_name`, `key_prefix` |
| web | `api_key_chat_changed` | INFO | `채팅 읽기 허용`, `채팅 읽기 회수` | — | `key_name`, `key_prefix` |
| web | `api_key_created`, `api_key_revoked` | INFO | `접근 키 발급`, `접근 키 폐기` | — | `key_name`, `key_prefix`(발급은 `scope`도) |
| web | `api_key_failed` | WARNING | `접근 키 실패` | — (키 값은 남기지 않는다) | `client` |
| web | `api_key_locked` | WARNING | `접근 키 잠금` | — | `client` |
| web | `api_keys_revoked_all` | INFO | `접근 키 모두 폐기 %s개` | 폐기한 키 수(비밀번호 변경에서 고른 경우) | — |
| web | `secret_file_broken` | ERROR | `비밀 파일을 읽지 못함` | — (파일 내용은 남기지 않는다) | — |
| ext.chzzk_chat | `chat_mcp` | INFO | `채팅 MCP 조회` | 요청 인수와 결과는 남기지 않는다 | `key_name`, `tool` |
| ext.chzzk_chat | `chat_worker_offline` | WARNING | `채팅 수집기 응답 없음 판정` | 응답 없음으로 처음 본 순간 한 번 | `status_age`, `status_problem`, `worker_state`, `notify_result` |
| ext.chzzk_chat | `chat_worker_online` | INFO | `채팅 수집기 응답 복구` | — | `offline_seconds`, `status_age` |
| ext.chzzk_chat | `chat_control_error` | WARNING | `채팅 제어 오류: %s` | 예외 형식 이름(잘 되다가 처음 실패할 때 한 번) | — |
| ext.chzzk_chat | `chat_control_recovered` | INFO | `채팅 제어 회복` | — | — |
| ext.chzzk_chat | `chat_lookup_failing` | WARNING | `채팅 방송 상태 확인 실패 지속` | 새로 10분을 넘긴 채널 수(채널 이름·ID는 남기지 않는다) | `count`, `notify_result` |
| ext.chzzk_chat | `chat_lookup_recovered` | INFO | `채팅 방송 상태 확인 회복` | 풀린 채널 수 | `count` |
| hub.archive | `archive_deleted` | INFO | `아카이브 원본 삭제: %s %s %s` | 키 이름, 후보 번호, 플랫폼. 경로는 남기지 않는다 | `platform` |
| hub.archive | `archive_delete_unknown` | WARNING | `아카이브 삭제 대상 미확정: %s %s` 또는 `아카이브 삭제 결과 미확정: %s %s %s` | 키 이름, 후보 번호, 플랫폼(확인된 경우). 경로는 남기지 않는다 | `reason`, `platform` |
| hub.archive | `archive_config_invalid` | WARNING | `%s 값이 올바른 정수가 아닙니다; 기본값 %d 사용` 등 | 환경변수 이름과 기본값(설정값 원문은 남기지 않는다) | `option` |
| hub.archive | `archive_client_denied` | WARNING | `아카이브 비허용 주소 거부: %s` | 접속 주소 | `client` |
| hub.archive | `archive_client_seen` | INFO | `아카이브 키 새 클라이언트 주소: %s %s` | 키 이름, 접속 주소(키·주소 조합당 최초 1회) | `key_name`, `client` |
| hub.peers | `link_secret_file_mode` | WARNING | `연결 비밀 파일 권한이 넓습니다(0600 또는 0400 권장): %s` | 플랫폼 식별자(파일 경로와 비밀 값은 남기지 않는다) | `platform` |
| postproc.leftovers | `reencode_leftover_deleted` | INFO | `남은 후처리 결과 삭제 %s %s 1개` | 위치 종류(staging·inbox), 플랫폼(준비 폴더는 빈 글), 삭제 개수. 파일 이름은 남기지 않는다 | `reason`, `platform`, `count` |
| web | `api_key_request` | INFO | `접근 키 요청 %s %s → %s` | 방법, 경로의 꼴, 결과 코드 | `key_name`, `key_prefix`, `method`, `route`, `status` |
| web | `missing_records_cleaned` | INFO | `파일 없는 기록을 정리했다: 총 %d건(녹화 %d건, 합치기 %d건)` | 지운 전체·녹화·합치기 수 | `count` |
| store | `store_backup` | INFO | `저장소를 옮기기 전 사본을 남겼다` | — (사본은 같은 폴더의 `recorder.sqlite3.schema<옛 형식>.bak`, 권한 0600, 한 번만) | `from_version` |
| store | `store_migrated` | INFO | `저장소를 새 형식으로 옮겼다` | — | `from_version` |
| store | `store_migration_failed` | ERROR | `저장소를 새 형식으로 옮기지 못했다. 원래대로 두었다` | — (서버는 뜨지 않는다) | `from_version`, `reason` |
| store | `handoff_hook_failed` | WARNING | `후처리 인계 알림 훅 실행 실패: %s` | 마무리 저장은 완료됐으나 인계 알림 훅 호출 중 발생한 예외 형식 이름 | `reason` |
| replay.store | `store_backup`, `store_migrated`, `store_migration_failed` | INFO·INFO·ERROR | `다시보기 저장소를 옮기기 전 사본을 남겼다`, `다시보기 저장소를 새 형식으로 옮겼다`, `다시보기 저장소를 새 형식으로 옮기지 못했다. 원래대로 두었다` | — (사본은 `replay.sqlite3.schema1.bak`) | `db`, `from_version`(실패하면 `reason`도) |
| instance.state_link | `link_journal_unavailable` | ERROR | `제어 작업 기록을 사용할 수 없습니다: %s` | 작업 기록을 열거나 복구 결과를 저장할 수 없다. 녹화와 상태 보고를 계속하고 기록이 필요한 기능을 닫는다 | `reason` 예외 형식 이름 |
| instance.link_journal | `link_recovery_unknown` | WARNING | `제어 작업의 결과를 확인할 수 없습니다` | 복구 함수가 없거나 이전 세대 작업을 판정할 수 없어 재실행을 막았다. 번호·경로·본문·예외 문장을 싣지 않는다 | — |
| core.link_http | `link_control_refused` | WARNING | `제어 요청을 받지 않았습니다: %s (그사이 적지 않은 것 %d건)` | 양쪽 제어 입구에서 같은 까닭은 1분에 한 줄만 남긴다. 상태 보고에는 기존 `hub_state_refused`를 쓴다 | `reason`, `count` |
| core.link_http | `link_handler_failed` | ERROR | `제어 요청을 처리할 수 없습니다: %s` | 처리 함수나 답 생성 실패. 예외 문장·추적·본문 없이 500을 보낸다 | `reason` 예외 형식 이름 |
| instance.file_change | `file_change_unknown` | WARNING | `파일 변경의 결과를 확인할 수 없습니다: %s` | 파일을 바꾼 뒤 기록 반영이나 원본 삭제를 마치지 못했고 다시 판정해도 확인되지 않았다. 다시 실행하지 않는다. 번호·경로·본문·예외 문장을 싣지 않는다 | `reason` 예외 형식 이름 |
| instance.state_link | `link_config_invalid` | ERROR | `허브 접점 설정을 읽을 수 없습니다` | — | — |
| instance.state_link | `link_selection_read_failed` | WARNING | `저장한 허브 선택을 읽을 수 없습니다` | — | — |
| instance.state_link | `link_selection_pending` | WARNING | `허브 선택 적용을 미룹니다: %s` | 켜기·끄기 거부, 파일 입출력 오류(고지 동의는 허브가 지킨다). 같은 까닭은 적용될 때까지 한 번만 기록한다 | `reason` |
| instance.state_link | `link_exchange_failed` | WARNING | `허브 상태 보고를 마치지 못했습니다: %s` | 정해진 접점 오류 코드만 남긴다. 주소·서명·본문·예외 문장을 싣지 않는다. 머리글·환경변수 형태의 `X-VR-Link-Signature`·`LIVE_RECORDER_LINK_SECRET`·`LIVE_RECORDER_LINK_SECRET_FILE` 값은 가린다 | `reason` 같은 까닭이 이어지면 다시 적지 않고, 보고가 성공한 뒤 다시 실패하면 적는다 |
| instance.handoff | `handoff_send_failed` | WARNING | `허브로 후처리 인계를 보내지 못했습니다: %s` | 정해진 접점 오류 코드(`transport`·`http_reply`·`key_mismatch` 등)만 남긴다. 주소·서명·본문·예외 문장은 싣지 않는다 | `platform`, `reason` |
| instance.handoff | `handoff_rejected` | WARNING | `허브가 후처리 인계를 거부했습니다: %s` 또는 `허브로 보낼 수 없는 후처리 인계를 거부로 마감합니다: %s (%s)` | 허브가 `accepted=false`로 거절했거나 접점 형식에 실을 수 없어 거부로 마감한 인계 키와 사유 코드(다시 보내지 않는다) | `platform`, `reason` |
| web.hubgate | `hub_gate_refused` | WARNING | `허브의 서명이 없는 요청을 받지 않았습니다: %s (그사이 적지 않은 것 %d건)` | 정해진 까닭 코드(`headers`·`platform`·`signature`·`time`·`reused`·`boot`·`too_large`·`link_version`·`prefix` 등)와 건수만 남긴다. 주소·머리글·본문은 싣지 않는다. 같은 까닭은 1분에 한 줄만 적는다 | `reason` |
| web | `hub_gate_redirect` | ERROR | `허브에 물린 플랫폼이 넘김 응답을 냈습니다` | — (주소는 싣지 않는다) | — |
| hub.app | `hub_started` | INFO | `허브를 시작합니다(플랫폼 %s)` | 맡은 플랫폼 식별자(프로그램이 정한 값). 주소와 비밀은 싣지 않는다 | — |
| hub.app | `hub_settings_seed_imported` | INFO | `이전 도구가 남긴 허브 설정을 가져왔습니다` | — (값은 싣지 않는다) | — |
| hub.app | `hub_state_refused` | WARNING | `상태 보고를 받지 않았습니다: %s (그사이 적지 않은 것 %d건)` | 정해진 까닭 코드(`headers`·`platform`·`signature`·`time`·`reused`·`format`·`mismatch`·`range`·`too_long`)와 건수만 남긴다. 주소·머리글·본문은 싣지 않는다. 같은 까닭은 1분에 한 줄만 적는다 | `reason` |
| hub.filedesk | `hub_file_change_unsent` | WARNING | `파일 변경을 맡기지 못했습니다: %s` | 허브가 플랫폼에 파일 변경을 보내지 못했다. 까닭 코드(`not_reported`·`stale`·`link_version`·`unsupported`·`transport`)만 남기고 경로는 싣지 않는다 | `platform`, `reason` |
| hub.filedesk | `hub_file_change_unknown` | WARNING | `파일 변경의 결과를 받지 못했습니다` | 같은 번호로 다시 물어도 정한 시간 안에 결과를 알 수 없었다. 경로는 싣지 않는다 | `platform` |
| hub.webapp | `hub_platform_selected` | INFO | `플랫폼을 켰습니다: %s` | 허브에서 플랫폼을 켰다. 플랫폼 이름만 남긴다 | `platform` |
| hub.webapp | `hub_platform_unselected` | INFO | `플랫폼을 껐습니다: %s` | 허브에서 플랫폼을 껐다 | `platform` |
| hub.statelink | `hub_platform_restarted` | INFO | `플랫폼 인스턴스가 다시 떴습니다: %s` | 플랫폼 식별자 | `platform` |
| hub.handoffs | `hub_handoff_rejected` | WARNING | `후처리 인계를 거부했습니다: %s` | 키·세션·경로 검증에 어긋난 사유 코드(경로·값은 싣지 않는다) | `platform`, `reason` |
| hub.dotdirs | `hub_dotdir_held` | INFO | `점 폴더 정리를 미룹니다: %s %s` | 정해진 까닭 코드(`not_reported`·`lost`·`link_version`·`dot_dirs_incomplete`·`no_platforms`)와 그 플랫폼 식별자. 같은 까닭은 바뀔 때까지 한 번만 남긴다 | `reason`, `platform` |
| hub.dotdirs | `hub_dotdir_failed` | ERROR | `점 폴더 정리를 마치지 못했습니다: %s` | 예외 형식 이름. 예외 문장·경로는 싣지 않는다. 허브가 격리하거나 지운 항목은 `maintenance`의 `dotdir_*`로 남는다 | `reason` |
| hub.forward | `hub_forward_refused` | WARNING | `플랫폼이 허브의 요청을 받지 않았습니다: %s %s (그사이 적지 않은 것 %d건)` | 플랫폼 식별자와 정해진 까닭 코드(`headers`·`platform`·`signature`·`time`·`reused`·`boot`·`too_large`·`link_version`·`prefix` 등, 그 밖은 `other`)만 남긴다. 주소·머리글·본문은 싣지 않는다. 같은 플랫폼의 같은 까닭은 1분에 한 줄만 적는다 | `platform`, `reason` |
| hub.forward | `hub_forward_failed` | WARNING | `플랫폼으로 넘기지 못했습니다: %s %s (그사이 적지 않은 것 %d건)` | 플랫폼 식별자와 연결 오류의 종류 이름(`ConnectError`·`ReadTimeout`·`PoolTimeout` 등), 받는 쪽이 읽지 않아 끊은 `SendTimeout`만 남긴다. 주소·예외 문장은 싣지 않는다. 같은 플랫폼의 같은 종류는 1분에 한 줄만 적는다 | `platform`, `reason` |
| events | `event_listener_failed` | WARNING | `사건 처리 중 오류: %s` | 예외 형식 이름 | `event_name`, `extension` |
| events | `event_dropped` | WARNING | `사건 대기열이 가득 차 버렸다` | — | `event_name` |
| extensions | `extensions_migrated` | INFO | `이전 빌드의 설정을 확장 설정으로 옮겼다` | — (이전 빌드에서 올라와 저장소를 한 번 옮길 때. 켠 확장과 옮긴 키 수) | `from_version`, `extension`, `keys` |
| extensions | `extension_skipped` | WARNING | `필요한 확장이 꺼져 있어 켜지 않았다: %s` | 확장 이름 | `extension` |
| extensions | `extension_missing` | INFO | `이 설치본에 없는 확장이라 건너뛰었다: %s` | 확장 이름 | `extension` |
| extensions | `extension_stop_failed`, `extension_failed` | ERROR | `확장 종료 중 오류`, `확장 잠금 대상 조회 오류`·`확장 채널 정보 오류` 등 | — (`exc`) | `extension` |
| store | `filename_pattern_invalid` | WARNING | `저장된 파일명 패턴을 쓸 수 없어 기본 패턴을 쓴다` | — (저장된 값과 까닭은 화면의 설정에 보입니다) | — |
| ext.chzzk_log_ssalmuk | `watch_link` | INFO, WARNING 또는 ERROR | `작업기 연결 상태: %s`, 작업기 폴더·시청 저장소 경고 문장(열쇠마다 한 번) | 연결 상태 또는 경고 열쇠 | `status`, `reason` |
| ext.chzzk_log_ssalmuk | `watch_config` | INFO | `시청 설정을 저장했다`, `큐에 설정을 썼다`, `큐의 설정을 이어받았다`, `녹화 채널로 1순위를 다시 만들었다(%s개)`, `옛 시청 채널 %s개를 버리고 녹화 채널로 바꾼다` | 채널 수 | `result`, `source` |
| ext.chzzk_log_ssalmuk | `watch_rest` | INFO | `쉬기를 걸었다`, `쉬기를 풀었다`, `쉬기가 끝났다`, `작업기 상태의 쉬기를 이어받았다` | — | `result`, `source` |
| ext.chzzk_log_ssalmuk | `watch_cmd` | INFO | `명령을 보냈다`, `명령 결과를 받았다` | — | `kind`, `result` |
| ext.chzzk_log_ssalmuk | `watch_cookie` | INFO | `녹화기 치지직 로그인이 있다`·`바뀌었다`·`없어졌다`, `녹화기 로그인을 작업기로 넘겼다`, `작업기가 쿠키를 받았다`, `작업기가 받지 않은 쿠키를 지웠다`, `녹화기 로그인이 없어져 넘기던 쿠키를 거뒀다` | — (쿠키 값은 찍지 않는다) | `result` |
| ext.chzzk_log_ssalmuk | `watch_follow` | INFO 또는 WARNING | `팔로잉 %s개를 받았다`, `팔로잉을 받지 못했다(%s). 한 시간 뒤 다시 받는다` | 채널 수 또는 결과 코드(응답 본문·쿠키는 찍지 않는다) | `result` |
| ext.chzzk_log_ssalmuk | `watch_notify` | INFO | `시청 알림` | — | `kind`, `result` |
| ext.chzzk_log_ssalmuk | `watch_broken` | ERROR | `시청 확장을 시작하지 못했다: %s %s` | 단계, 예외 형식 이름 | `reason` |
| ext.chzzk_log_ssalmuk | `watch_store` | ERROR | `시청 저장소를 열 수 없다: %s` | 예외 형식 이름(저장소 파일이 깨져 확장이 저장소 없이 뜬 경우) | `reason` |

첫 설정 코드 자체는 로그 파일에 쓰지 않는다. 컨테이너 표준 오류(`docker logs`)에만 한 번 찍힌다. 그 출력은 묶음에 들어가지 않는다.

## 다시보기 작업 로그(`replay/job-logs.jsonl`)의 필드

| 필드 | 내용 | 더 가리기 |
|---|---|---|
| `job` | 작업 ID(무작위 32자리 16진수). 영상 번호·채널과 이어지지 않는다 | 남는다 |
| `at` | 기록 시각(UTC ISO 8601) | 남는다 |
| `level` | `info`·`warning`·`error` | 남는다 |
| `message` | 정해진 문장(예: `작업을 대기열에 등록했습니다.`, `일시정지했습니다(시간대 밖). 받은 부분(1.2 GiB)을 남겼습니다.`, `받아 둔 조각 N개(크기) 다음부터 이어받습니다.`, 유튜브 영상의 `영상 주소를 다시 받아 이어받습니다.`)과 정해진 오류 문장(등). 작업 종류(다시보기·클립·유튜브 영상)는 줄에 적지 않는다. 크기·횟수·시도 번호 같은 숫자가 들어 있다 | 늘 가리는 것과 더 가리기의 바꾸기(아래)를 문장에 건다. 정해진 문장에는 원래 식별 정보가 없다 |


## 채팅 작업기의 사건 기록(`ext/chzzk_chat/worker.jsonl`)의 필드

채팅 작업기는 녹화기와 다른 프로세스라 자기 기록을 따로 씁니다. 녹화기는 아래에 있는 사건과 필드만 꼴을 검사해 옮기고, 모르는 줄은 버린 뒤 수를 진단 요약의 `workerLogSkipped`에 적습니다.

| 필드 | 내용 | 더 가리기 |
|---|---|---|
| `ts` | 기록 시각(UTC ISO 8601) | 남는다 |
| `event` | 사건 이름(아래 표) | 남는다 |
| `run` | 작업기를 띄울 때마다 바뀌는 무작위 8자리 | 남는다 |
| `channel_id`, `live_id` | 채널 ID, 방송 번호 | 대신 이름으로 바꾼다 |
| `phase` | 이어지는 일의 `start`(처음)·`ongoing`(10분마다)·`end`(끝), 10분 합계는 `sum` | 남는다 |
| `seconds`, `count`, `skipped` | 이어진 초, 그동안의 횟수, 같은 사건이 10분에 12줄을 넘어 적지 않은 수 | 남는다 |
| `state`, `reason`, `stage` | 정해진 상태·까닭·단계 코드 | 남는다 |
| `error` | 예외 형식 이름(모르는 꼴이면 `other`). 예외 문장은 남기지 않는다 | 남는다 |
| `held` | 설정을 못 읽을 때 앞 설정으로 계속 받는지(참·거짓) | 남는다 |
| `wait`, `files`, `links`, `failed`, `release` | 기다릴 초, 파일 수, 채널당 접속 수, 쓰기 실패 수, 작업기 판 | 남는다 |

| 사건 | 뜻 |
|---|---|
| `worker_start`, `worker_stop` | 작업기 시작·정상 종료. `worker_stop` 없이 `run`이 바뀌면 강제로 끝난 것이다 |
| `log_dropped` | 대기열이 차거나 쓰지 못해 버린 줄 수(`count`) |
| `chat_gap` | 받던 채널의 접속이 모두 끊긴 구간 |
| `channel_state` | 그 밖의 채널 상태 바뀜 |
| `link_dropped` | 이중 수신에서 접속 하나가 끊긴 횟수(10분 합계) |
| `session_failed`, `save_failed`, `lookup_failed` | 세션 실패, 채팅 저장 실패, 방송 재확인 실패 |
| `lookup_blocked` | 치지직이 요청을 제한해 조회를 멈춘 구간 |
| `broadcast_id_mismatch` | 녹화기가 알려 준 방송 번호와 조회 결과가 다름(`stage`: `first`·`retry`·`slow`, 풀리면 `clear`) |
| `room_changed`, `room_recheck` | 접속이 모두 끊긴 채널을 다시 확인해 채팅방이 바뀌었음, 같은 방이었음 |
| `title_changed` | 같은 방송의 제목이 바뀜(제목 글은 남기지 않는다) |
| `config_invalid`, `reconcile_failed`, `hold_expired`, `hints_expired` | 설정을 읽지 못함, 설정 반영 실패, 앞 설정으로 버티는 시간이 끝나 멈춤, 녹화기의 방송 힌트가 오래돼 버림 |
| `channel_crash`, `channel_restarted` | 채널 작업이 예외로 끝남, 다시 띄움 |
| `cookie_rejected`, `publish_failed` | 넘겨받은 쿠키를 쓸 수 없음, 상태 파일 쓰기 실패 |
| `index_errors`, `storage_failed`, `image_failed`, `cleanup_failed` | 색인하지 못한 파일, 저장 관리 실패, 이모티콘 그림 받기 실패, 기한 지난 자료 정리 실패 |
| `loop_stall`, `slow_cycle` | 작업기가 5초 넘게 멈춤, 한 바퀴가 10초를 넘음 |

## 가리기

### 늘 가리는 것(두 수준 모두)

모든 파일의 모든 글자에 겁니다.

| 대상 | 찾는 방법 | 바뀐 모양 | `masked`의 이름 |
|---|---|---|---|
| 알고 있는 비밀 값 | 저장한 쿠키 값(쿠키 파일은 줄마다의 값도), 텔레그램 봇 토큰과 chat_id, 첫 설정 코드(대시 있는 꼴과 없는 꼴), 지금 열린 웹 세션 토큰과 CSRF 토큰을 글자 그대로 찾습니다(6자 이상) | `[가림]` | `known_secret` |
| 머리글 값 | `Authorization`, `Proxy-Authorization`, `Cookie`, `Set-Cookie`, `X-CSRF-Token` 뒤의 값(줄 끝이나 따옴표까지) | `[가림]` | `header` |
| 접근 키 값 | `vr_` 뒤에 8자 이상 이어진 값(기록에 남기는 앞 8자 `vr_`+5자는 남긴다) | `vr_[가림]` | `api_key` |
| 쿠키·토큰 이름=값 | `NID_AUT`·`NID_SES` 등 `NID_` 이름, 유튜브 쿠키 이름(`SID`·`HSID`·`SSID`·`APISID`·`SAPISID`와 `__Secure-…` 꼴, `LOGIN_INFO`, `VISITOR_INFO1_LIVE`, `YSC`), `lr_session`, 이름에 SES·SESS·AUT·AUTH·TOKEN·SID·CSRF가 든 것의 `=값`·`: 값`·`"이름": "값"`(값이 8자 이상). `csrf`·`token`·`session`·`lr_session` 뒤에 빈칸을 두고 온 16자 이상의 값 | `[가림]` | `cookie` |
| 텔레그램 봇 토큰 꼴 | 숫자 6~12자리 `:` 영문·숫자 30자 이상(`/bot<토큰>/`처럼 글자 바로 뒤에 붙어 있어도) | `[가림]` | `telegram` |
| 주소 경로의 서명 조각 | 경로에 든 `hdntl=…`, `hdnts=…`, `__gda__=…`, `__bgda__=…`의 값. `~`로 이어진 서명 묶음 전체(`exp=…~acl=/live/*~hmac=…`처럼 `acl`에 `/`가 들어 있어도)를 가립니다 | `[가림]` | `query` |
| 쿠키 파일 줄의 값 | 쿠키 파일(Netscape 꼴) 한 줄의 마지막 칸(값). 저장한 쿠키 파일의 값 하나하나도 알고 있는 비밀로 가린다 | `[가림]` | `cookie` |
| 첫 설정 코드 꼴 | base32 대문자 4자를 대시로 6묶음 이상 이은 것, `설정 코드: 값` | `[가림]` | `setup_code` |
| 주소 질의의 서명·토큰 | 유튜브 재생 주소의 `expire`, `ei`, `ip`, `id`, `sparams`, `lsig`, `pot`, `n`, `mn`, `ms`, `mv`, `pl` 등(플랫폼 모듈의 `query_params`), `__gda__`, `hdnts`, `hdntl`, `token`, `access_token`, `auth`, `sig`, `signature`, `policy`, `key-pair-id`, `key`, `in_key`, `inkey`, `hmac`, `acl`, `exp`, `expires`, `session`, `sid`, `csrf`의 값 | `[가림]` | `query` |
| 유튜브 재생 주소 경로의 값 | `googlevideo.com` 아래 주소(다른 호스트라도 `/expire/…/sig/` 꼴이면 같습니다)의 `/expire/값/`, `/sig/값/`, `/ip/값/`, `/id/값/`, `/sq/값/` 같은 `/이름/값` 꼴(이름은 플랫폼 모듈의 `path_params`). 주소의 호스트와 꼴만 남습니다 | `/이름/[가림]` | `query` |
| 씨미 재생 주소와 재생목록 | `live-video.net` 아래 주소의 경로 값 전부(나눔과 끝의 `.m3u8`·`.mp4` 꼴만 남긴다), 글 속의 `USER-IP="…"` 값(재생목록 본문은 로그에 남기지 않는다). 재생 주소의 `token` 질의 값은 위 질의 규칙으로 가린다 | `[가림]` | `query` |
| 긴 토큰 꼴 | 영문과 숫자가 섞인 40자 이상의 `A-Za-z0-9_-` 덩어리(해시 값도 여기에 걸립니다) | `[가림]` | `token` |
| 접속한 쪽의 주소 | `client` 필드 전체, 글 속의 IPv4(포트 포함)와 IPv6 | `[주소]` | `address` |
| 관리자 사용자 이름 | 계정 파일의 사용자 이름(앞뒤가 글자가 아닌 곳) | `관리자` | `admin` |

치지직 주소, 호스트 이름, 채널 ID·이름, 제목, 파일 이름과 경로, 영상 번호, liveId는 기본 수준에서 그대로 남습니다.

### 더 가리기(선택, 기본 꺼짐)

위에 더해 다음을 바꿉니다.

| 대상 | 바뀐 모양 | `masked`의 이름 |
|---|---|---|
| 로그 줄의 `msg` | 뺍니다. `tmpl`이 있으면 남깁니다. 인자 없는 호출의 고정 문장은 `tmpl`로 남깁니다. 그 밖의 줄(수신기 출력, 값을 미리 채운 `disk_low`·`timemachine_fallback` 문장)은 시각·로거·이벤트·대신 이름만 남습니다 | `message` |
| 로그 줄의 `exc` | `exc_type`(예외 형식 이름)만 남깁니다 | `exception` |
| 채널 ID(`channel_id` 필드와 글 속의 32자리 16진수) | `채널-N` | `channel` |
| 채널 이름(녹화 채널과 다시보기 채널의 저장된 이름, 2자 이상) | 그 채널의 `채널-N` | `channel` |
| 알고 있는 제목(세션 기록과 다시보기 작업에 저장된 제목, 4자 이상) | `[제목]` | `title` |
| `live_id` 필드, 글 속의 `liveId=`·`live_id=` 뒤 숫자, 유튜브의 `v=`·`video_id=`·`live_id=` 뒤 11자 영상 ID(앞이 글자가 아닌 이름만) | `방송-N` | `live` |
| 글 속의 `/video/숫자`, `/clip/…`, `videoNo`·`video_no`·`영상 번호` 뒤 숫자 | `영상-N` | `video` |
| URL(`http://`, `https://`, `ws://`, `wss://`, `ftp://`) | `[주소]` 통째로 | `address` |
| 호스트 이름(점으로 이어진 이름) | `[주소]` | `address` |
| 파일 경로(`/`로 시작하는 경로)와 확장자가 있는 파일 이름 | `[파일].확장자`(확장자가 없으면 `[파일]`) | `file` |
| 위 필드 표에 없는 필드 | 뺍니다 | `unknown_field` |

대신 이름(`채널-N`, `방송-N`, `영상-N`)은 묶음 하나 안에서만 일관됩니다. 다른 때 만든 묶음끼리는 번호가 다를 수 있습니다. `manifest.json`의 `pseudonyms`에 몇 개를 만들었는지 적습니다.

### 더 가리기를 켜도 남는 것

- 시각: 로그 줄의 `ts`, 작업 로그의 `at`, 세션의 시작·끝 시각, 만든 시각. 방송 시각과 녹화 시간대가 드러납니다.
- 이벤트 이름, 문장 틀, 수준, 로거 이름.
- 세션 번호, 작업 ID, 수신 프로세스 번호(`pid`).
- 숫자: 파일 크기(`bytes`), 길이, 종료코드, 실패 횟수, 되감기 초, 조각 수, 주소 갱신 횟수.
- 화질·확장자(설정의 채널별 값), 수신 방식(`live`·`timemachine`), 종료 사유, 마무리 결과, 쿠키 확인 결과.
- 설정값 전체(`diagnostics/settings.json`): 확인 주기, 되감기, 최소 여유 공간, 파일명 패턴의 토큰 목록(글자는 빠짐), 파일 이름과 화면의 날짜·시각 모양(`filename_date_format`·`filename_time_format`·`display_date_format`·`display_time_format`. 목록에서 고른 모양 이름), 저장 경로는 개수·설정 여부만, 알림 켬·끔, 다시보기 시간대 규칙 등. `trusted_proxies` 같은 주소 값은 `[주소]`가 됩니다(이것은 기본 수준에서도 같습니다).
- 비밀 저장소 파일이 있는지 여부(`secrets`: 쿠키·텔레그램·계정·설정 코드 각각 참/거짓).
- 프로그램·Python·ffmpeg·ffprobe 버전, 운영체제 문자열(`platform.platform()`. 커널 버전 등), 디스크 전체·사용·여유 바이트.
- 채널 수와 다시보기 채널 수(대신 이름 개수로).

## `manifest.json`의 필드

| 필드 | 내용 |
|---|---|
| `created_at`, `created_at_seoul` | 만든 시각(UTC, Asia/Seoul) |
| `program` | `name`(VOD Recorder), `version` |
| `range` | `key`(`1`·`3`·`7`·`all`), `days`, `since`(이 시각 이후의 줄) |
| `level`, `level_label` | 고른 가리기 수준: `default`(기본) 또는 `strict`(더 가리기) |
| `files` | 파일마다 `lines`(jsonl 파일의 줄 수), `bytes`(압축 전 크기) |
| `masked` | 위 가리기 표의 이름별 건수 |
| `pseudonyms` | 만든 대신 이름 개수: `channels`, `videos`, `lives`(진단 요약의 채널은 두 수준 모두 대신 이름이라 기본 수준에서도 셉니다) |
| `unreadable_log_lines` | 로그 파일에서 JSON으로 읽지 못해 넣지 않은 줄 수 |
| `trimmed` | `applied`(뺐는지), `limit_bytes`(64 MiB), `dropped_lines`(파일별로 뺀 줄 수) |
| `not_included` | 넣지 않은 것 목록 |

## 진단 요약의 필드

| 파일 | 필드 |
|---|---|
| `diagnostics/summary.json` | `created_at`, `versions`(`live_recorder`, `python`, `platform`, `ffmpeg`, `ffprobe`), `disk`(`data`·`recordings`·`logs`마다 `total`·`used`·`free`. 플랫폼 역할은 자기 플랫폼 폴더, 허브는 자기 자료·로그 폴더와 녹화 폴더 전체를 잰다) |
| `diagnostics/settings.json` | 설정 키 전부(비밀 아님), `channels`(채널마다 `channel`(채널-N), `quality`, `extension`, `auto_record`, `video_codec`), `secrets`(`cookies`, `telegram`, `account`, `setup_code` 있는지) |
| `diagnostics/sessions.json` | 세션마다 `session`, `channel`(채널-N, 지운 채널은 그래도 번호), `started_at`, `ended_at`, `end_reason`, `exit_code`, `media_seconds`, `bytes`, `source`, `finalize_status`, `clean_exit`, `time_machine_active`, `refreshes` |
| `diagnostics/log_summary.json` | `lines_read`, `levels`(수준별 줄 수), `problems`(경고·오류 묶음마다 `level`, `logger`, `event`, `template`(수신기 줄은 비움), `exception`(형식 이름), `count`, `first`, `last`) |

## 보내기 전에 볼 것

1. `manifest.json`의 `level`이 원하는 수준인지 봅니다. 기본(`default`)이면 채널 이름·제목·파일 이름·서버 경로가 들어 있습니다.
2. 기간이 필요한 만큼인지 봅니다. 길수록 녹화 시간대가 더 많이 드러납니다.
3. `manifest.json`의 `masked`에 `known_secret`·`header`·`cookie`·`api_key`·`telegram`·`setup_code`·`query`가 0이 아니면 로그에 비밀이 섞여 있었다는 뜻입니다. 가려졌지만 원인(어느 줄인지)을 따로 확인합니다.
4. 더 가리기에서 `masked.unknown_field`가 0이 아니면 이 문서에 없는 필드가 있었습니다(그 필드는 뺐습니다). 문서와 `logmask.FIELDS`를 고칩니다.
5. `logs/live-recorder.jsonl`을 열어 보이면 곤란한 이름·제목·경로가 없는지 몇 줄 훑습니다. 특히 `msg`, `exc`, 수신기(`live_recorder.receiver`) 줄, `replay/job-logs.jsonl`의 `message`를 봅니다.
6. 시각·크기·설정값이 남는 것이 괜찮은지 판단합니다(위 "더 가리기를 켜도 남는 것").
