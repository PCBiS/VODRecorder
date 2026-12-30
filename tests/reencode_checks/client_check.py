"""녹화기 쪽 대기열 클라이언트 시험: 작업기가 쓴 파일을 믿지 않는지. tests/common/test_reencode.py가 부른다.
x264·x265가 든 FFmpeg가 필요하다(REENCODE_TEST_FFMPEG·REENCODE_TEST_FFPROBE).

python tests/reencode_checks/client_check.py <빈 폴더> [옛 확장 자료 폴더(읽기 전용)]
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

from live_recorder.postproc.client import Client, JobError, check_template
from reencode_worker import media
from reencode_worker.protocol import STAGING_NAME, ProtocolError, check_request, ensure_dirs, key, read_json, write_json

FF = os.environ.get("REENCODE_TEST_FFMPEG", "/opt/reencode/bin/ffmpeg")
FP = os.environ.get("REENCODE_TEST_FFPROBE", "/opt/reencode/bin/ffprobe")
BASE = Path(sys.argv[1])
OLD = Path(sys.argv[2]) if len(sys.argv) > 2 else None
REC, Q, DATA = BASE / "rec", BASE / "queue", BASE / "data"
STAGE = REC / STAGING_NAME
results: list[tuple[str, bool, str]] = []
logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")
log = logging.getLogger("t")


def check(name: str, ok: bool, info: str = "") -> None:
    results.append((name, ok, info))
    print(("통과 " if ok else "실패 ") + name + (f" — {info}" if info else ""), flush=True)


def enc(src: Path, dst: Path, codec: str) -> None:
    v = ["-c:v", "libx265", "-preset", "ultrafast", "-x265-params", "log-level=error"] if codec == "hevc" else ["-c:v", "libx264", "-preset", "ultrafast"]
    subprocess.run([FF, "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-i", str(src), *v, "-c:a", "copy", str(dst)], check=True)


CAPS = {"rows": [{"codec": "hevc", "codec_label": "HEVC", "method": "software", "method_label": "소프트웨어", "encoder": "libx265", "device": None,
                  "device_label": "CPU", "state": "ok", "detail": "", "default_rate": "crf",
                  "rates": [{"rate": "crf", "label": "CRF", "ok": True, "detail": ""}]}],
        "devices": [], "cpu_count": 4, "ffmpeg": FF, "checked_at": 1.0}
GOOD_VERIFY = {"checks": {"codec": True, "duration": True, "decode_errors": True, "frames": True, "quality": True}, "frames": 120,
               "source_frames": 120, "duration": 4.0, "source_duration": 4.0, "decode_error_lines": 0, "ssim": [0.9, 0.9, 0.9], "ssim_min": 0.5}


def worker_state(job: dict, seq: int, **kw) -> None:
    write_json(Q / "state" / f"{job['key']}.json", {"id": job["id"], "token": job["token"], "seq": seq, "progress": 1.0, "detail": "", **kw})


def hello(seq: int, **kw) -> None:
    write_json(Q / "worker" / "hello.json", {"seq": seq, "caps": CAPS, "custom_allowed": False, "stopped": False, "running": None, **kw})


async def main() -> None:
    for d in (REC / "ch", STAGE, DATA):
        d.mkdir(parents=True, exist_ok=True)
    ensure_dirs(Q)
    subprocess.run([FF, "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=30",
                    "-f", "lavfi", "-i", "sine", "-t", "4", "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", "-shortest",
                    str(REC / "ch" / "a.mp4")], check=True)
    for n in "bcdefgh":
        shutil.copy(REC / "ch" / "a.mp4", REC / "ch" / f"{n}.mp4")
    hevc = BASE / "hevc.mp4"
    enc(REC / "ch" / "a.mp4", hevc, "hevc")
    cfg = SimpleNamespace(record_root=str(REC), ffprobe=FP)

    # 옛 자료: low → continue, 토큰 없는 진행 중 작업 → failed
    (DATA / "config.json").write_text(json.dumps({"enabled": False, "codec": "hevc", "method": "software", "while_recording": "low"}))
    (DATA / "jobs.json").write_text(json.dumps([{"id": 7, "state": "running", "source": "x.mp4", "output": "x.re-hevc.mp4"},
                                                {"id": 8, "state": "done", "source": "y.mp4", "output": "y.re-hevc.mp4"}]))
    c = Client(cfg, DATA, log, Q)
    check("옛 설정 low → continue", c.config["while_recording"] == "continue", c.config["while_recording"])
    check("옛 진행 중 작업 → failed, 끝난 작업은 그대로", [j["state"] for j in c.jobs] == ["failed", "done"] and c._next_id == 9,
          str([(j["id"], j["state"]) for j in c.jobs]))
    if OLD is not None and (OLD / "jobs.json").exists():
        d2 = BASE / "old"
        shutil.copytree(OLD, d2)
        c2 = Client(cfg, d2, log, Q)
        live = [j for j in c2.jobs if j["state"] not in ("done", "failed", "canceled")]
        check("옛 자료 읽기", not live and c2.config["while_recording"] in ("pause", "continue"),
              f"작업 {len(c2.jobs)}개, 녹화 중 동작 {c2.config['while_recording']}")

    # 작업기 소식
    c.loop = asyncio.get_running_loop()
    check("작업기 없음 → absent", c.worker_status()["state"] == "absent")
    try:
        await c.set_config({"codec": "hevc", "method": "software", "quality": 26, "speed": "balanced"})
        check("능력 표 없이 설정 저장 거부", False)
    except JobError as e:
        check("능력 표 없이 설정 저장 거부", "인코더 목록" in str(e), str(e))
    hello(1)
    c._read_hello()
    check("hello → ok, 능력 표 저장", c.worker_status()["state"] == "ok" and c.caps and (DATA / "caps.json").exists())
    # 속도를 쓰는 방식인지는 녹화기가 붙인다. 작업기가 보낸 값(옛 작업기는 보내지 않는다)은 쓰지 않는다
    view = await c.capabilities()
    check("능력 표: 소프트웨어는 속도 있음", [r["speed_ok"] for r in view["rows"]] == [True], str(view["rows"]))
    saved_caps = c.caps
    c.caps = {**saved_caps, "rows": saved_caps["rows"] + [{**saved_caps["rows"][0], "method": "vaapi", "encoder": "hevc_vaapi", "speed_ok": True}]}
    view = await c.capabilities()
    check("능력 표: VAAPI는 속도 없음(작업기 값 무시)", [r["speed_ok"] for r in view["rows"]] == [True, False], str(view["rows"]))
    c.caps = saved_caps
    c._write_busy(); c._write_busy()
    b = read_json(Q / "control" / "busy.json")
    check("busy.json 순번 증가", b["seq"] == 2 and b["mode"] == "continue", str(b))
    # 정지
    st = c.stop()
    check("정지 요청 → requested", st["stop"] == "requested" and (Q / "control" / "stop.json").exists())
    hello(2, stopped=True, stop_ack=read_json(Q / "control" / "stop.json")["nonce"])
    c._read_hello()
    check("작업기 확인 → stopped", c.worker_status()["stop"] == "stopped")
    c.resume()
    check("다시 시작 → resuming, stop.json 없음", c.worker_status()["stop"] == "resuming" and not (Q / "control" / "stop.json").exists())
    hello(3)
    c._read_hello()
    # 사용자 일시정지: busy.json에 user_hold와 함께 busy=true·mode=pause(옛 작업기도 멈추게), 다시 떠도 유지, 풀면 원래대로
    st = c.pause()
    b = read_json(Q / "control" / "busy.json")
    check("일시정지: busy.json user_hold·busy·pause", b["user_hold"] is True and b["busy"] is True and b["mode"] == "pause" and st["user_paused"] is True, str(b))
    check("일시정지: 녹화 중 판단(busy())은 그대로", c.busy() is False)
    c_again = Client(cfg, DATA, log, Q)
    check("일시정지: 녹화기가 다시 떠도 유지", c_again.user_paused is True)
    c.unpause()
    b = read_json(Q / "control" / "busy.json")
    check("이어서 하기: busy.json 원래대로", b["user_hold"] is False and b["busy"] is False and b["mode"] == "continue", str(b))
    check("이어서 하기: 다시 떠도 풀림", Client(cfg, DATA, log, Q).user_paused is False)
    try:
        Client(cfg, DATA, log, None, "없음").pause()
        check("작업기 설정 없으면 일시정지 거부", False)
    except JobError:
        check("작업기 설정 없으면 일시정지 거부", True)
    # 깨진 hello: 이전 값을 유지하고 죽지 않는다
    (Q / "worker" / "hello.json").write_text("{not json")
    c._read_hello()
    check("깨진 hello 무시", c.worker_status()["state"] == "ok")
    hello(4)
    c._read_hello()

    async def job(name: str, **body) -> dict:
        return await c.create({"path": f"ch/{name}.mp4", **body})

    # 0) 저장소에만 녹화가 보이는 때: 요청을 쓰기 전에 busy.json이 먼저 녹화 중이어야 한다(작업기가 먼저 시작하지 않게)
    c.activity = lambda: {"recording": 1, "finalizing": 0}
    jb = await job("h")
    b = read_json(Q / "control" / "busy.json")
    check("요청 전에 busy.json 갱신(저장소 녹화)", b["busy"] is True, str(b))
    c.cancel(jb["id"])
    worker_state(jb, 1, state="canceled", detail="시작 전에 취소했습니다")
    await c._poll()
    check("작업기의 취소 상태 → canceled", jb["state"] == "canceled", jb["state"])
    c.activity, c._store_busy = None, {"recording": 0, "finalizing": 0}
    c._write_busy()

    # 1) 토큰이 다른 상태 파일은 받지 않는다
    j = await job("a")
    write_json(Q / "state" / f"{j['key']}.json", {"id": j["id"], "token": "0" * 32, "state": "done", "seq": 5})
    await c._poll()
    check("토큰이 다른 상태 무시", j["state"] == "queued")
    # 버전이 틀린·너무 큰 상태
    (Q / "state" / f"{j['key']}.json").write_text(json.dumps({"version": 2, "id": j["id"], "token": j["token"], "state": "done"}))
    await c._poll()
    (Q / "state" / f"{j['key']}.json").write_text('{"x":"' + "y" * 600_000 + '"}')
    await c._poll()
    check("버전이 틀린·너무 큰 상태 무시", j["state"] == "queued")
    # 상태 파일 자리의 심볼릭 링크
    (Q / "state" / f"{j['key']}.json").unlink()
    os.symlink("/etc/passwd", Q / "state" / f"{j['key']}.json")
    await c._poll()
    check("심볼릭 링크 상태 무시", j["state"] == "queued")
    (Q / "state" / f"{j['key']}.json").unlink()
    # 표시 글자의 제어 문자·길이
    worker_state(j, 1, state="running", detail="<img src=x onerror=alert(1)>\x1b[31m" + "z" * 1000)
    await c._poll()
    check("상태 글자: 제어 문자 제거·길이 제한", "\x1b" not in j["detail"] and len(j["detail"]) <= 400, repr(j["detail"][:50]))

    # 2) 결과가 심볼릭 링크 → 실패, 원본 그대로
    os.symlink(REC / "ch" / "a.mp4", STAGE / f"{j['key']}.mp4")
    worker_state(j, 2, state="done", verify=GOOD_VERIFY)
    await c._poll()
    check("결과가 심볼릭 링크 → failed", j["state"] == "failed" and (REC / "ch" / "a.mp4").is_file() and not (REC / "ch" / "a.re-hevc.mp4").exists(),
          j["detail"])
    check("끝난 작업의 작업 폴더 파일 정리", not [p for d in ("requests", "state", "cancel") for p in (Q / d).iterdir()] and not list(STAGE.iterdir()),
          str([p.name for d in ("requests", "state", "cancel") for p in (Q / d).iterdir()] + [p.name for p in STAGE.iterdir()]))

    # 3) 결과가 원본의 하드 링크 → 실패, 원본 그대로
    j = await job("b", keep_original=False)
    os.link(REC / "ch" / "b.mp4", STAGE / f"{j['key']}.mp4")
    worker_state(j, 1, state="done", verify=GOOD_VERIFY)
    await c._poll()
    check("결과가 하드 링크 → failed, 원본 그대로", j["state"] == "failed" and (REC / "ch" / "b.mp4").is_file(), j["detail"])

    # 4) 작업기는 다 통과라지만 코덱이 다름(H.264) → 녹화기가 다시 봐서 실패, 원본 삭제 안 함
    j = await job("c", keep_original=False)
    shutil.copy(REC / "ch" / "a.mp4", STAGE / f"{j['key']}.mp4")
    worker_state(j, 1, state="done", verify=GOOD_VERIFY)
    await c._poll()
    check("거짓 검증(코덱) → failed, .failed로, 원본 그대로", j["state"] == "failed" and (REC / "ch" / "c.mp4").is_file()
          and (REC / "ch" / "c.re-hevc.mp4.failed").is_file(), j["detail"])

    # 5) 정상 결과 + 원본 삭제
    j = await job("d", keep_original=False)
    shutil.copy(hevc, STAGE / f"{j['key']}.mp4")
    j["source_bytes"] = hevc.stat().st_size * 2  # 결과가 원본의 절반(기준 20%를 넘게 줄었음). 용량 기준은 6-1)에서 따로 본다
    worker_state(j, 1, state="done", verify=GOOD_VERIFY)
    await c._poll()
    check("정상 결과 + 원본 삭제 → 결과가 원본 이름을 이음", j["state"] == "done" and media.probe(FP, REC / "ch" / "d.mp4")["codec"] == "hevc"
          and not (REC / "ch" / "d.re-hevc.mp4").exists() and j["output"] == "ch/d.mp4" and "원본 이름" in j["detail"], j["detail"])

    # 6) 검사 하나를 못 했으면 원본을 남긴다
    j = await job("e", keep_original=False)
    shutil.copy(hevc, STAGE / f"{j['key']}.mp4")
    worker_state(j, 1, state="done", verify={**GOOD_VERIFY, "checks": {**GOOD_VERIFY["checks"], "quality": None}})
    await c._poll()
    check("확인 못 한 검사 → 원본 남김, 결과는 규칙 이름", j["state"] == "done" and media.probe(FP, REC / "ch" / "e.mp4")["codec"] == "h264"
          and (REC / "ch" / "e.re-hevc.mp4").is_file() and j["output"] == "ch/e.re-hevc.mp4", j["detail"])

    # 6-1) 결과가 기준(기본 20%)만큼 줄지 않았으면 원본 지우기를 켜도 아무것도 지우지 않고 로그에 경고한다
    check("기본 최소 절감률 20%, 작업에 기록", c.config["min_saving"] == 20 and j["min_saving"] == 20, str(j.get("min_saving")))
    warns = []

    class Grab(logging.Handler):
        def emit(self, record):
            warns.append(record.getMessage())

    grab = Grab(level=logging.WARNING)
    log.addHandler(grab)
    for n_ in ("s1", "s2", "s3"):
        shutil.copy(REC / "ch" / "a.mp4", REC / "ch" / f"{n_}.mp4")
    j = await job("s1", keep_original=False)
    shutil.copy(hevc, STAGE / f"{j['key']}.mp4")
    j["source_bytes"] = hevc.stat().st_size // 2  # 결과가 원본보다 크다
    worker_state(j, 1, state="done", verify=GOOD_VERIFY)
    await c._poll()
    check("기준 미달 + 원본 삭제 설정 → 원본·결과 모두 남김, 경고 로그", j["state"] == "done" and (REC / "ch" / "s1.mp4").is_file()
          and (REC / "ch" / "s1.re-hevc.mp4").is_file() and j["output"] == "ch/s1.re-hevc.mp4" and "원본보다" in j["detail"]
          and j["saving_pct"] < 0 and any("기준만큼 줄지 않았다" in w and "s1.re-hevc.mp4" in w for w in warns), j["detail"])
    j = await job("s2")
    shutil.copy(hevc, STAGE / f"{j['key']}.mp4")
    j["source_bytes"] = int(hevc.stat().st_size / 0.9)  # 10%만 줄었다
    worker_state(j, 1, state="done", verify=GOOD_VERIFY)
    await c._poll()
    check("기준 미달 + 원본 남김 → 상태 글과 로그에 경고", j["state"] == "done" and (REC / "ch" / "s2.mp4").is_file()
          and "10.0%만 줄었습니다" in j["detail"] and len([w for w in warns if "s2.re-hevc.mp4" in w]) == 1, j["detail"])
    j = await job("s3", keep_original=False)
    j["min_saving"] = 0  # 0이면 보지 않는다
    shutil.copy(hevc, STAGE / f"{j['key']}.mp4")
    j["source_bytes"] = hevc.stat().st_size // 2
    worker_state(j, 1, state="done", verify=GOOD_VERIFY)
    await c._poll()
    check("최소 절감률 0 → 용량을 보지 않고 원본 삭제", j["state"] == "done" and not (REC / "ch" / "s3.re-hevc.mp4").exists()
          and j["output"] == "ch/s3.mp4" and not [w for w in warns if "s3" in w], j["detail"])
    log.removeHandler(grab)

    # 7) 결과 이름이 이미 있으면 덮어쓰지 않는다(작업을 넣은 뒤에 생긴 경우)
    j = await job("f")
    (REC / "ch" / "f.re-hevc.mp4").write_bytes(b"keep")
    shutil.copy(hevc, STAGE / f"{j['key']}.mp4")
    worker_state(j, 1, state="done", verify=GOOD_VERIFY)
    await c._poll()
    check("같은 이름 있으면 덮어쓰지 않음", j["state"] == "failed" and (REC / "ch" / "f.re-hevc.mp4").read_bytes() == b"keep", j["detail"])

    # 8) 취소 표시, 실패 결과는 .failed로
    j = await job("g")
    c.cancel(j["id"])
    check("취소 표시 파일", (Q / "cancel" / j["key"]).is_file())
    shutil.copy(hevc, STAGE / f"{j['key']}.failed.mp4")
    worker_state(j, 1, state="failed", detail="인코딩 실패")
    await c._poll()
    check("작업기 실패 결과 → .failed로 옮김", j["state"] == "failed" and (REC / "ch" / "g.re-hevc.mp4.failed").is_file(), j["detail"])

    # 9) 원본 경로 검사(녹화기 쪽)
    for bad in ("../x.mp4", f"{STAGING_NAME}/a.mp4", "/etc/passwd"):
        try:
            await c.create({"path": bad})
            check(f"원본 거부: {bad}", False)
        except JobError as e:
            check(f"원본 거부: {bad}", True, str(e)[:60])
    os.symlink(REC / "ch" / "h.mp4", REC / "ch" / "l.mp4")
    try:
        await c.create({"path": "ch/l.mp4"})
        check("원본 거부: 심볼릭 링크", False)
    except JobError:
        check("원본 거부: 심볼릭 링크", True)
    names = [s["path"] for s in c.sources()]
    check("원본 목록에 staging·심볼릭 링크 없음", all(STAGING_NAME not in n and not n.endswith(("l.mp4",)) for n in names), str(names))

    # 10) 자동 경로: 마무리 끝(사건 스레드) → 저장된 설정으로 작업을 넣는다
    for n in ("auto1", "auto2", "auto3", "auto4"):
        shutil.copy(REC / "ch" / "h.mp4", REC / "ch" / f"{n}.mp4")
    (REC / "ch" / "notes.txt").write_text("x")
    c.config.update(enabled=True, codec="hevc", method="software", device=None, speed="fast", quality=30, rate="crf", custom_enabled=False)

    async def fire(path: str) -> list:
        before = len(c.jobs)
        await asyncio.to_thread(c.finalized, path)  # 사건 스레드에서 부르는 것과 같다
        await asyncio.sleep(1.5)
        return c.jobs[before:]

    new = await fire(str(REC / "ch" / "auto1.mp4"))
    check("자동: 마무리 끝 → 작업", len(new) == 1 and new[0]["auto"] is True and new[0]["codec"] == "hevc" and new[0]["encoder"] == "libx265",
          str([(j["source"], j["auto"]) for j in new]))
    saved_caps, c.caps = c.caps, None
    new = await fire(str(REC / "ch" / "auto2.mp4"))
    check("자동: 작업기 능력 표가 없어도 저장된 설정으로 넣음", len(new) == 1 and new[0]["encoder"] == "?", str([j.get("encoder") for j in new]))
    c.caps = saved_caps
    for name, path in (("없는 파일", str(REC / "ch" / "nothing.mp4")), ("영상이 아닌 파일", str(REC / "ch" / "notes.txt")),
                       ("녹화 폴더 밖", "/etc/hosts"), ("staging 안", str(STAGE / "x.mp4"))):
        new = await fire(path)
        check(f"자동: 무시({name})", not new, str(len(new)))
    c.config["enabled"] = False
    new = await fire(str(REC / "ch" / "auto3.mp4"))
    check("자동: 꺼져 있으면 넣지 않음", not new)
    # 직접 인자 자동: 녹화기 허용 + 작업기 불허 → 넣지 않고 경고, 작업기 허용 → 직접 인자 작업
    c.config.update(enabled=True, custom_enabled=True, custom_args="-i {input} -c:v libx264 -preset veryfast -crf 30 -c:a copy {output}")
    os.environ["REENCODE_ALLOW_CUSTOM"] = "1"
    hello(20, custom_allowed=False)
    c._read_hello()
    new = await fire(str(REC / "ch" / "auto3.mp4"))
    check("자동 직접 인자: 작업기가 불허하면 넣지 않음", not new)
    hello(21, custom_allowed=True)
    c._read_hello()
    new = await fire(str(REC / "ch" / "auto4.mp4"))
    req = read_json(Q / "requests" / f"{new[0]['key']}.json") if new else {}
    check("자동 직접 인자: 둘 다 허용하면 직접 인자 작업", len(new) == 1 and new[0]["method"] == "custom" and req.get("kind") == "custom"
          and new[0]["expected_codec"] == "h264", str([(j["method"], j.get("expected_codec")) for j in new]))
    # 이번만 적은 직접 인자(다른 설정으로 후처리 창): 요청에 그 인자, 저장한 인자는 그대로, 틀리거나 빈 인자는 거부
    for n in ("once1", "once2"):
        shutil.copy(REC / "ch" / "a.mp4", REC / "ch" / f"{n}.mp4")
    saved_args = c.config["custom_args"]
    once_line = "-i {input} -c:v libx265 -preset ultrafast -crf 33 -c:a copy {output}"
    jo = await c.create({"path": "ch/once1.mp4", "custom": True, "custom_args": once_line})
    req = read_json(Q / "requests" / f"{jo['key']}.json")
    check("이번만 직접 인자: 요청에 그 인자, 저장한 인자 그대로", req.get("args") == once_line and jo["custom_args"] == once_line
          and jo["expected_codec"] == "hevc" and c.config["custom_args"] == saved_args, str(req.get("args")))
    for bad in ("", "   ", "-i {input} -f lavfi {output}", "x" * 4001, 5):
        try:
            await c.create({"path": "ch/once2.mp4", "custom": True, "custom_args": bad})
            check(f"이번만 직접 인자 거부: {str(bad)[:20]!r}", False)
        except JobError as e:
            check(f"이번만 직접 인자 거부: {str(bad)[:20]!r}", True, str(e)[:60])
    c.cancel(jo["id"])
    # 이번만 다른 설정: 비트레이트·품질 방식이 요청에 들어간다
    jg = await c.create({"path": "ch/once2.mp4", "codec": "hevc", "method": "software", "rate": "crf", "quality": 31, "speed": "fast", "bitrate": 4500})
    req = read_json(Q / "requests" / f"{jg['key']}.json")
    check("이번만 다른 설정: 요청에 품질·속도·비트레이트", req.get("quality") == 31 and req.get("speed") == "fast" and req.get("bitrate") == 4500
          and c.config["quality"] == 30, str(req))
    c.cancel(jg["id"])
    c.config.update(enabled=False, custom_enabled=False)

    # 11) 사건으로 녹화·마무리 중 알리기(저장소 없이)
    c.activity = None
    c.note_recording(("chzzk", "ch1", 5), True)
    await asyncio.sleep(0.2)
    b1 = read_json(Q / "control" / "busy.json")
    c.note_recording(("chzzk", "ch1", 5), False)
    c.note_finalizing(5, True)
    await asyncio.sleep(0.2)
    b2 = read_json(Q / "control" / "busy.json")
    c.note_finalizing(5, False)
    await asyncio.sleep(0.2)
    b3 = read_json(Q / "control" / "busy.json")
    check("사건: 녹화 시작 → busy, 마무리 중 → busy, 끝 → 아님", b1["busy"] and b2["busy"] and not b3["busy"], f"{b1['busy']} {b2['busy']} {b3['busy']}")

    # 12) 끝난 작업 정리(완료·취소는 keep_finished 뒤 목록에서 빼고 로그로만, 실패는 남김, 번호는 다시 쓰지 않음)
    d3 = BASE / "prune"
    d3.mkdir()
    now = time.time()
    rows = [{"id": 1, "state": "done", "source": "ch/p1.mp4", "output": "ch/p1.re-hevc.mp4", "created_at": now - 100, "ended_at": now - 60,
             "codec": "hevc", "method": "software", "encoder": "libx265", "verify": GOOD_VERIFY, "detail": "검증 통과"},
            {"id": 2, "state": "canceled", "source": "ch/p2.mp4", "output": "ch/p2.re-hevc.mp4", "created_at": now - 100, "ended_at": now - 60},
            {"id": 3, "state": "failed", "source": "ch/p3.mp4", "output": "ch/p3.re-hevc.mp4", "created_at": now - 9999, "ended_at": now - 9000},
            {"id": 4, "state": "done", "source": "ch/p4.mp4", "output": "ch/p4.re-hevc.mp4", "created_at": now - 10, "ended_at": now - 1},
            {"id": 5, "state": "done", "source": "ch/p5.mp4", "output": "ch/p5.re-hevc.mp4", "created_at": now - 9999},  # ended_at 없는 옛 줄
            {"id": 6, "state": "queued", "token": "t" * 32, "key": "6-" + "t" * 32, "source": "ch/p6.mp4", "output": "ch/p6.re-hevc.mp4",
             "created_at": now - 9999}]
    (d3 / "jobs.json").write_text(json.dumps(rows))
    lines: list[str] = []

    class Keep(logging.Handler):
        def emit(self, record):
            lines.append(record.getMessage())

    plog = logging.getLogger("t.prune")
    plog.setLevel(logging.INFO)
    plog.addHandler(Keep())
    plog.propagate = False
    c3 = Client(cfg, d3, plog, None, "", keep_finished=30)
    n = c3._prune(now)
    left = [j["id"] for j in c3.jobs]
    check("정리: 완료·취소(30초 지남)·끝난 때 없는 옛 완료를 빼고 실패·최근 완료·대기는 남김", n == 3 and left == [3, 4, 6], f"{n} {left}")
    gone_logs = [x for x in lines if "목록에서 뺐다" in x]
    check("정리: 빼는 작업마다 로그 한 줄(원본 → 결과, 상태, 검증)", len(gone_logs) == 3 and all("→" in x for x in gone_logs)
          and any("작업 1 [done]" in x and "ch/p1.mp4 → ch/p1.re-hevc.mp4" in x and "codec=통과" in x for x in gone_logs)
          and any("작업 2 [canceled]" in x for x in gone_logs), gone_logs[0][:160] if gone_logs else "")
    saved = json.loads((d3 / "jobs.json").read_text())
    check("정리: jobs.json은 목록 그대로(옛 판이 읽을 수 있음)", isinstance(saved, list) and [j["id"] for j in saved] == [3, 4, 6])
    c3._prune(now + 31)
    check("정리: 시간이 더 지나면 최근 완료도 뺌", [j["id"] for j in c3.jobs] == [3, 6], str([j["id"] for j in c3.jobs]))
    c4 = Client(cfg, d3, plog, None, "")
    check("정리 뒤 다시 떠도 번호를 다시 쓰지 않음", c4._next_id == 7, str(c4._next_id))
    (d3 / "jobs.json").write_text("[]")
    c5 = Client(cfg, d3, plog, None, "")
    check("목록이 비어도 저장한 다음 번호를 씀", c5._next_id == 7, str(c5._next_id))
    check("기본 보관 시간은 30분", c5.keep_finished == 30 * 60, str(c5.keep_finished))
    # 도는 중(_loop) 정리: 대기열이 있는 클라이언트를 잠깐 돌린다
    d4 = BASE / "prune-loop"
    d4.mkdir()
    (d4 / "jobs.json").write_text(json.dumps([{**rows[0], "ended_at": time.time() - 5}]))
    c6 = Client(cfg, d4, plog, Q, "", keep_finished=2)
    c6.start()
    await asyncio.sleep(2.5)
    await c6.stop_loop()
    check("도는 중에 정리됨", c6.jobs == [] and json.loads((d4 / "jobs.json").read_text()) == [], str(len(c6.jobs)))

    # 13. 직접 빼기(실패도 사용자가 원하면), 처리 중 원본 잠금, 파일 탭 덧붙임과 영상 읽기
    d5 = BASE / "remove"
    d5.mkdir()
    (d5 / "jobs.json").write_text(json.dumps(rows))
    lines.clear()
    c7 = Client(cfg, d5, plog, None, "")
    check("빼기: 실패한 작업도 직접 뺌", c7.remove(3) == 1 and 3 not in [j["id"] for j in c7.jobs]
          and any("직접 뺌" in x and "작업 3 [failed]" in x for x in lines), lines[-1][:120] if lines else "")
    for jid, status in ((6, 409), (99, 404)):
        try:
            c7.remove(jid)
            check(f"빼기: 작업 {jid} 거부({status})", False)
        except JobError as e:
            check(f"빼기: 작업 {jid} 거부({status})", e.status == status, f"{e.status} {e}")
    n = c7.remove(None, ["done", "canceled", "bogus"])
    check("빼기: 끝난 것만 한꺼번에(대기는 남김), jobs.json 저장", n == 4 and [j["id"] for j in c7.jobs] == [6]
          and [j["id"] for j in json.loads((d5 / "jobs.json").read_text())] == [6], f"{n} {[j['id'] for j in c7.jobs]}")
    check("빼기 뒤에도 번호를 다시 쓰지 않음", Client(cfg, d5, plog, None, "")._next_id == 7)
    locks = [str(x) for x in c7.lock_targets()]
    check("잠금: 끝나지 않은 작업의 원본", str(REC / "ch" / "p6.mp4") in locks and str(REC / "ch" / "p1.mp4") not in locks, str(locks[:3]))
    ann = REC / "ann"
    ann.mkdir()
    for n_ in ("v.mp4", "x.raw.mp4", "p6.mp4", "busy.ts"):
        shutil.copy(REC / "ch" / "a.mp4", ann / n_)
    shutil.copy(hevc, ann / "v.re-hevc.mp4")
    (ann / "r.re-hevc.mp4.failed").write_bytes(b"x")
    (ann / "note.txt").write_text("x")
    (ann / "link.mp4").symlink_to(ann / "v.mp4")
    c7.jobs.append({**rows[5], "id": 7, "source": "ann/busy.ts", "output": "ann/busy.re-hevc.mp4"})

    def entries(dir_: Path, rel: str) -> list[dict]:
        out = []
        for x in sorted(dir_.iterdir()):
            st = os.lstat(x)
            out.append({"name": x.name, "path": f"{rel}/{x.name}" if rel else x.name, "type": "dir" if x.is_dir() and not x.is_symlink() else "file",
                        "size": st.st_size, "mtime": st.st_mtime, "locked": x.name == "busy.ts", "symlink": x.is_symlink()})
        return out

    a = c7.annotate(str(REC), "ann", entries(ann, "ann"))
    check("덧붙임: 원본은 처리 가능, 결과 목록 없음", a["ann/v.mp4"]["kind"] == "video" and a["ann/v.mp4"]["ok"]
          and a["ann/v.mp4"]["src"] == "ann/v.mp4" and "outputs" not in a["ann/v.mp4"], str(a.get("ann/v.mp4")))
    check("덧붙임: 이름으로 결과를 가려내지 않음(.re- 파일도 영상, .failed는 없음)", a["ann/v.re-hevc.mp4"]["kind"] == "video"
          and a["ann/v.re-hevc.mp4"]["ok"] and "ann/r.re-hevc.mp4.failed" not in a, str(a.get("ann/v.re-hevc.mp4")))
    check("덧붙임: 마무리 전·링크·처리 중은 처리 불가(이유)", not a["ann/x.raw.mp4"]["ok"] and "마무리 전" in a["ann/x.raw.mp4"]["why"]
          and not a["ann/link.mp4"]["ok"] and not a["ann/busy.ts"]["ok"] and a["ann/busy.ts"].get("job") == 7, str(a["ann/busy.ts"]))
    check("덧붙임: 영상이 아닌 파일은 없음, 아직 안 읽은 영상 정보는 None", "ann/note.txt" not in a and a["ann/v.mp4"]["video"] is None)
    other = BASE / "other"
    other.mkdir()
    shutil.copy(REC / "ch" / "a.mp4", other / "o.mp4")
    b = c7.annotate(str(other), "", entries(other, ""))
    check("덧붙임: 녹화 폴더 밖은 처리 불가", b["o.mp4"]["src"] is None and not b["o.mp4"]["ok"] and "밖" in b["o.mp4"]["why"], str(b["o.mp4"]))
    got = await c7.probe(["ann/v.mp4", "ann/v.re-hevc.mp4", "../other/o.mp4", "ann/x.raw.mp4", "ann/link.mp4"])
    check("영상 읽기: 원본·.re- 파일은 읽고 밖·마무리 전·링크는 안 읽음", got["ann/v.mp4"]["codec"] == "h264" and got["ann/v.re-hevc.mp4"]["codec"] == "hevc"
          and got["../other/o.mp4"] is None and got["ann/x.raw.mp4"] is None and got["ann/link.mp4"] is None, json.dumps(got)[:200])
    a2 = c7.annotate(str(REC), "ann", entries(ann, "ann"))
    check("영상 읽기 뒤 덧붙임에 영상 정보", (a2["ann/v.mp4"]["video"] or {}).get("codec") == "h264")
    try:
        await c7.probe(["x"] * 41)
        check("영상 읽기: 한 번에 40개까지", False)
    except JobError:
        check("영상 읽기: 한 번에 40개까지", True)

    # 14. 결과 이름 규칙·파일 형식, 실패 표시는 같은 파일에만
    for t, good in (("{name}.re-{codec}", True), ("{name} ({codec})", True), ("[후처리] {name}", True), ("{name}", False), ("{codec}", False),
                    ("{name}/x", False), ("{name}\\x", False), ("{name}{foo}", False), ("{name}{", False), (".{name}", False),
                    ("{name}.raw.x", False), ("{name}\x01", False), ("x" * 101 + "{name}", False)):
        try:
            check_template(t)
            check(f"이름 규칙 {t[:20]!r} {'받음' if good else '거부'}", good)
        except JobError as e:
            check(f"이름 규칙 {t[:20]!r} {'받음' if good else '거부'}", not good, str(e)[:60])
    base_cfg = {"codec": "hevc", "method": "software", "quality": 26, "speed": "balanced", "rate": "crf"}
    hello(30)  # 형식을 알리지 않는 옛 작업기
    c._read_hello()
    try:
        await c.set_config({**base_cfg, "container": "mkv"})
        check("MKV: 옛 작업기면 저장 거부", False)
    except JobError as e:
        check("MKV: 옛 작업기면 저장 거부", "MKV" in str(e), str(e))
    try:
        await c.set_config({**base_cfg, "container": "avi"})
        check("형식: 모르는 값 거부", False)
    except JobError:
        check("형식: 모르는 값 거부", True)
    for bad in (-1, 91, "x"):
        try:
            await c.set_config({**base_cfg, "min_saving": bad})
            check(f"최소 절감률 {bad!r} 거부", False)
        except JobError as e:
            check(f"최소 절감률 {bad!r} 거부", "절감률" in str(e), str(e))
    hello(31, containers=["mp4", "mkv", "avi"])
    c._read_hello()
    check("hello 형식: 아는 것만", c.containers() == ["mp4", "mkv"], str(c.containers()))
    saved = await c.set_config({**base_cfg, "container": "mkv", "name_template": " {name} ({codec}) ", "keep_original": True})
    check("설정 저장: 형식·이름 규칙", saved["container"] == "mkv" and saved["name_template"] == "{name} ({codec})"
          and json.loads((DATA / "config.json").read_text())["name_template"] == "{name} ({codec})")
    for n_ in ("n1", "n2", "n3", "n4", "n5"):
        shutil.copy(REC / "ch" / "a.mp4", REC / "ch" / f"{n_}.mp4")
    j = await job("n1")
    req = read_json(Q / "requests" / f"{j['key']}.json")
    check("원본 둠: 규칙 이름 + MKV, 요청에 형식", j["output"] == "ch/n1 (hevc).mkv" and j["final_output"] is None and req["container"] == "mkv", j["output"])
    (REC / "ch" / "n2 (hevc).mkv").write_bytes(b"other")
    try:
        await job("n2")
        check("같은 이름 파일이 있으면 넣지 않음(덮어쓰지 않음)", False)
    except JobError as e:
        check("같은 이름 파일이 있으면 넣지 않음(덮어쓰지 않음)", "n2 (hevc).mkv" in str(e) and (REC / "ch" / "n2 (hevc).mkv").read_bytes() == b"other", str(e))
    j = await job("n3", container="mp4")
    check("이번만 형식 바꾸기(MP4)", j["output"] == "ch/n3 (hevc).mp4", j["output"])
    (REC / "ch" / "n4.mkv").write_bytes(b"other")
    try:
        await job("n4", keep_original=False)
        check("원본 삭제: 원본 이름(.mkv)이 이미 있으면 넣지 않음", False)
    except JobError as e:
        check("원본 삭제: 원본 이름(.mkv)이 이미 있으면 넣지 않음", "n4.mkv" in str(e), str(e))
    j = await job("n5", keep_original=False)
    mkv = BASE / "hevc.mkv"
    subprocess.run([FF, "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-i", str(hevc), "-c", "copy", "-f", "matroska", str(mkv)], check=True)
    shutil.copy(mkv, STAGE / f"{j['key']}.mp4")  # staging 이름은 형식과 관계없이 <키>.mp4
    j["source_bytes"] = mkv.stat().st_size * 2  # 충분히 줄었다(용량 기준은 6-1)
    worker_state(j, 1, state="done", verify=GOOD_VERIFY)
    await c._poll()
    check("원본 삭제 + MKV: 원본 지우고 n5.mkv, 규칙 이름은 남지 않음", j["state"] == "done" and not (REC / "ch" / "n5.mp4").exists()
          and media.probe(FP, REC / "ch" / "n5.mkv")["codec"] == "hevc" and not (REC / "ch" / "n5 (hevc).mkv").exists() and j["output"] == "ch/n5.mkv",
          j["detail"])
    for jj in [x for x in c.jobs if x["state"] not in ("done", "failed", "canceled")]:
        c.cancel(jj["id"])
        worker_state(jj, 9, state="canceled", detail="취소")
    await c._poll()
    # 실패 표시: 같은 이름이라도 크기가 다르면(다른 파일로 바꿔 넣음) 붙이지 않는다
    vsize = (ann / "v.mp4").stat().st_size
    c7.jobs.append({**rows[5], "id": 8, "state": "failed", "source": "ann/v.mp4", "output": "ann/v.re-hevc.mp4", "source_bytes": vsize})
    a3 = c7.annotate(str(REC), "ann", entries(ann, "ann"))
    check("실패 표시: 같은 파일이면 붙음", a3["ann/v.mp4"].get("failed") == 8, str(a3["ann/v.mp4"]))
    c7.jobs[-1]["source_bytes"] = vsize + 1
    a3 = c7.annotate(str(REC), "ann", entries(ann, "ann"))
    check("실패 표시: 크기가 다르면(바꿔 넣은 파일) 없음", "failed" not in a3["ann/v.mp4"], str(a3["ann/v.mp4"]))
    c7.jobs.append({**rows[5], "id": 9, "state": "done", "source": "ann/v.mp4", "output": "ann/v.re-hevc.mp4", "source_bytes": vsize + 1})
    c7.jobs[-2]["source_bytes"] = vsize
    a3 = c7.annotate(str(REC), "ann", entries(ann, "ann"))
    check("실패 표시: 그 뒤 작업이 끝났으면 없음", "failed" not in a3["ann/v.mp4"], str(a3["ann/v.mp4"]))
    shutil.copy(mkv, ann / "m.mkv")
    a3 = c7.annotate(str(REC), "ann", entries(ann, "ann"))
    got = await c7.probe(["ann/m.mkv"])
    check("MKV: 영상으로 보이되 원본으로는 받지 않음, 영상 정보는 읽음", a3["ann/m.mkv"]["kind"] == "video" and not a3["ann/m.mkv"]["ok"]
          and "MKV" in a3["ann/m.mkv"]["why"] and (got["ann/m.mkv"] or {}).get("codec") == "hevc", str(a3["ann/m.mkv"]))
    # 규약: 형식 없는 옛 요청은 MP4, 모르는 형식은 거부
    k_ = key(5, "a" * 32)
    check("규약: 형식 없는 요청 → mp4", check_request({"id": 5, "token": "a" * 32, "source": "ch/a.mp4", "kind": "custom", "args": "x"}, k_)["container"] == "mp4")
    try:
        check_request({"id": 5, "token": "a" * 32, "source": "ch/a.mp4", "kind": "custom", "args": "x", "container": "avi"}, k_)
        check("규약: 모르는 형식 거부", False)
    except ProtocolError:
        check("규약: 모르는 형식 거부", True)
    check("규약: .re- 이름도 원본으로 받음", check_request({"id": 5, "token": "a" * 32, "source": "ch/a.re-hevc.mp4", "kind": "custom", "args": "x"}, k_)["source"]
          == "ch/a.re-hevc.mp4")

    bad_n = sum(1 for _, ok, _ in results if not ok)
    print(f"== 녹화기 쪽 시험: {len(results) - bad_n}/{len(results)} 통과")
    sys.exit(1 if bad_n else 0)


asyncio.run(main())
