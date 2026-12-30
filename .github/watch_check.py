"""시청 작업기 배포 확인(docs/WATCH.md의 설치 명령 그대로). 저장소 폴더에서 실행합니다. 로그인·실제 시청은 하지 않습니다.

    python3 .github/watch_check.py [--skip-build]

확인하는 것: 이미지 빌드, 샌드박스 자체 점검, 권한, 프록시의 사설 주소·포트 거부, 프록시 없는 접속 불가,
확장이 꺼진 채로는 시청 설정·쿠키가 나가지 않음, 확장 켜기 → 작업기 연결 → 끄기.
"""

import http.cookiejar
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

COMPOSE = ["docker", "compose", "-f", "compose.yaml", "-f", "compose.watch.yaml"]
BASE = "http://127.0.0.1:8080"
CHZZK = "/p/chzzk"                              # 치지직 화면과 API는 허브의 이 주소 아래에 있다
UP = ("hub", "chzzk", "ssalmuk-proxy", "ssalmuk-worker")  # 시청에 필요한 것만 띄운다
NAME = "chzzk_log_ssalmuk"
bad = []


def run(cmd, check=True, **kw):
    r = subprocess.run(cmd, capture_output=True, text=True, **kw)
    if check and r.returncode:
        raise SystemExit(f"실패({r.returncode}): {' '.join(cmd)}\n{r.stdout[-3000:]}\n{r.stderr[-3000:]}")
    return r


def ok(name, cond, detail=""):
    print(("통과 " if cond else "실패 ") + name + (f" - {detail}" if detail != "" else ""), flush=True)
    if not cond:
        bad.append(name)


def wait(what, fn, seconds):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        got = fn()
        if got:
            return got
        time.sleep(1)
    print(f"시간 초과: {what}", flush=True)
    return None


def worker_py(code):
    return run([*COMPOSE, "exec", "-T", "ssalmuk-worker", "python", "-c", code]).stdout.strip()


PROXY_CODE = """
import json, socket
out = {}
def ask(line):
    try:
        s = socket.create_connection(("ssalmuk-proxy", 3128), 10)
        s.settimeout(20)
        s.sendall((line + " HTTP/1.1\\r\\nHost: x\\r\\n\\r\\n").encode())
        return int(s.recv(200).split()[1])
    except Exception as e:
        return type(e).__name__
for t in ["CONNECT 10.0.0.1:443", "CONNECT 192.168.1.1:443", "CONNECT 172.17.0.1:443", "CONNECT 127.0.0.1:443", "CONNECT [::1]:443",
          "CONNECT [::ffff:127.0.0.1]:443", "CONNECT [64:ff9b::a00:1]:443", "CONNECT [2002:a00:1::1]:443", "GET http://169.254.169.254/", "CONNECT localhost:443", "CONNECT chzzk.naver.com:22",
          "CONNECT chzzk.naver.com:80", "GET http://chzzk.naver.com:8443/", "CONNECT chzzk.naver.com:443"]:
    out[t] = ask(t)
def direct(h, p):
    try:
        socket.create_connection((h, p), 4).close()
        return "open"
    except Exception as e:
        return type(e).__name__
out["direct"] = {f"{h}:{p}": direct(h, p) for h, p in [("1.1.1.1", 443), ("172.17.0.1", 22), ("172.17.0.1", 80), ("hub", 8080), ("chzzk", 8080)]}
print(json.dumps(out))
"""


class Web:
    def __init__(self):
        self.jar = http.cookiejar.CookieJar()
        self.op = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPCookieProcessor(self.jar))
        self.csrf = ""

    def call(self, method, path, body=None):
        req = urllib.request.Request(BASE + path, method=method, data=None if body is None else json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json", "X-CSRF-Token": self.csrf})
        try:
            with self.op.open(req, timeout=15) as r:
                return r.status, json.loads(r.read() or b"null")
        except urllib.error.HTTPError as e:
            return e.code, None
        except OSError:
            return 0, None


def queue_files():
    return worker_py("import os; print(' '.join(sorted(os.listdir('/watchq'))))").split()


def main():
    names = ("hub", "chzzk", "youtube", "cime")
    # compose는 빌드할 때도 이 값을 찾는다
    if not os.path.exists(".env"):
        with open(os.open(".env", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
            f.writelines(f"LINK_SECRET_{n.upper()}={os.urandom(32).hex()}\n" for n in names[1:])
    if "--skip-build" not in sys.argv:
        run([*COMPOSE, "build", "--pull", "--build-arg", f"REFRESH={int(time.time())}", "ssalmuk-worker", "ssalmuk-proxy"])
    sudo = [] if os.getuid() == 0 else ["sudo"]
    for d in [f"vodrecorder/{kind}/{n}" for kind in ("data", "logs") for n in names] + [f"recordings/{n}" for n in names[1:]]:
        os.makedirs(d, exist_ok=True)
    for d in ("watchq", "watch-data"):
        os.makedirs(d, mode=0o700, exist_ok=True)
    run([*sudo, "chown", "-R", "10001:10001", "vodrecorder", "recordings", "watchq", "watch-data"])
    check = run([*COMPOSE, "run", "--rm", "--no-deps", "--entrypoint", "tini -- python -m ssalmuk_worker.selfcheck", "ssalmuk-worker"],
                check=False)
    try:
        doc = json.loads(check.stdout.strip().splitlines()[-1])
    except (IndexError, ValueError):
        raise SystemExit(f"자체 점검 출력이 없습니다\n{check.stdout[-2000:]}\n{check.stderr[-2000:]}")
    ok("자체 점검(샌드박스·권한·쓰기 경로·프록시 환경)", doc.get("pass") is True, f"{doc.get('fail')} {doc.get('sandbox')} {doc.get('chrome')}")

    run([*COMPOSE, "up", "-d", *UP])
    ids = {s: run([*COMPOSE, "ps", "-q", s]).stdout.strip() for s in UP}
    health = lambda: {s: run(["docker", "inspect", "-f", "{{.State.Health.Status}}", i]).stdout.strip() for s, i in ids.items()}  # noqa: E731
    wait("컨테이너 상태", lambda: set(health().values()) == {"healthy"}, 150)
    ok("컨테이너 넷 모두 healthy", set(health().values()) == {"healthy"}, health())
    caps = worker_py("print(' '.join(l.split()[1] for l in open('/proc/1/status') if l.startswith(('CapEff', 'CapBnd', 'NoNewPrivs'))))")
    ok("작업기 권한 0, no-new-privileges", caps == "0000000000000000 0000000000000000 1", caps)

    got = json.loads(worker_py(PROXY_CODE))
    direct = got.pop("direct")
    ok("프록시가 공개 주소 443은 허용", got.pop("CONNECT chzzk.naver.com:443") == 200)
    ok("프록시가 사설 주소·다른 포트를 거부", set(got.values()) == {403}, got)
    ok("프록시 없이는 아무 데도 닿지 않음", "open" not in direct.values(), direct)

    web = Web()
    wait("허브 응답", lambda: web.call("GET", "/api/mode")[0] == 200, 60)
    code = run([*COMPOSE, "exec", "-T", "hub", "python", "-m", "live_recorder", "account", "setup-code"]).stdout.split()[-1]
    pw = os.urandom(12).hex() + "Aa1!"
    st, _ = web.call("POST", "/api/setup", {"code": code, "username": "checker", "password": pw, "password_confirm": pw})
    ok("관리자 계정 만들기", st == 201, st)
    web.csrf = web.call("GET", "/api/session")[1]["csrf"]

    def chzzk_open():
        return web.call("GET", CHZZK + "/api/channels")[0] == 200

    # 플랫폼이 허브에 한 번 연결된 뒤에야 켤 수 있다
    turned = wait("치지직 켜기", lambda: web.call("POST", "/api/platforms/chzzk/enable", {"agree": True})[0] == 200, 60)
    ok("치지직 켜기", turned and wait("치지직 열림", chzzk_open, 60))
    rows = {e["name"]: e for e in web.call("GET", CHZZK + "/api/extensions")[1]["extensions"]}
    ok("시청 확장이 목록에 있고 꺼져 있음", NAME in rows and not rows[NAME].get("enabled") and not rows[NAME].get("active"), rows.get(NAME))
    before = queue_files()
    ok("꺼진 동안 설정·쿠키를 보내지 않음", not {"config.json", "cookie.inbox", "busy.json"} & set(before), before)
    ok("꺼진 동안 시청 API가 없음", web.call("GET", CHZZK + "/api/watch/state")[0] == 404)
    chrome = "import os; print(sum(b'chrome' in open(f'/proc/{p}/cmdline','rb').read().split(b'\\0')[0] for p in os.listdir('/proc') if p.isdigit()))"
    ok("꺼진 동안 Chrome이 돌지 않음", worker_py(chrome) == "0")

    enabled = [n for n, e in rows.items() if e.get("enabled")]
    for on in (True, False):
        st, _ = web.call("PUT", CHZZK + "/api/extensions", {"enabled": enabled + ([NAME] if on else [])})
        ok(f"확장 {'켜기' if on else '끄기'} 저장", st == 200, st)
        run([*COMPOSE, "restart", "chzzk"])
        wait("치지직 다시 뜸", chzzk_open, 90)
        if on:
            def linked():
                s, d = web.call("GET", CHZZK + "/api/watch/state")
                return d if s == 200 and d["link"]["state"] == "ok" and (d.get("config") or {}).get("applied_rev") else None
            d = wait("작업기 연결", linked, 60)
            ok("작업기와 연결되고 설정이 전달됨", d is not None, d and {"link": d["link"]["state"], "worker": d["worker"] and d["worker"].get("worker"),
                                                                        "state": (d.get("status") or {}).get("state")})
            ok("로그인이 없으면 시청하지 않음", worker_py(chrome) == "0")
        else:
            ok("끄면 시청 API가 없음", web.call("GET", CHZZK + "/api/watch/state")[0] == 404)
    if bad:
        print(run([*COMPOSE, "logs", "--no-color", "--tail", "60"]).stdout)
    run([*COMPOSE, "down"])
    print(f"실패 {len(bad)}건: {bad}" if bad else "모두 통과")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
