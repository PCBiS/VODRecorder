"""이 서버에서 쓸 수 있는 인코더와 장치 찾기.

고정 목록을 보이지 않는다. FFmpeg에 들어 있는 인코더와 눈에 보이는 장치를 찾고, 조합마다 아주 짧은 시험 인코딩을 해서
통과한 것만 "쓸 수 있음"으로 낸다. 결과의 `state`:
    ok       시험 인코딩 통과
    failed   FFmpeg 목록에는 있지만 시험 인코딩 실패(장치가 없거나 드라이버가 없다)
    missing  FFmpeg에 그 인코더가 없다
    mock     화면을 보이려고 넣은 가짜 항목(실행할 수 없다)
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

CODECS = {"h264": "H.264", "hevc": "HEVC", "av1": "AV1"}
METHODS = {"software": "소프트웨어(CPU)", "vaapi": "VAAPI(인텔·AMD GPU)", "qsv": "Quick Sync(인텔)", "nvenc": "NVENC(엔비디아)",
           "amf": "AMF(AMD)"}
ENCODERS = {
    ("h264", "software"): "libx264", ("hevc", "software"): "libx265", ("av1", "software"): "libsvtav1",
    ("h264", "vaapi"): "h264_vaapi", ("hevc", "vaapi"): "hevc_vaapi", ("av1", "vaapi"): "av1_vaapi",
    ("h264", "qsv"): "h264_qsv", ("hevc", "qsv"): "hevc_qsv", ("av1", "qsv"): "av1_qsv",
    ("h264", "nvenc"): "h264_nvenc", ("hevc", "nvenc"): "hevc_nvenc", ("av1", "nvenc"): "av1_nvenc",
    ("h264", "amf"): "h264_amf", ("hevc", "amf"): "hevc_amf", ("av1", "amf"): "av1_amf",
}
VENDORS = {"0x8086": "Intel", "0x1002": "AMD", "0x10de": "NVIDIA", "0x1af4": "Virtio(가상 GPU)"}
TEST_INPUT = ["-f", "lavfi", "-i", "testsrc2=size=320x180:rate=30", "-frames:v", "30"]

# 품질을 정하는 방법(비트레이트 제어). 방식마다 쓸 수 있는 것과 기본값이 다르다
#   crf  품질 고정(x264·x265·SVT-AV1). 숫자가 낮을수록 좋고 파일이 크다
#   cq   품질 목표(NVENC의 VBR+CQ)        icq  품질 목표(인텔 VAAPI·Quick Sync)
#   cqp  양자화 값 고정(하드웨어)          vbr  목표 평균 비트레이트(상한 1.5배)   cbr  고정 비트레이트
RATE_LABELS = {"crf": "CRF(품질 고정)", "cq": "CQ(품질 목표)", "icq": "ICQ(품질 목표, 인텔)", "cqp": "CQP(양자화 값 고정)",
               "vbr": "VBR(평균 비트레이트)", "cbr": "CBR(고정 비트레이트)"}
RATE_MODES = {"software": ("crf", "vbr", "cbr"), "vaapi": ("cqp", "icq", "vbr", "cbr"), "qsv": ("icq", "cqp", "vbr", "cbr"),
              "nvenc": ("cq", "cqp", "vbr", "cbr"), "amf": ("cqp", "vbr", "cbr")}
BITRATE_MODES = ("vbr", "cbr")  # 이 둘은 품질 숫자 대신 비트레이트(kbps)를 쓴다
DEFAULT_BITRATE = 6000  # kbps
# 속도(fast·balanced·quality)를 인자로 넘기는 방식. VAAPI는 인코더에 속도 옵션이 없고(드라이버마다 뜻이 다른 공통 옵션뿐),
# AMF는 이 이미지의 FFmpeg에 들어 있지 않아 확인할 수 없다. 둘은 드라이버 기본값으로 인코딩한다
SPEED_METHODS = ("software", "qsv", "nvenc")


def speed_supported(method: str) -> bool:
    return method in SPEED_METHODS


def rate_modes(codec: str, method: str) -> tuple[str, ...]:
    modes = RATE_MODES[method]
    if (codec, method) == ("av1", "software"):  # SVT-AV1의 CBR은 저지연 모드에서만 된다
        modes = tuple(m for m in modes if m != "cbr")
    return modes


def default_rate(codec: str, method: str) -> str:
    return rate_modes(codec, method)[0]


def listed_encoders(ffmpeg: str) -> set[str]:
    try:
        out = subprocess.run([ffmpeg, "-hide_banner", "-encoders"], capture_output=True, text=True, timeout=20).stdout
    except (OSError, subprocess.SubprocessError):
        return set()
    names = set()
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0].startswith("V"):
            names.add(parts[1])
    return names


def render_devices() -> list[dict]:
    """`/dev/dri/renderD*`. VAAPI·QSV가 쓰는 장치다."""
    out = []
    for node in sorted(Path("/dev/dri").glob("renderD*")) if Path("/dev/dri").is_dir() else []:
        sys = Path("/sys/class/drm") / node.name / "device"
        vendor = _read(sys / "vendor")
        driver = os.path.basename(os.path.realpath(sys / "driver")) if (sys / "driver").exists() else ""
        out.append({"id": str(node), "kind": "render", "label": f"{node.name} · {VENDORS.get(vendor, vendor or '알 수 없음')}"
                    + (f" ({driver})" if driver else ""), "vendor": VENDORS.get(vendor, vendor), "readable": os.access(node, os.R_OK | os.W_OK)})
    return out


def nvidia_devices() -> list[dict]:
    try:
        r = subprocess.run(["nvidia-smi", "--query-gpu=index,name", "--format=csv,noheader"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return []
    out = []
    for line in r.stdout.splitlines() if r.returncode == 0 else []:
        idx, _, name = line.partition(",")
        out.append({"id": idx.strip(), "kind": "nvidia", "label": f"GPU {idx.strip()} · {name.strip()}", "vendor": "NVIDIA", "readable": True})
    return out


def _read(path: Path) -> str:
    try:
        return path.read_text().strip()
    except OSError:
        return ""


def _rate_args(codec: str, method: str, rate: str, quality: int, bitrate: int) -> list[str]:
    """품질 방식(rate)에 맞는 출력 인자. 품질 숫자는 crf·cq·icq·cqp에, 비트레이트(kbps)는 vbr·cbr에 쓴다."""
    b, peak, buf = f"{bitrate}k", f"{bitrate * 3 // 2}k", f"{bitrate * 2}k"
    q = str(min(63, quality + 6)) if (codec, method) == ("av1", "software") else str(quality)  # SVT-AV1의 CRF 눈금은 0~63
    if method == "software":
        if rate == "crf":
            return ["-crf", q]
        if rate == "vbr":
            return ["-b:v", b] if codec == "av1" else ["-b:v", b, "-maxrate", peak, "-bufsize", buf]
        return ["-b:v", b, "-minrate", b, "-maxrate", b, "-bufsize", buf] if codec == "h264" else ["-b:v", b, "-maxrate", b, "-bufsize", buf]
    if method == "vaapi":
        return {"cqp": ["-rc_mode", "CQP", "-qp", q], "icq": ["-rc_mode", "ICQ", "-global_quality", q],
                "vbr": ["-rc_mode", "VBR", "-b:v", b, "-maxrate", peak], "cbr": ["-rc_mode", "CBR", "-b:v", b, "-maxrate", b]}[rate]
    if method == "qsv":  # Quick Sync는 주는 값의 조합으로 방식을 고른다(-q:v → CQP, 비트레이트 없음 → ICQ, maxrate=b:v → CBR)
        return {"icq": ["-global_quality", q], "cqp": ["-q:v", q],
                "vbr": ["-b:v", b, "-maxrate", peak, "-bufsize", buf], "cbr": ["-b:v", b, "-maxrate", b, "-bufsize", buf]}[rate]
    if method == "nvenc":
        return {"cq": ["-rc", "vbr", "-cq", q, "-b:v", "0"], "cqp": ["-rc", "constqp", "-qp", q],
                "vbr": ["-rc", "vbr", "-b:v", b, "-maxrate", peak, "-bufsize", buf], "cbr": ["-rc", "cbr", "-b:v", b, "-bufsize", buf]}[rate]
    return {"cqp": ["-rc", "cqp", "-qp_i", q, "-qp_p", q], "vbr": ["-rc", "vbr_peak", "-b:v", b, "-maxrate", peak],
            "cbr": ["-rc", "cbr", "-b:v", b]}[rate]


def encode_args(codec: str, method: str, device: str | None, quality: int, speed: str, rate: str | None = None,
                bitrate: int | None = None) -> tuple[list[str], list[str]]:
    """(입력 앞에 둘 인자, 출력 쪽 인자). 품질은 0~51 꼴의 한 숫자(낮을수록 좋다), 속도는 fast·balanced·quality
    (SPEED_METHODS 밖의 방식은 속도를 쓰지 않는다). rate는 품질 방식(RATE_MODES), 없으면 그 방식의 기본값.
    bitrate는 vbr·cbr의 목표(kbps)."""
    enc = ENCODERS[(codec, method)]
    rate = rate or default_rate(codec, method)
    if rate not in rate_modes(codec, method):
        raise ValueError(f"이 방식에서 쓸 수 없는 품질 방식: {rate}")
    rc = _rate_args(codec, method, rate, quality, int(bitrate or DEFAULT_BITRATE))
    pre: list[str] = []
    if method == "software":
        if codec == "h264":
            preset = {"fast": "veryfast", "balanced": "medium", "quality": "slow"}[speed]
            return pre, ["-c:v", enc, "-preset", preset, *rc]
        if codec == "hevc":
            preset = {"fast": "veryfast", "balanced": "medium", "quality": "slow"}[speed]
            return pre, ["-c:v", enc, "-preset", preset, *rc, "-tag:v", "hvc1", "-x265-params", "log-level=error"]
        preset = {"fast": "10", "balanced": "8", "quality": "6"}[speed]
        return pre, ["-c:v", enc, "-preset", preset, *rc]
    tag = ["-tag:v", "hvc1"] if codec == "hevc" else []  # hev1로 두면 Apple 기기에서 재생되지 않는 일이 있다
    if method == "vaapi":
        # 여기서는 hvc1을 붙이지 않는다. VAAPI HEVC는 needs_repack()에 따라 작업 쪽에서 다시 담으며 hvc1을 붙인다
        pre = ["-vaapi_device", device or "/dev/dri/renderD128"]
        return pre, ["-vf", "format=nv12,hwupload", "-c:v", enc, *rc]
    if method == "qsv":
        # 장치를 고를 때는 child_device로 준다. `qsv=hw:<경로>`는 경로를 무시하고 renderD128부터 차례로 찾는다
        # (GPU가 둘이면 고르지 않은 장치를 쓸 수 있다)
        pre = ["-init_hw_device", f"qsv=hw:hw,child_device={device}" if device else "qsv=hw", "-filter_hw_device", "hw"]
        # 프리셋 이름은 FFmpeg `-h encoder=hevc_qsv`(h264_qsv·av1_qsv도 같다)의 목록이다. 주지 않으면 드라이버 기본값이 된다
        preset = {"fast": "veryfast", "balanced": "medium", "quality": "veryslow"}[speed]
        return pre, ["-vf", "format=nv12,hwupload=extra_hw_frames=64", "-c:v", enc, "-preset", preset, *rc] + tag
    if method == "nvenc":
        preset = {"fast": "p2", "balanced": "p5", "quality": "p7"}[speed]
        return pre, ["-c:v", enc, "-preset", preset, *rc] + (["-gpu", device] if device else []) + tag
    return pre, ["-c:v", enc, *rc] + tag


# FFmpeg 오류에서 원인을 알 수 있는 줄 → 사람이 읽을 사유. 위에서부터 먼저 맞는 것을 쓴다
_REASONS = (
    ("failed to load library", "이 설치본에 GPU 가속 라이브러리(libva 등)가 없습니다. 하드웨어 인코딩을 쓰려면 이미지에 넣어야 합니다"),
    ("No usable encoding entrypoint", "이 장치는 이 코덱의 인코딩을 지원하지 않습니다"),
    ("No usable encoding profile", "이 장치는 이 코덱의 인코딩을 지원하지 않습니다"),
    ("No VA display found", "이 장치를 VAAPI로 열 수 없습니다(장치가 없거나 드라이버가 없습니다)"),
    ("Permission denied", "장치를 열 권한이 없습니다(실행 사용자를 장치의 그룹에 넣어야 합니다)"),
    ("Cannot load libcuda", "엔비디아 드라이버를 찾지 못했습니다(엔비디아 GPU가 없거나 컨테이너에 드라이버가 없습니다)"),
    ("Cannot load libnvidia-encode", "엔비디아 드라이버를 찾지 못했습니다(엔비디아 GPU가 없거나 컨테이너에 드라이버가 없습니다)"),
    ("libamfrt64", "AMD 전용 드라이버(AMF)가 없습니다. AMD GPU는 VAAPI로 쓸 수 있습니다"),
    ("qsv=hw", "Quick Sync를 쓸 수 없는 장치입니다(인텔 GPU가 아니거나 드라이버가 없습니다)"),
    ("Error creating a MFX session", "Quick Sync를 쓸 수 없는 장치입니다(인텔 GPU가 아니거나 드라이버가 없습니다)"),
)
# 원인이 아니라 뒤따라 나오는 줄. 사유로 쓰지 않는다
_NOISE = ("Nothing was written", "Error while opening encoder", "Error sending frames", "Task finished with error",
          "Terminating thread", "Could not open encoder", "Error parsing global options", "Conversion failed", "Failed to set value",
          "Device creation failed")


def needs_repack(codec: str, method: str) -> bool:
    """인코더 출력을 MPEG-TS로 뽑아 두 번째 FFmpeg가 `hvc1` MP4로 다시 담아야 하는 조합.

    VAAPI HEVC다. FFmpeg가 만든 헤더(VPS·SPS·PPS)와 드라이버가 실제로 쓴 헤더가 다를 수 있는데(AMD radeonsi에서 확인),
    MP4에 바로 `hvc1`로 담으면 FFmpeg 것만 남아 화면이 깨진다. `hev1`로 두면 Apple 기기에서 재생되지 않는다.
    TS에는 파일 머리가 없어 드라이버의 헤더만 남고, 두 번째 FFmpeg가 그것으로 파일 머리를 만든다."""
    return codec == "hevc" and method == "vaapi"


def explain_failure(stderr: str, rc: int) -> str:
    """시험 인코딩이 실패한 까닭. 아는 꼴이면 우리말 사유, 모르면 FFmpeg가 처음 낸 원인 줄."""
    lines = [x.strip() for x in stderr.strip().splitlines() if x.strip()]
    for needle, reason in _REASONS:
        if any(needle in x for x in lines):
            return reason
    cause = next((x for x in lines if not any(n in x for n in _NOISE)), lines[0] if lines else f"rc={rc}")
    if cause.startswith("[") and "] " in cause:  # "[h264_vaapi @ 0x…] " 머리를 뗀다
        cause = cause.split("] ", 1)[1]
    return cause[:160]


def test_encode(ffmpeg: str, codec: str, method: str, device: str | None, rate: str | None = None) -> tuple[bool, str]:
    pre, post = encode_args(codec, method, device, 30, "fast", rate, 1000)
    try:
        r = subprocess.run([ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", *pre, *TEST_INPUT, *post, "-f", "null", "-"],
                           capture_output=True, text=True, timeout=60)
    except subprocess.TimeoutExpired:
        return False, "시험 인코딩이 60초 안에 끝나지 않았습니다"
    except OSError as e:
        return False, f"ffmpeg를 실행할 수 없습니다: {e.strerror}"
    if r.returncode == 0:
        return True, ""
    return False, explain_failure(r.stderr, r.returncode)


def _with_modes(ffmpeg: str, row: dict) -> dict:
    """품질 방식마다 시험 인코딩을 해서 통과한 것만 쓸 수 있다고 적는다. 기본 방식은 행의 시험 결과를 그대로 쓴다."""
    codec, method, device = row["codec"], row["method"], row["device"]
    first = default_rate(codec, method)
    rates = []
    for rate in rate_modes(codec, method):
        if rate == first or row["state"] != "ok":
            ok, why = row["state"] == "ok", row["detail"] if row["state"] != "ok" else ""
        else:
            ok, why = test_encode(ffmpeg, codec, method, device, rate)
        rates.append({"rate": rate, "label": RATE_LABELS[rate], "ok": ok, "detail": why})
    return {**row, "default_rate": first, "rates": rates}


def discover(ffmpeg: str, mock: bool = False) -> dict:
    listed = listed_encoders(ffmpeg)
    renders, nvidias = render_devices(), nvidia_devices()
    rows = []
    for (codec, method), enc in ENCODERS.items():
        base = {"codec": codec, "codec_label": CODECS[codec], "method": method, "method_label": METHODS[method], "encoder": enc}
        if enc not in listed:
            rows.append({**base, "device": None, "device_label": "", "state": "missing", "detail": "이 FFmpeg에 없는 인코더입니다"})
            continue
        if method == "software":
            ok, why = test_encode(ffmpeg, codec, method, None)
            rows.append(_with_modes(ffmpeg, {**base, "device": None, "device_label": f"CPU {os.cpu_count()}코어",
                                             "state": "ok" if ok else "failed", "detail": why}))
            continue
        devices = renders if method in ("vaapi", "qsv") else nvidias if method == "nvenc" else [d for d in renders if d["vendor"] == "AMD"]
        if not devices:
            ok, why = test_encode(ffmpeg, codec, method, None)
            rows.append(_with_modes(ffmpeg, {**base, "device": None, "device_label": "찾은 장치 없음", "state": "ok" if ok else "failed",
                                             "detail": why or ""}))
            continue
        for d in devices:
            ok, why = test_encode(ffmpeg, codec, method, d["id"])
            rows.append(_with_modes(ffmpeg, {**base, "device": d["id"], "device_label": d["label"], "state": "ok" if ok else "failed",
                                             "detail": why}))
    devices = renders + nvidias
    if mock:  # 장치 선택 화면을 보이기 위한 가짜. 실행할 수 없다
        fake = [{"id": "mock:renderD128", "kind": "render", "label": "renderD128 · Intel (i915) [모의]", "vendor": "Intel", "readable": True},
                {"id": "mock:renderD129", "kind": "render", "label": "renderD129 · AMD (amdgpu) [모의]", "vendor": "AMD", "readable": True},
                {"id": "mock:gpu0", "kind": "nvidia", "label": "GPU 0 · NVIDIA RTX [모의]", "vendor": "NVIDIA", "readable": True}]
        devices += fake
        for codec in CODECS:
            for method, dev in (("qsv", fake[0]), ("vaapi", fake[0]), ("vaapi", fake[1]), ("nvenc", fake[2])):
                rows.append({"codec": codec, "codec_label": CODECS[codec], "method": method, "method_label": METHODS[method],
                             "encoder": ENCODERS[(codec, method)], "device": dev["id"], "device_label": dev["label"], "state": "mock",
                             "detail": "화면 확인용 가짜 항목입니다. 실행할 수 없습니다", "default_rate": default_rate(codec, method),
                             "rates": [{"rate": r, "label": RATE_LABELS[r], "ok": False, "detail": "모의"} for r in rate_modes(codec, method)]})
    return {"ffmpeg": ffmpeg, "cpu_count": os.cpu_count(), "devices": devices, "rows": rows}
