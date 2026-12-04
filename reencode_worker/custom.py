"""직접 적은 FFmpeg 인자 (고급 기능).

화면의 선택지로 조립하는 대신, 사용자가 FFmpeg 인자를 한 줄로 적는다. 이 모듈은 그 줄을 검사해 실행할 인자 목록으로 바꾼다.

- 녹화기 환경변수 `REENCODE_ALLOW_CUSTOM=1`과 작업기 환경변수 `REENCODE_WORKER_ALLOW_CUSTOM=1`이 둘 다 있어야 실행한다.
  화면의 켜기·끄기는 그다음 단계다. 작업기는 실행 직전에 이 모듈로 다시 검사한다(최종 판정).
  화면 스위치만으로는 관리자 세션을 빼앗긴 경우를 막지 못하므로 서버 쪽 스위치를 따로 둔다.
- 셸을 거치지 않는다. 줄은 shlex로 낱말로 나누고, 실행은 인자 목록(exec)으로 한다. 파이프·리다이렉트·여러 명령은 없다.
- 허용 목록에 있는 옵션만 받는다. 모르는 옵션은 거부한다. 값은 옵션마다 정한 꼴만 받는다.
- 입력·출력 파일은 낱말 하나짜리 자리표시 `{input}`·`{output}`으로만 적는다. 앱은 그 낱말을 경로로 바꿔 끼울 뿐
  문자열 안에 이어 붙이지 않는다. 파일 이름(방송 제목)이 인자로 해석될 길이 없다.
- 다른 파일 경로·URL·추가 입력·추가 출력은 받지 않는다. 장치 경로는 `/dev/dri/renderD<n>`만 받는다.
- 출력 형식(설정의 파일 형식에 따라 `-f mp4`·`-f matroska`)과 덮어쓰지 않기(`-n`), 진행률(`-progress pipe:1`), 로그 수준은 앱이 붙인다.
"""

from __future__ import annotations

import os
import re
import shlex
from dataclasses import dataclass
from typing import Callable

from . import caps as caps_mod

ALLOW_ENV = "REENCODE_ALLOW_CUSTOM"  # 녹화기 쪽 허용
WORKER_ALLOW_ENV = "REENCODE_WORKER_ALLOW_CUSTOM"  # 작업기 쪽 허용. 둘 다 있어야 실행한다
INPUT, OUTPUT = "{input}", "{output}"
MAX_CHARS, MAX_TOKENS = 2000, 120
DISABLED_TEXT = f"서버에서 허용하지 않았습니다(환경변수 {ALLOW_ENV}=1일 때만 쓸 수 있습니다)"


def allowed(env: str = ALLOW_ENV) -> bool:
    """그 쪽(녹화기 ALLOW_ENV, 작업기 WORKER_ALLOW_ENV)의 환경변수가 정확히 "1"인지."""
    return os.environ.get(env) == "1"


class ArgsError(ValueError):
    pass


# ---- 값의 꼴 ----
def _rx(pattern: str) -> Callable[[str], bool]:
    compiled = re.compile(pattern)
    return lambda v: compiled.fullmatch(v) is not None


DEV = r"/dev/dri/renderD[0-9]{3}"
NAME = _rx(r"[A-Za-z0-9_.+-]{1,64}")  # 코덱·프리셋·픽셀 형식·프로필 같은 이름. 경로 구분자 없음
NUM = _rx(r"-?[0-9]{1,12}(\.[0-9]{1,6})?[kKMG]?")
TIME = _rx(r"-?([0-9]{1,3}:){0,2}[0-9]{1,9}(\.[0-9]{1,6})?(s|ms|us)?")
RATE = _rx(r"[0-9]{1,6}([./:][0-9]{1,6})?")  # 30000/1001, 16:9
SIZE = _rx(r"[0-9]{1,5}x[0-9]{1,5}|[a-z0-9]{2,12}")
MAP = _rx(r"-?[0-9]{1,2}(:[A-Za-z0-9_.#:=-]{1,64})?\??")  # 0:v:0, 0:a:0?, -0:s, 0:m:language:kor
FLAGS = _rx(r"[+-]?[A-Za-z0-9_]{1,32}([+-][A-Za-z0-9_]{1,32}){0,15}")
DEVICE = _rx(DEV)
HWDEV = _rx(DEV + r"|[A-Za-z0-9_]{1,16}")  # -hwaccel_device: 장치 경로 또는 -init_hw_device로 지은 이름
GPU = _rx(r"[0-9]{1,2}|any")
HWINIT = _rx(r"(vaapi|qsv|cuda|vulkan|drm|opencl)(=[A-Za-z0-9_]{1,16})?"
             r"(:(" + DEV + r"|[A-Za-z0-9_.]{0,16})|@[A-Za-z0-9_]{1,16})?"
             r"(,(child_device=" + DEV + r"|[a-z_]{1,24}=[A-Za-z0-9_]{1,24})){0,4}")  # qsv=hw:hw,child_device=/dev/dri/renderD129
METADATA = _rx(r"[A-Za-z0-9_-]{1,40}=[^\x00-\x1f\x7f]{0,500}")  # 글자일 뿐 파일로 해석되지 않는다
SPEC_RX = re.compile(r"[A-Za-z0-9]{1,8}(:[A-Za-z0-9]{1,8}){0,3}")  # -c:v, -b:a:0, -metadata:s:a:0

# 인코더 매개변수 묶음(-x265-params 등)은 키 허용 목록으로만 받는다. 이런 묶음에는 파일을 쓰는 키(csv, stats 등)가 있다
_PARAM_VALUE = re.compile(r"[A-Za-z0-9_.,+-]{1,32}")
X264_KEYS = {"keyint", "min-keyint", "bframes", "ref", "rc-lookahead", "aq-mode", "aq-strength", "psy-rd", "deblock",
             "scenecut", "open-gop", "no-mbtree", "colorprim", "transfer", "colormatrix", "fullrange"}
X265_KEYS = {"log-level", "keyint", "min-keyint", "bframes", "ref", "rc-lookahead", "aq-mode", "aq-strength", "psy-rd",
             "psy-rdoq", "sao", "no-sao", "limit-sao", "selective-sao", "deblock", "strong-intra-smoothing",
             "no-strong-intra-smoothing", "open-gop", "no-open-gop", "scenecut", "repeat-headers", "colorprim", "transfer",
             "colormatrix", "range", "pools", "frame-threads"}
SVTAV1_KEYS = {"tune", "film-grain", "film-grain-denoise", "enable-overlays", "scd", "keyint", "lookahead", "enable-qm",
               "qm-min", "qm-max", "fast-decode", "lp", "enable-variance-boost", "variance-boost-strength", "sharpness",
               "enable-tf"}


def _params(keys: set[str]) -> Callable[[str], bool]:
    def check(value: str) -> bool:
        if len(value) > 300:
            return False
        for item in value.split(":"):
            key, eq, val = item.partition("=")
            if key not in keys:
                raise ArgsError(f"허용하지 않는 인코더 매개변수입니다: {key or '(빈 키)'}. 쓸 수 있는 키: {', '.join(sorted(keys))}")
            if eq and not _PARAM_VALUE.fullmatch(val):
                return False
        return True
    return check


# 필터는 이름 허용 목록으로만 받는다. 파일을 읽거나 쓰는 필터(movie, subtitles, drawtext의 글꼴 등)는 목록에 없다.
# 단순한 사슬(a,b,c)만 받는다. 이름표([in])·여러 사슬(;)·따옴표·역슬래시는 받지 않는다
V_FILTERS = {"scale", "scale_vaapi", "scale_qsv", "vpp_qsv", "scale_cuda", "format", "hwupload", "hwdownload", "hwmap",
             "fps", "setsar", "setdar", "crop", "pad", "transpose", "hflip", "vflip", "yadif", "bwdif", "deinterlace_vaapi",
             "null"}
A_FILTERS = {"aresample", "aformat", "volume", "loudnorm", "anull"}
_FILTER_ARGS = re.compile(r"[A-Za-z0-9_:=.+*/()-]{1,200}")


def _graph(names: set[str]) -> Callable[[str], bool]:
    def check(value: str) -> bool:
        if len(value) > 500:
            return False
        for part in value.split(","):
            name, eq, args = part.partition("=")
            if name not in names:
                raise ArgsError(f"허용하지 않는 필터입니다: {name or '(빈 이름)'}. 쓸 수 있는 필터: {', '.join(sorted(names))}")
            if eq and not _FILTER_ARGS.fullmatch(args):
                raise ArgsError(f"필터 값에 쓸 수 없는 글자가 있습니다: {part}. 쉼표가 든 식·따옴표·이름표는 받지 않습니다")
        return True
    return check


@dataclass(frozen=True)
class Opt:
    check: Callable[[str], bool] | None  # None이면 값을 받지 않는 깃발
    where: str  # "in": -i 앞, "out": -i 뒤, "any": 어디든
    spec: bool = False  # -c:v처럼 스트림 지정을 붙일 수 있나


OPTS: dict[str, Opt] = {}


def _opt(names: str, check, where: str, spec: bool = False) -> None:
    for name in names.split():
        OPTS[name] = Opt(check, where, spec)


# 하드웨어 장치
_opt("hwaccel hwaccel_output_format", NAME, "in")
_opt("hwaccel_device", HWDEV, "in")
_opt("init_hw_device", HWINIT, "any")
_opt("filter_hw_device", NAME, "any")
_opt("vaapi_device qsv_device", DEVICE, "any")
# 입력·출력 양쪽
_opt("ss t to", TIME, "any")
_opt("threads", NUM, "any")
_opt("c codec", NAME, "any", spec=True)
_opt("vcodec acodec", NAME, "any")
_opt("r", RATE, "any", spec=True)
_opt("fflags", FLAGS, "any")
_opt("copyts start_at_zero", None, "any")
# 출력 쪽
_opt("map", MAP, "out")
_opt("map_metadata", MAP, "out", spec=True)
_opt("map_chapters", NUM, "out")
_opt("vf", _graph(V_FILTERS), "out")
_opt("af", _graph(A_FILTERS), "out")
_opt("an vn sn dn shortest", None, "out")
_opt("b maxrate minrate bufsize crf qp cq qp_i qp_p qp_b global_quality q g keyint_min bf refs low_power look_ahead "
     "look_ahead_depth async_depth extbrc spatial_aq temporal_aq spatial-aq temporal-aq aq-strength ac ar "
     "max_muxing_queue_size", NUM, "out", spec=True)
_opt("preset tune profile level rc rc_mode multipass pix_fmt fps_mode vsync sample_fmt strict avoid_negative_ts",
     NAME, "out", spec=True)
_opt("gpu", GPU, "out")
_opt("s", SIZE, "out", spec=True)
_opt("aspect", RATE, "out", spec=True)
_opt("metadata", METADATA, "out", spec=True)
_opt("disposition", FLAGS, "out", spec=True)
_opt("tag", NAME, "out", spec=True)
_opt("movflags", FLAGS, "out")
_opt("x264-params", _params(X264_KEYS), "out")
_opt("x265-params", _params(X265_KEYS), "out")
_opt("svtav1-params", _params(SVTAV1_KEYS), "out")

# 거부 사유를 따로 알리는 옵션. 여기 없는 모르는 옵션도 거부한다(허용 목록 방식)
_DENY: dict[str, str] = {}
for _names, _why in (
    ("f", "출력 형식은 앱이 정합니다(MP4)"),
    ("y n", "덮어쓰기 여부는 앱이 정합니다(늘 새 임시 파일에 씁니다)"),
    ("filter filter_complex lavfi filter_script filter_complex_script filter_complex_threads",
     "복잡한 필터 그래프는 받지 않습니다. -vf·-af에 허용한 필터만 쓸 수 있습니다"),
    ("progress report vstats vstats_file vstats_version pass passlogfile stats_enc_pre stats_enc_post stats_mux_pre "
     "sdp_file dump_attachment attach", "파일이나 주소에 쓰거나 읽는 옵션입니다"),
    ("protocol_whitelist protocol_blacklist", "입력 프로토콜은 앱이 정합니다"),
    ("loglevel v hide_banner nostdin nostats stats", "로그와 입력 처리는 앱이 정합니다"),
):
    for _n in _names.split():
        _DENY[_n] = _why


def parse(line: object) -> list[str]:
    """한 줄을 검사해 낱말 목록을 돌려준다. 틀리면 ArgsError(사람이 읽을 사유)."""
    if not isinstance(line, str):
        raise ArgsError("인자는 글자여야 합니다")
    line = line.strip()
    if not line:
        raise ArgsError("인자가 비었습니다")
    if len(line) > MAX_CHARS:
        raise ArgsError(f"너무 깁니다({MAX_CHARS}자까지)")
    if any(ord(ch) < 32 or ord(ch) == 0x7F for ch in line):
        raise ArgsError("한 줄로 적어야 합니다(줄바꿈·제어 문자를 쓸 수 없습니다)")
    try:
        toks = shlex.split(line, comments=False, posix=True)
    except ValueError:
        raise ArgsError("따옴표가 닫히지 않았습니다") from None
    if toks and toks[0] == "ffmpeg":  # 프로그램 이름을 앞에 적어도 받는다(실행 파일은 앱이 정한다)
        toks = toks[1:]
    if len(toks) > MAX_TOKENS:
        raise ArgsError(f"낱말이 너무 많습니다({MAX_TOKENS}개까지)")
    seen_input = seen_output = False
    i = 0
    while i < len(toks):
        t = toks[i]
        if seen_output:
            raise ArgsError(f"{OUTPUT} 뒤에는 아무것도 적지 않습니다: {t}")
        if t == OUTPUT:
            if not seen_input:
                raise ArgsError(f"{OUTPUT}은 -i {INPUT} 뒤에 적습니다")
            seen_output = True
            i += 1
            continue
        if t == INPUT:
            raise ArgsError(f"{INPUT}은 -i 바로 뒤에만 적습니다")
        if t == "-i":
            if seen_input:
                raise ArgsError("입력은 -i {input} 하나만 쓸 수 있습니다")
            if i + 1 >= len(toks) or toks[i + 1] != INPUT:
                raise ArgsError(f"-i 뒤에는 {INPUT}만 적을 수 있습니다(다른 파일·주소는 받지 않습니다)")
            seen_input = True
            i += 2
            continue
        if not t.startswith("-") or t == "-":
            raise ArgsError(f"옵션이 아닌 낱말이 있습니다: {t!r}. 파일 이름·주소는 적을 수 없고, "
                            "값에 빈칸이 있으면 따옴표로 묶습니다")
        name, colon, spec = t[1:].partition(":")
        opt = OPTS.get(name)
        if opt is None:
            raise ArgsError(f"{_DENY.get(name, '허용하지 않는 옵션입니다')}: {t}")
        if colon and (not opt.spec or not SPEC_RX.fullmatch(spec)):
            raise ArgsError(f"스트림 지정을 붙일 수 없는 옵션이거나 지정의 꼴이 틀립니다: {t}")
        if opt.where == "in" and seen_input:
            raise ArgsError(f"{t}는 -i {INPUT} 앞에 적습니다")
        if opt.where == "out" and not seen_input:
            raise ArgsError(f"{t}는 -i {INPUT} 뒤에 적습니다")
        if opt.check is None:
            i += 1
            continue
        if i + 1 >= len(toks):
            raise ArgsError(f"{t} 뒤에 값이 없습니다")
        value = toks[i + 1]
        if value in (INPUT, OUTPUT):
            raise ArgsError(f"{t}의 값으로 자리표시를 쓸 수 없습니다")
        if not opt.check(value):
            raise ArgsError(f"{t}의 값 꼴이 맞지 않습니다: {value!r}")
        i += 2
    if not seen_input:
        raise ArgsError(f"-i {INPUT}이 없습니다")
    if not seen_output:
        raise ArgsError(f"맨 끝에 {OUTPUT}을 적어야 합니다")
    return toks


def build(tokens: list[str], src, out, fmt: str = "mp4") -> list[str]:
    """검사한 낱말 목록의 자리표시를 실제 경로로 바꾼다. 출력 앞에 형식(mp4·matroska)을 붙인다."""
    cmd: list[str] = []
    for t in tokens:
        if t == INPUT:
            cmd.append(str(src))
        elif t == OUTPUT:
            cmd += ["-f", fmt, str(out)]
        else:
            cmd.append(t)
    return cmd


def join(tokens: list[str]) -> str:
    """화면에 보일 한 줄. 자리표시는 따옴표 없이 둔다."""
    return " ".join(t if t in (INPUT, OUTPUT) else shlex.quote(t) for t in tokens)


def template(codec: str, method: str, device: str | None, quality: int, speed: str, rate: str | None = None,
             bitrate: int | None = None) -> str:
    """화면의 선택지로 조립한 명령을 한 줄로. 직접 적기의 출발점이다(작업이 실제로 쓰는 명령과 같은 순서)."""
    pre, post = caps_mod.encode_args(codec, method, device, quality, speed, rate, bitrate)
    return join([*pre, "-i", INPUT, "-map", "0:v:0", "-map", "0:a:0?", *post, "-c:a", "copy",
                 "-movflags", "+faststart", OUTPUT])


_CODEC_OF = {enc: codec for (codec, _m), enc in caps_mod.ENCODERS.items()}


def video_encoder(tokens: list[str]) -> str | None:
    """출력 쪽 영상 인코더 이름(마지막에 적은 것). 없으면 None."""
    found, after_input = None, False
    for i, t in enumerate(tokens[:-1]):
        if t == INPUT:
            after_input = True
        elif after_input and t in ("-c:v", "-codec:v", "-vcodec", "-c", "-codec"):
            found = tokens[i + 1]
    return found


def expected_codec(tokens: list[str], source_codec: str | None) -> str | None:
    """결과의 영상 코덱으로 기대하는 값. 알 수 없으면 None(그 검사는 하지 못한 것으로 친다)."""
    enc = video_encoder(tokens)
    if enc == "copy":
        return source_codec or None
    return _CODEC_OF.get(enc or "")
