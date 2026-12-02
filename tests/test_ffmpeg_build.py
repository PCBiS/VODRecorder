"""컨테이너 FFmpeg 빌드 구성. 모든 구성요소를 끄고 쓰는 것만 켠다.

켜는 목록이 doctor의 필수 목록을 모두 담는지, 쓰지 않는 종류(인코더·필터·장치·하드웨어 가속)를 켜지 않는지 본다.
목록을 바꾸면 아래 EXPECTED도 함께 바꾼다(실측 근거: 치지직 H.264·H.265·AV1, 유튜브 영상 VP9·Opus, 씨미 H.264, 음성 AAC).
"""

from __future__ import annotations

import re
from pathlib import Path

from live_recorder import doctor

ROOT = Path(__file__).resolve().parent.parent
EXPECTED = {
    "protocol": {"file", "pipe", "https", "tls", "tcp", "crypto", "http"},
    "demuxer": {"hls", "mpegts", "mov", "concat", "matroska", "aac"},
    "muxer": {"mp4", "mpegts"},
    "decoder": {"h264", "hevc", "av1", "vp9", "aac", "opus"},
    "parser": {"h264", "hevc", "av1", "vp9", "aac", "opus"},
    "bsf": {"aac_adtstoasc", "h264_mp4toannexb", "hevc_mp4toannexb", "vp9_superframe"},
}
DOCTOR_KIND = {"protocols": "protocol", "demuxers": "demuxer", "muxers": "muxer", "bsfs": "bsf", "decoders": "decoder"}


def configure_args() -> list[str]:
    text = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    m = re.search(r"^RUN \./configure (.*?)\n \&\& make", text, re.S | re.M)
    assert m, "Dockerfile에 ./configure 줄이 없다"
    return m.group(1).replace("\\\n", " ").split()


def enabled() -> dict[str, set[str]]:
    out: dict[str, set[str]] = {}
    for arg in configure_args():
        m = re.fullmatch(r"--enable-(protocol|demuxer|muxer|decoder|encoder|parser|bsf|filter|indev|outdev|hwaccel)=(.+)", arg)
        if m:
            out.setdefault(m.group(1), set()).update(m.group(2).split(","))
    return out


def test_everything_off_then_only_what_is_used():
    args = configure_args()
    assert "--disable-everything" in args and "--disable-autodetect" in args
    assert args.index("--disable-everything") < min(i for i, a in enumerate(args) if a.startswith("--enable-") and "=" in a)
    got = enabled()
    assert got == EXPECTED
    for kind in ("encoder", "filter", "indev", "outdev", "hwaccel"):
        assert kind not in got  # 다시 인코딩하지 않는다. 장치·하드웨어 가속도 쓰지 않는다
    assert not {"--enable-gpl", "--enable-nonfree", "--enable-version3"} & set(args)  # LGPL 2.1 이상 그대로


def test_doctor_needs_are_built():
    got = enabled()
    for kind, names in doctor.NEEDS.items():
        missing = set(names) - got.get(DOCTOR_KIND[kind], set())
        assert not missing, f"doctor가 요구하는 {kind} {missing}를 빌드에서 켜지 않았다"
