"""직접 적은 FFmpeg 인자 검사기(reencode_worker/custom.py) 시험."""

import os
import sys
from pathlib import Path

from reencode_worker import caps, custom


def rejects(line, needle=""):
    try:
        custom.parse(line)
    except custom.ArgsError as e:
        assert needle in str(e), (line, str(e))
        return str(e)
    raise AssertionError(f"거부해야 하는데 통과했다: {line!r}")


def test_templates_round_trip():
    """화면 선택지로 조립한 명령은 모든 코덱·방식·장치 조합에서 검사기를 통과하고, 낱말이 그대로 돌아온다."""
    count = 0
    for (codec, method) in caps.ENCODERS:
        devices = [None]
        if method in ("vaapi", "qsv", "amf"):
            devices.append("/dev/dri/renderD128")
        if method == "nvenc":
            devices.append("0")
        for dev in devices:
            for speed in ("fast", "balanced", "quality"):
                for rate in caps.rate_modes(codec, method):
                    line = custom.template(codec, method, dev, 26, speed, rate, 4500)
                    toks = custom.parse(line)
                    assert custom.parse(custom.join(toks)) == toks, line
                    assert toks[-1] == custom.OUTPUT and custom.INPUT in toks
                    assert custom.expected_codec(toks, "h264") == codec, (line, custom.video_encoder(toks))
                    count += 1
    assert count >= 150, count


def test_accepts_common_lines():
    ok = [
        "-i {input} -map 0 -c copy -movflags +faststart {output}",
        "ffmpeg -i {input} -c:v libx265 -crf 24 -preset slow -c:a copy {output}",
        "-vaapi_device /dev/dri/renderD128 -i {input} -vf format=nv12,hwupload,scale_vaapi=w=1280:h=-2 -c:v hevc_vaapi -qp 24 {output}",
        "-init_hw_device qsv=hw:/dev/dri/renderD129 -filter_hw_device hw -i {input} -vf format=nv12,hwupload=extra_hw_frames=64 -c:v av1_qsv -global_quality 25 {output}",
        "-hwaccel qsv -hwaccel_output_format qsv -c:v h264_qsv -i {input} -c:v hevc_qsv -global_quality 24 -tag:v hvc1 {output}",
        "-ss 10 -i {input} -t 60 -c copy {output}",
        "-i {input} -metadata 'title=방송 제목; $(rm -rf /) `x`' -metadata:s:a:0 language=kor -c copy {output}",
        "-i {input} -c:v libx265 -x265-params log-level=error:keyint=240:no-sao -c:a aac -b:a 160k -ac 2 {output}",
        "-i {input} -map 0:v:0 -map '0:a:0?' -c:v libsvtav1 -preset 8 -crf 32 -svtav1-params tune=0:film-grain=8 {output}",
        "-i {input} -c:v h264_nvenc -preset p5 -rc vbr -cq 26 -b:v 0 -gpu 0 {output}",
        "-i {input} -af aresample=async=1,volume=1.5 -c:v copy -c:a aac {output}",
    ]
    for line in ok:
        custom.parse(line)


def test_qsv_device_targets_the_node():
    """Quick Sync에 장치를 고르면 child_device로 넘긴다(`qsv=hw:<경로>`는 경로를 무시하고 차례로 찾는다)."""
    pre, _ = caps.encode_args("hevc", "qsv", "/dev/dri/renderD129", 24, "fast")
    assert pre[:2] == ["-init_hw_device", "qsv=hw:hw,child_device=/dev/dri/renderD129"], pre
    custom.parse("-init_hw_device qsv=hw:hw,child_device=/dev/dri/renderD129 -filter_hw_device hw -i {input} {output}")
    rejects("-init_hw_device qsv=hw:hw,child_device=/data/x -i {input} {output}", "값 꼴")


def test_rate_modes():
    assert caps.rate_modes("av1", "software") == ("crf", "vbr")
    assert caps.default_rate("hevc", "qsv") == "icq" and caps.default_rate("h264", "nvenc") == "cq"
    _, post = caps.encode_args("h264", "software", None, 23, "fast", "vbr", 4000)
    assert post[post.index("-b:v") + 1] == "4000k" and post[post.index("-maxrate") + 1] == "6000k", post
    _, post = caps.encode_args("av1", "software", None, 26, "fast", "crf")
    assert post[post.index("-crf") + 1] == "32", post
    _, post = caps.encode_args("hevc", "vaapi", "/dev/dri/renderD128", 24, "fast", "icq")
    assert post[post.index("-rc_mode") + 1] == "ICQ" and "-global_quality" in post, post
    # 예전 호출(품질 방식 없음)은 지금까지와 같은 인자를 만든다
    assert caps.encode_args("hevc", "software", None, 26, "balanced")[1] == [
        "-c:v", "libx265", "-preset", "medium", "-crf", "26", "-tag:v", "hvc1", "-x265-params", "log-level=error"]
    assert caps.encode_args("h264", "vaapi", "/dev/dri/renderD128", 24, "fast")[1][-4:] == ["-rc_mode", "CQP", "-qp", "24"]
    try:
        caps.encode_args("av1", "software", None, 26, "fast", "cbr")
    except ValueError:
        pass
    else:
        raise AssertionError("SVT-AV1 CBR을 거부해야 한다")


def test_speed_by_method():
    """속도는 소프트웨어·Quick Sync·NVENC에만 넘긴다. Quick Sync 프리셋 이름은 FFmpeg `-h encoder=hevc_qsv`
    (h264_qsv·av1_qsv도 같다)의 목록과 같다. VAAPI·AMF는 속도를 넘기지 않는다."""
    for speed, want in (("fast", "veryfast"), ("balanced", "medium"), ("quality", "veryslow")):
        for codec in ("h264", "hevc", "av1"):
            _, post = caps.encode_args(codec, "qsv", None, 24, speed)
            assert post[post.index("-preset") + 1] == want, post
            assert post.index("-c:v") < post.index("-preset"), post
    _, post = caps.encode_args("hevc", "qsv", "/dev/dri/renderD128", 24, "quality", "icq")
    assert post[-2:] == ["-tag:v", "hvc1"] and "-global_quality" in post, post
    for method in ("vaapi", "amf"):
        for speed in ("fast", "quality"):
            _, post = caps.encode_args("hevc", method, None, 24, speed)
            assert "-preset" not in post and "-quality" not in post, post
    assert [m for m in caps.METHODS if caps.speed_supported(m)] == ["software", "qsv", "nvenc"]
    # "위 선택으로 채우기"가 만드는 직접 인자도 같은 프리셋을 쓰고 검사를 통과한다
    line = custom.template("hevc", "qsv", "/dev/dri/renderD128", 24, "quality")
    assert "-preset veryslow" in line, line
    custom.parse(line)


def test_rejects_shell_and_paths():
    rejects("-i {input} -c copy {output}; rm -rf /", "옵션이 아닌")
    rejects("-i {input} -c copy {output} | sh", "{output} 뒤")
    rejects("-i {input} -c copy {output} && curl x", "{output} 뒤")
    rejects("-i {input} -c copy $(id) {output}", "옵션이 아닌")
    rejects("-i {input} -c copy `id` {output}", "옵션이 아닌")
    rejects("-i {input} -c copy > /tmp/x {output}", "옵션이 아닌")
    rejects("-i {input} -c copy {output}\nrm -rf /", "한 줄")
    rejects("-i {input} -c copy 'unterminated {output}", "따옴표")
    # 추가 입력·출력, 경로, 주소
    rejects("-i /etc/passwd -c copy {output}", "-i 뒤에는")
    rejects("-i {input} -i {input} {output}", "하나만")
    rejects("-i {input} -c copy /data/recorder.sqlite3 {output}", "옵션이 아닌")
    rejects("-i {input} -c copy https://example.com/up {output}", "옵션이 아닌")
    rejects("-i {input} -c copy {output} {output}", "{output} 뒤")
    rejects("-i {input} -c copy", "맨 끝")
    rejects("-c copy {output}", "{output}은")
    rejects("-i {input} -map {input} {output}", "자리표시")
    rejects("-i {input} -c copy x{output}", "옵션이 아닌")


def test_rejects_dangerous_options():
    rejects("-i {input} -f mp4 {output}", "출력 형식")
    rejects("-y -i {input} {output}", "덮어쓰기")
    rejects("-i {input} -filter_complex '[0:v]null' {output}", "복잡한 필터")
    rejects("-i {input} -lavfi null {output}", "복잡한 필터")
    rejects("-i {input} -progress http://x/ {output}", "파일이나 주소")
    rejects("-i {input} -report {output}", "파일이나 주소")
    rejects("-i {input} -pass 1 {output}", "파일이나 주소")
    rejects("-i {input} -attach /data/secrets/telegram.json {output}", "파일이나 주소")
    rejects("-protocol_whitelist file,http -i {input} {output}", "프로토콜")
    rejects("-i {input} -dump_attachment:t x {output}", "파일이나 주소")
    rejects("-i {input} -some_unknown 1 {output}", "허용하지 않는 옵션")
    rejects("-i {input} -nostats {output}", "로그")


def test_rejects_bad_values():
    rejects("-i {input} -vf movie=/etc/passwd {output}", "허용하지 않는 필터")
    rejects("-i {input} -vf 'scale=1280:-2;movie=x' {output}", "쓸 수 없는 글자")
    rejects("-i {input} -vf '[in]scale=1280:-2[out]' {output}", "허용하지 않는 필터")
    rejects("-i {input} -vf drawtext=textfile=/data/x {output}", "허용하지 않는 필터")
    rejects("-i {input} -vf \"scale='min(1280,iw)':-2\" {output}", "")
    rejects("-i {input} -af amovie=/etc/passwd {output}", "허용하지 않는 필터")
    rejects("-i {input} -x265-params csv=/tmp/a.csv {output}", "인코더 매개변수")
    rejects("-i {input} -x265-params log-level=error:analysis-save=/tmp/a {output}", "인코더 매개변수")
    rejects("-i {input} -x264-params stats=/tmp/a {output}", "인코더 매개변수")
    rejects("-i {input} -svtav1-params stat-file=/tmp/a {output}", "인코더 매개변수")
    rejects("-vaapi_device /etc/passwd -i {input} {output}", "값 꼴")
    rejects("-vaapi_device /dev/dri/../../data/x -i {input} {output}", "값 꼴")
    rejects("-init_hw_device vaapi=va:/data/x -i {input} {output}", "값 꼴")
    rejects("-hwaccel_device /tmp/x -i {input} {output}", "값 꼴")
    rejects("-i {input} -c:v ../../bin/x {output}", "값 꼴")
    rejects("-i {input} -map 0:v:0/x {output}", "값 꼴")
    rejects("-i {input} -metadata 'title=a\x01b' {output}", "한 줄")
    rejects("-i {input} -c:v libx264 -crf {output}", "자리표시")
    rejects("-i {input} -tag:../x hvc1 {output}", "스트림 지정")
    rejects("-i {input} -movflags:v +faststart {output}", "스트림 지정")


def test_position_rules():
    rejects("-i {input} -hwaccel vaapi {output}", "앞에")
    rejects("-map 0 -i {input} {output}", "뒤에")
    rejects("-i {input} -vf scale=1280:-2 {output} -c copy", "{output} 뒤")


def test_build_keeps_paths_as_single_arguments():
    nasty = Path("/recordings/chzzk/a/[2026-12-03] 채널 제목; rm -rf ~ $(id) 'x' `y`.mp4")
    toks = custom.parse("-i {input} -map 0 -c copy {output}")
    cmd = custom.build(toks, nasty, Path("/recordings/out.mp4.reenc.part"))
    assert cmd == ["-i", str(nasty), "-map", "0", "-c", "copy", "-f", "mp4", "/recordings/out.mp4.reenc.part"]
    assert custom.build(toks, nasty, Path("/r/o.part"), "matroska")[-3:] == ["-f", "matroska", "/r/o.part"]  # MKV 결과


def test_expected_codec():
    assert custom.expected_codec(custom.parse("-i {input} -c copy {output}"), "hevc") == "hevc"
    assert custom.expected_codec(custom.parse("-i {input} -c:v libx264 -c:v hevc_qsv {output}"), "h264") == "hevc"
    assert custom.expected_codec(custom.parse("-i {input} -c:v mpeg4 {output}"), "h264") is None
    assert custom.expected_codec(custom.parse("-i {input} -vf scale=640:-2 {output}"), "h264") is None
    # 입력 앞의 디코더 지정은 결과 코덱으로 치지 않는다
    assert custom.expected_codec(custom.parse("-c:v h264_qsv -i {input} {output}"), "h264") is None


def test_allowed_switch():
    old = os.environ.pop(custom.ALLOW_ENV, None)
    try:
        assert not custom.allowed()
        os.environ[custom.ALLOW_ENV] = "true"
        assert not custom.allowed()
        os.environ[custom.ALLOW_ENV] = "1"
        assert custom.allowed()
    finally:
        os.environ.pop(custom.ALLOW_ENV, None)
        if old is not None:
            os.environ[custom.ALLOW_ENV] = old


if __name__ == "__main__":
    names = [n for n in sorted(globals()) if n.startswith("test_")]
    for n in names:
        globals()[n]()
        print("ok", n)
    print(f"{len(names)}개 통과")
