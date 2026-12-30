"""작업기 단독 시험(live_recorder 없이). tests/common/test_reencode.py가 부른다: python tests/reencode_checks/worker_check.py <빈 작업 폴더>
x264·x265가 든 FFmpeg가 필요하다(REENCODE_TEST_FFMPEG·REENCODE_TEST_FFPROBE).

녹화기 대신 이 스크립트가 busy.json을 쓰고 요청을 넣는다. 능력 표는 시험 인코딩 없이 소프트웨어 H.264·HEVC만 넣는다.
"""

from __future__ import annotations

import asyncio
import logging
import os
import secrets
import subprocess
import sys
import time
from pathlib import Path

from reencode_worker import caps as caps_mod
from reencode_worker import worker as worker_mod
from reencode_worker.protocol import STAGING_NAME, ensure_dirs, key, read_json, write_json

FF = os.environ.get("REENCODE_TEST_FFMPEG", "/opt/reencode/bin/ffmpeg")
FP = os.environ.get("REENCODE_TEST_FFPROBE", "/opt/reencode/bin/ffprobe")
BASE = Path(sys.argv[1])
Q, REC = BASE / "queue", BASE / "rec"
STAGE = REC / STAGING_NAME
results: list[tuple[str, bool, str]] = []
log = logging.getLogger("t")
logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")


def check(name: str, ok: bool, info: str = "") -> None:
    results.append((name, ok, info))
    print(("통과 " if ok else "실패 ") + name + (f" — {info}" if info else ""), flush=True)


def fake_discover(ffmpeg: str, mock: bool = False) -> dict:
    rows = []
    for codec in ("h264", "hevc"):
        rates = [{"rate": r, "label": caps_mod.RATE_LABELS[r], "ok": True, "detail": ""} for r in caps_mod.rate_modes(codec, "software")]
        rows.append({"codec": codec, "codec_label": caps_mod.CODECS[codec], "method": "software", "method_label": "소프트웨어",
                     "encoder": caps_mod.ENCODERS[(codec, "software")], "device": None, "device_label": "CPU", "state": "ok", "detail": "",
                     "default_rate": "crf", "rates": rates})
    return {"ffmpeg": ffmpeg, "cpu_count": os.cpu_count(), "devices": [], "rows": rows}


worker_mod.caps_mod.discover = fake_discover


def make(name: str, seconds: int, size: str) -> None:
    subprocess.run([FF, "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i", f"testsrc2=size={size}:rate=30",
                    "-f", "lavfi", "-i", "sine=frequency=440", "-t", str(seconds), "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac",
                    "-shortest", str(REC / name)], check=True)


class Recorder:
    """녹화기 흉내: busy.json 순번을 올린다."""

    def __init__(self) -> None:
        self.busy, self.mode, self.frozen, self.seq, self.hold = False, "pause", False, 0, False

    async def run(self) -> None:
        while True:
            if not self.frozen:
                self.seq += 1
                write_json(Q / "control" / "busy.json", {"busy": self.busy, "mode": self.mode, "user_hold": self.hold, "seq": self.seq, "at": time.time()})
            await asyncio.sleep(0.3)


NEXT = [1]


def submit(source: str, **req) -> str:
    job_id, token = NEXT[0], secrets.token_hex(16)
    NEXT[0] += 1
    k = key(job_id, token)
    body = {"id": job_id, "token": token, "source": source, "kind": "gui", "codec": "hevc", "method": "software", "device": None,
            "speed": "fast", "quality": 30, "rate": "crf", "bitrate": 6000, **req}
    write_json(Q / "requests" / f"{k}.json", body)
    return k


def state(k: str) -> dict:
    try:
        return read_json(Q / "state" / f"{k}.json") or {}
    except Exception:  # noqa: BLE001
        return {}


async def wait(k: str, pred, timeout: float = 120.0) -> dict:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        st = state(k)
        if st and pred(st):
            return st
        await asyncio.sleep(0.2)
    return state(k)


def hello() -> dict:
    return read_json(Q / "worker" / "hello.json") or {}


async def wait_hello(pred, timeout: float = 30.0) -> dict:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        h = hello()
        if h and pred(h):
            return h
        await asyncio.sleep(0.2)
    return hello()


def parts() -> list[str]:
    return sorted(p.name for p in STAGE.iterdir())


def clean(k: str) -> None:
    """녹화기가 끝난 작업을 치우는 것을 흉내."""
    for p in (Q / "requests" / f"{k}.json", Q / "state" / f"{k}.json", Q / "cancel" / k, STAGE / f"{k}.mp4", STAGE / f"{k}.failed.mp4"):
        p.unlink(missing_ok=True)


def start_worker(**kw) -> tuple[worker_mod.Worker, asyncio.Task]:
    w = worker_mod.Worker(Q, REC, FF, FP, log, stale=kw.pop("stale", 3.0), tick=0.2)
    return w, asyncio.create_task(w.run())


async def stop_worker(w, task) -> None:
    w.close()
    await asyncio.wait_for(task, 60)


async def main() -> None:
    REC.mkdir(parents=True)
    STAGE.mkdir()
    ensure_dirs(Q)
    make("short.mp4", 4, "320x240")
    make("long.mp4", 40, "1280x720")
    os.symlink(REC / "short.mp4", REC / "link.mp4")
    rec = Recorder()
    rtask = asyncio.create_task(rec.run())
    await asyncio.sleep(0.5)
    w, task = start_worker()
    h = await wait_hello(lambda h: h.get("caps") is not None and not h.get("discovering"))
    check("hello에 능력 표", bool(h.get("caps")) and h.get("custom_allowed") is False, f"custom_allowed={h.get('custom_allowed')}")

    # 1) 정상 작업
    k = submit("short.mp4")
    st = await wait(k, lambda s: s["state"] in ("done", "failed"))
    v = (st.get("verify") or {}).get("checks", {})
    check("정상 작업 완료·검증 모두 통과", st.get("state") == "done" and all(v.get(c) is True for c in ("codec", "duration", "decode_errors", "frames", "quality")),
          f"{st.get('state')} {st.get('detail')} {v}")
    check("결과는 staging/<키>.mp4", (STAGE / f"{k}.mp4").is_file() and not any(n.endswith(".part") for n in parts()), str(parts()))
    fmt = subprocess.run([FP, "-v", "error", "-show_entries", "format=format_name", "-of", "csv=p=0", str(STAGE / f"{k}.mp4")],
                         capture_output=True, text=True).stdout.strip().strip("\"")
    check("형식 없는 요청은 MP4", fmt.startswith("mov,mp4"), fmt)
    clean(k)
    # 1-1) MKV 결과, .re-가 든 이름도 원본으로 받는다(이름으로 결과를 가려내지 않음)
    check("hello에 만들 수 있는 형식", h.get("containers") == ["mp4", "mkv"], str(h.get("containers")))
    os.link(REC / "short.mp4", REC / "short.re-hevc.mp4")
    k = submit("short.re-hevc.mp4", container="mkv")
    st = await wait(k, lambda s: s["state"] in ("done", "failed"))
    fmt = subprocess.run([FP, "-v", "error", "-show_entries", "format=format_name", "-of", "csv=p=0", str(STAGE / f"{k}.mp4")],
                         capture_output=True, text=True).stdout.strip().strip("\"")
    v = (st.get("verify") or {}).get("checks", {})
    check("MKV 작업: 검증 모두 통과, 결과는 Matroska", st.get("state") == "done" and all(v.get(c) is True for c in v) and fmt.startswith("matroska")
          and "-f matroska" in st.get("command", "") and "movflags" not in st.get("command", ""), f"{st.get('state')} {fmt} {v} {st.get('detail')}")
    clean(k)

    # 2) 적대적 요청
    bad = {"상위 경로": submit("../etc/passwd"), "절대 경로": submit("/etc/passwd"), "심볼릭 링크": submit("link.mp4"),
           "숨김 폴더": submit(f"{STAGING_NAME}/x.mp4"), "모르는 형식": submit("short.mp4", container="avi"),
           "없는 조합": submit("short.mp4", method="vaapi", device="/dev/dri/renderD128"), "품질 범위 밖": submit("short.mp4", quality=99)}
    for name, k in bad.items():
        st = await wait(k, lambda s: s["state"] in ("done", "failed", "canceled"), 30)
        check(f"거부: {name}", st.get("state") == "failed", st.get("detail", "")[:100])
        clean(k)
    # 버전이 틀린 요청, 이름이 틀린 파일, 너무 큰 파일
    kv = key(NEXT[0], secrets.token_hex(16)); NEXT[0] += 1
    (Q / "requests" / f"{kv}.json").write_text('{"version": 99, "id": 1}')
    (Q / "requests" / "../../x.json".replace("/", "_")).write_text("{}")
    kb = key(NEXT[0], secrets.token_hex(16)); NEXT[0] += 1
    (Q / "requests" / f"{kb}.json").write_text('{"a":"' + "x" * 600_000 + '"}')
    for name, k in (("버전이 틀린 요청", kv), ("너무 큰 요청", kb)):
        st = await wait(k, lambda s: s["state"] == "failed", 15)
        check(f"거부: {name}", st.get("state") == "failed", st.get("detail", "")[:100])
        clean(k)
    # 직접 인자는 작업기가 허용하지 않으면 거부
    k = submit("short.mp4", kind="custom", args="-i {input} -c:v libx264 {output}")
    st = await wait(k, lambda s: s["state"] in ("done", "failed"), 30)
    check("거부: 작업기가 허용하지 않은 직접 인자", st.get("state") == "failed" and "REENCODE_WORKER_ALLOW_CUSTOM" in st.get("detail", ""), st.get("detail", "")[:120])
    clean(k)
    check("작업기가 적대적 요청 뒤에도 살아 있음", not task.done())

    # 3) 녹화 중 멈춤(pause)과 계속(continue)
    k = submit("long.mp4", speed="quality")
    await wait(k, lambda s: s["state"] == "running" and s.get("progress", 0) > 0.02, 60)
    rec.busy = True
    st = await wait(k, lambda s: s["state"] == "paused", 10)
    p1 = st.get("progress")
    await asyncio.sleep(3)
    p2 = state(k).get("progress")
    check("녹화 중(멈춤): 일시정지하고 진행하지 않음", st.get("state") == "paused" and p1 == p2, f"{st.get('detail')} {p1}→{p2}")
    rec.mode = "continue"
    st = await wait(k, lambda s: s["state"] == "running", 10)
    check("녹화 중(계속): 다시 진행", st.get("state") == "running", st.get("detail", ""))
    rec.busy, rec.mode = False, "pause"

    # 3-1) 사용자 일시정지(user_hold): 녹화 중이 아니어도 멈추고, 만들던 파일은 그대로, 풀면 멈춘 곳부터 잇는다
    await wait(k, lambda s: s.get("progress", 0) > 0.03, 60)
    rec.hold = True
    st = await wait(k, lambda s: s["state"] == "paused", 10)
    part = STAGE / f"{k}.mp4.part"
    p1, size1 = st.get("progress"), part.stat().st_size if part.is_file() else -1
    await asyncio.sleep(3)
    p2, size2 = state(k).get("progress"), part.stat().st_size if part.is_file() else -2
    check("사용자 일시정지: 멈추고 진행·파일 크기 그대로", st.get("state") == "paused" and p1 == p2 and size1 == size2 and size1 >= 0,
          f"{st.get('detail')} {p1}→{p2} {size1}→{size2}")
    check("사용자 일시정지: 까닭 글자", "일시정지" in st.get("detail", ""), st.get("detail", ""))
    rec.busy = True  # 멈춘 채로 녹화가 시작돼도 사용자 일시정지가 먼저
    await asyncio.sleep(1.5)
    check("사용자 일시정지 중 녹화 시작: 까닭은 일시정지", "일시정지" in state(k).get("detail", ""), state(k).get("detail", ""))
    rec.hold = False
    await asyncio.sleep(1.5)
    st = state(k)
    check("일시정지를 풀어도 녹화 중(멈춤)이면 계속 멈춤", st.get("state") == "paused" and "녹화" in st.get("detail", ""), st.get("detail", ""))
    rec.busy = False
    st = await wait(k, lambda s: s["state"] == "running" and s.get("progress", 0) > p1, 20)
    check("이어서 하기: 멈춘 곳부터 진행(처음부터가 아님)", st.get("state") == "running" and st.get("progress", 0) > p1 and not st.get("requeued"),
          f"{p1}→{st.get('progress')}")

    # 4) 녹화기 소식 없음: 일시정지만 하고 지우지 않음
    rec.frozen = True
    st = await wait(k, lambda s: s["state"] == "paused", 15)
    part = STAGE / f"{k}.mp4.part"
    check("녹화기 소식 없음: 일시정지", st.get("state") == "paused" and "소식" in st.get("detail", ""), st.get("detail", ""))
    check("녹화기 소식 없음: 만들던 파일 그대로", part.is_file(), str(parts()))
    rec.frozen = False
    st = await wait(k, lambda s: s["state"] == "running", 10)
    check("녹화기 소식이 돌아오면 다시 진행", st.get("state") == "running", st.get("detail", ""))

    # 5) 정지: 만들던 파일을 지우고 대기열 맨 앞으로, 새 작업 시작 안 함
    k2 = submit("short.mp4")
    nonce = secrets.token_hex(16)
    write_json(Q / "control" / "stop.json", {"nonce": nonce})
    st = await wait(k, lambda s: s["state"] == "queued", 20)
    h = await wait_hello(lambda h: h.get("stop_ack") == nonce and h.get("stopped"), 10)
    check("정지: 작업을 대기로 되돌림(처음부터)", st.get("state") == "queued" and st.get("requeued") is True, st.get("detail", ""))
    check("정지: 만들던 파일 지움", not part.exists(), str(parts()))
    check("정지: hello에 확인", h.get("stop_ack") == nonce and h.get("stopped") is True)
    await asyncio.sleep(2)
    check("정지 중: 새 작업 시작 안 함", state(k).get("state") == "queued" and state(k2).get("state") == "queued",
          f"{state(k).get('state')} {state(k2).get('state')}")

    # 6) 정지 요청이 남은 채로 작업기가 다시 뜨면 정지 상태
    await stop_worker(w, task)
    w, task = start_worker()
    h = await wait_hello(lambda h: h.get("seq", 0) >= 1 and h.get("caps") is not None, 30)
    await asyncio.sleep(1.5)
    check("다시 떠도 정지 상태 유지", h.get("stopped") is True and state(k).get("state") == "queued", f"stopped={h.get('stopped')}")

    # 7) 다시 시작: 정지로 돌려 놓은 작업이 먼저
    (Q / "control" / "stop.json").unlink()
    st = await wait(k, lambda s: s["state"] == "running", 20)
    check("다시 시작: 정지된 작업이 먼저 처음부터", st.get("state") == "running" and state(k2).get("state") == "queued",
          f"{st.get('state')} / k2 {state(k2).get('state')}")
    h = await wait_hello(lambda h: not h.get("stopped"), 10)
    check("다시 시작: hello의 정지 풀림", h.get("stopped") is False and h.get("stop_ack") is None)

    # 8) 취소: 만들던 파일 지움
    await wait(k, lambda s: s.get("progress", 0) > 0.02, 60)
    (Q / "cancel" / k).touch()
    st = await wait(k, lambda s: s["state"] == "canceled", 20)
    check("취소: canceled·파일 지움", st.get("state") == "canceled" and not (STAGE / f"{k}.mp4.part").exists(), f"{st.get('detail')} {parts()}")
    clean(k)
    st = await wait(k2, lambda s: s["state"] in ("done", "failed"), 60)
    check("취소 뒤 다음 작업 진행", st.get("state") == "done", st.get("detail", ""))
    clean(k2)

    # 9) 멈춘 채로 작업기 종료(SIGTERM 흉내): 멈춘 하위 프로세스도 끝내고 대기로 돌려 놓음
    k3 = submit("long.mp4", speed="quality")
    await wait(k3, lambda s: s["state"] == "running" and s.get("progress", 0) > 0.02, 60)
    rec.busy = True
    await wait(k3, lambda s: s["state"] == "paused", 10)
    t0 = time.monotonic()
    await stop_worker(w, task)
    st = state(k3)
    check("멈춘 채로 종료: 빨리 끝남", time.monotonic() - t0 < 15, f"{time.monotonic() - t0:.1f}s")
    check("멈춘 채로 종료: 대기로 되돌리고 파일 지움", st.get("state") == "queued" and st.get("requeued") is True
          and not (STAGE / f"{k3}.mp4.part").exists(), f"{st.get('state')} {parts()}")
    left = []
    for cmd in Path("/proc").glob("[0-9]*/cmdline"):
        try:
            argv0 = cmd.read_bytes().split(b"\0")[0].decode()
        except OSError:
            continue
        if argv0.endswith(("/ffmpeg", "/ffprobe")):
            left.append(argv0)
    check("멈춘 채로 종료: ffmpeg·ffprobe 프로세스 없음", not left and not w.procs, str(left))

    # 10) 다시 뜰 때 남은 .part 지움(강제 종료 흉내)
    (STAGE / f"{k3}.mp4.part").write_bytes(b"x")
    rec.busy = False
    w, task = start_worker()
    st = await wait(k3, lambda s: s["state"] == "running", 30)
    check("다시 뜰 때: 남은 파일 지우고 다시 시작", st.get("state") == "running", st.get("detail", ""))
    (Q / "cancel" / k3).touch()
    await wait(k3, lambda s: s["state"] == "canceled", 20)
    clean(k3)

    # 10-1) 사용자 일시정지 중에는 새 작업을 시작하지 않는다. 풀면 시작한다
    rec.hold = True
    await asyncio.sleep(1)
    k5 = submit("short.mp4")
    await asyncio.sleep(3)
    h = hello()
    check("일시정지 중: 새 작업 시작 안 함", state(k5).get("state") == "queued" and h.get("running") is None, f"{state(k5).get('state')} {h.get('running')}")
    rec.hold = False
    st = await wait(k5, lambda s: s["state"] in ("done", "failed"), 60)
    check("일시정지 풀면 기다리던 작업 진행", st.get("state") == "done", st.get("detail", ""))
    clean(k5)

    # 10-2) 일시정지한 채로 취소: 멈춘 프로세스도 끝내고 파일 지움
    k6 = submit("long.mp4", speed="quality")
    await wait(k6, lambda s: s["state"] == "running" and s.get("progress", 0) > 0.02, 60)
    rec.hold = True
    await wait(k6, lambda s: s["state"] == "paused", 10)
    (Q / "cancel" / k6).touch()
    st = await wait(k6, lambda s: s["state"] == "canceled", 20)
    check("일시정지 중 취소: canceled·파일 지움", st.get("state") == "canceled" and not (STAGE / f"{k6}.mp4.part").exists(), f"{st.get('detail')} {parts()}")
    clean(k6)
    rec.hold = False

    # 11) 다시 뜬 뒤 정상 작업
    k4 = submit("short.mp4")
    st = await wait(k4, lambda s: s["state"] in ("done", "failed"), 60)
    check("두 번째 정상 작업", st.get("state") == "done", st.get("detail", ""))
    clean(k4)

    await stop_worker(w, task)
    rtask.cancel()
    bad_n = sum(1 for _, ok, _ in results if not ok)
    print(f"== 작업기 시험: {len(results) - bad_n}/{len(results)} 통과")
    sys.exit(1 if bad_n else 0)


asyncio.run(main())
