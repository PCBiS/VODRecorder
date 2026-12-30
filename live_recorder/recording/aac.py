"""따로 받는 음성(ID3 시각이 붙은 ADTS AAC)의 빈자리를 무음으로 채운다.

음성 원본에는 시각이 없어, 조각이 빠지면 그 뒤 소리가 파일 끝까지 앞당겨진다. 조각 앞의 ID3 시각은 영상의 PTS와
같은 시계이므로 앞 조각의 끝과 견주면 빠진 길이를 안다. 이 꼴이 아닌 음성은 손대지 않는다.
"""
from __future__ import annotations

MAX_HOLE = 3600.0  # 이보다 큰 차이는 빠진 것이 아니라 시계가 바뀐 것으로 본다. 마무리의 ffmpeg도 같은 값을 쓴다
MAX_LEAD = 60.0  # 녹화 시작에서 영상과 음성의 차이로 볼 수 있는 상한
SLACK = 0.05  # 이보다 작은 차이는 그대로 둔다(유튜브의 영상·음성 조각은 35ms까지 어긋나 있다)
WRAP = 2 ** 33 / 90000  # MPEG-TS 시각이 한 바퀴 도는 길이

_OWNER = b"com.apple.streaming.transportStreamTimestamp\0"
_RATES = (96000, 88200, 64000, 48000, 44100, 32000, 24000, 22050, 16000, 12000, 11025, 8000, 7350)
# 채널 구성 → 무음 프레임의 본문. ffmpeg의 AAC 인코더가 만든 것이고 표본율이 달라도 같다
_SILENT = {ch: bytes.fromhex(body) for ch, body in {
    1: "01182007", 2: "211004608c1c", 3: "011820010880230460e0", 4: "01182001088023046003182007",
    5: "011820010880230460231004608c1c", 6: "011820010880230460231004608c0c230000e0"}.items()}


def _parse(data: bytes) -> tuple[float, list[int], float] | None:
    """(ID3 시각, 프레임이 시작하는 자리들, 프레임 하나의 길이). 우리가 아는 꼴이 아니면 None."""
    at = data.find(_OWNER, 0, 512) + len(_OWNER)
    if data[:3] != b"ID3" or at < len(_OWNER) or len(data) < at + 8:
        return None
    pts = int.from_bytes(data[at:at + 8], "big") / 90000
    frames: list[int] = []
    rate = None
    i = 0
    while i < len(data):
        if data[i:i + 3] == b"ID3" and i + 10 <= len(data):
            i += 10 + (data[i + 6] << 21 | data[i + 7] << 14 | data[i + 8] << 7 | data[i + 9])
            continue
        if i + 7 > len(data) or data[i] != 0xFF or data[i + 1] & 0xF6 != 0xF0 or data[i + 6] & 3:
            return None
        index = data[i + 2] >> 2 & 15
        size = (data[i + 3] & 3) << 11 | data[i + 4] << 3 | data[i + 5] >> 5
        if index >= len(_RATES) or size < 7 or i + size > len(data) or rate not in (None, _RATES[index]):
            return None
        rate = _RATES[index]
        frames.append(i)
        i += size
    return (pts, frames, 1024 / rate) if rate else None


def _silent(header: bytes) -> bytes:
    """같은 표본율·채널의 무음 프레임. 만들 수 없는 채널 구성이면 빈 값."""
    body = _SILENT.get((header[2] & 1) << 2 | header[3] >> 6)
    if body is None:
        return b""
    size = 7 + len(body)
    return bytes((header[0], header[1] | 1, header[2], header[3] & 0xFC | size >> 11, size >> 3 & 255,
                  (size & 7) << 5 | header[5] & 31, header[6] & 0xFC)) + body


def ts_start(data: bytes) -> float | None:
    """MPEG-TS 조각에서 첫 영상 패킷의 PTS(초)."""
    for i in range(0, len(data) - 187, 188):
        p = data[i:i + 188]
        if p[0] != 0x47:
            return None
        if not p[1] & 0x40 or not p[3] & 0x10:
            continue
        d = p[4 + (p[4] + 1 if p[3] & 0x20 else 0):]
        if len(d) >= 14 and d[:3] == b"\0\0\1" and d[3] & 0xF0 == 0xE0 and d[7] & 0x80:
            return ((d[9] >> 1 & 7) << 30 | d[10] << 22 | d[11] >> 1 << 15 | d[12] << 7 | d[13] >> 1) / 90000
    return None


class Timeline:
    def __init__(self) -> None:
        self.end: float | None = None  # 지금까지 쓴 음성이 끝나는 시각. 아직 쓰지 않았으면 영상이 시작한 시각
        self.started = False

    def fit(self, data: bytes) -> tuple[bytes, float]:
        """이 조각으로 쓸 바이트와 바로잡은 길이(초). 무음을 채웠으면 양수, 겹친 앞부분을 잘랐으면 음수다."""
        parsed = _parse(data)
        if parsed is None:
            self.end, self.started = None, True
            return data, 0.0
        pts, frames, length = parsed
        total = len(frames) * length
        first, self.started = not self.started, True
        gap = 0.0 if self.end is None else (pts - self.end + WRAP / 2) % WRAP - WRAP / 2
        if self.end is None or abs(gap) > (MAX_LEAD if first else MAX_HOLE) or (gap <= -total and not first):
            self.end = pts + total  # 견줄 앞 시각이 없거나 시계가 바뀌었다
            return data, 0.0
        n = round(abs(gap) / length)
        if abs(gap) < SLACK:
            n = 0
        elif gap > 0:
            fill = _silent(data[frames[0]:frames[0] + 7]) * n
            n = n if fill else 0
            data = fill + data
        elif n >= len(frames):  # 영상이 시작하기 전의 조각
            self.started = False
            return b"", -total
        else:
            data, n = data[frames[n]:], -n
        # 실제로 쓴 만큼만 옮겨, 반올림한 나머지는 다음 조각에서 다시 견준다
        self.end += total + n * length
        return data, n * length
