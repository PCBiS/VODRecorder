#!/bin/sh
# squid 설정 검사(빌드 RUN과 수동 점검이 함께 쓴다). 끝 코드 0 통과, 1 실패.
#   sh parse_check.sh <squid.conf>
# squid -k parse는 ACL 겹침 경고에도 rc 0이다. 출력(stdout+stderr)을 받아 rc와 경고를 따로 본다.
# 허용하는 경고는 via off 때문에 나오는 'HTTP requires the use of Via' 하나뿐이다.
set -u
conf="${1:?설정 파일을 지정한다}"
log="$(mktemp)"
squid -k parse -f "$conf" >"$log" 2>&1
rc=$?
cat "$log"
bad=0
[ "$rc" -eq 0 ] || { echo "parse_check: squid -k parse rc=$rc" >&2; bad=1; }
if grep -Eq 'is a subnetwork of|is ignored|You should probably remove' "$log"; then
    echo "parse_check: ACL 겹침 경고" >&2
    bad=1
fi
if [ "$(grep -c 'WARNING' "$log")" != "$(grep -c 'WARNING: HTTP requires the use of Via' "$log")" ]; then
    echo "parse_check: 허용 밖 경고" >&2
    bad=1
fi
rm -f "$log"
[ "$bad" -eq 0 ] && echo "parse_check: 통과"
exit "$bad"
