"""허브와 플랫폼 인스턴스 사이의 접점 형식: 판 번호, 메시지 형식, 요청 서명."""

import ast
import base64
import json
import pickle
from pathlib import Path

import pytest

from live_recorder.core import link

SOURCE = Path(link.__file__)
KEY = link.Secret(b"k" * 32)
OTHER = link.Secret(b"o" * 32)
NOW = 1_800_000_000
REQ = "req_0123456789abcdef"
GEN = link.new_boot(NOW * 10**9)


def report(**over):
    base = dict(link_version=link.LINK_VERSION, features=list(link.FEATURES), platform="chzzk", generation=GEN, seq=3,
                applied_selection=7, selected=True, recording=1, live=2, unfinished=0, extensions=["downloads"],
                enabled_extensions=[], roots=["chzzk"], dot_dirs=[".replay-work"])
    base.update(over)
    return base


def signed(**over):
    args = dict(direction=link.HUB_TO_PLATFORM, platform="chzzk", method="POST", path="/link/file-change?x=1", ts=NOW,
                request_id=REQ, body=b'{"a":1}')
    args.update(over)
    return args


# ---- 한 파일, 표준 라이브러리만 ----

def test_the_contract_is_one_file_that_imports_only_the_standard_library():
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert node.level == 0 and not (node.module or "").startswith("live_recorder"), node.lineno
        elif isinstance(node, ast.Import):
            assert not any(a.name.startswith("live_recorder") for a in node.names), node.lineno
    assert type(link.LINK_VERSION) is int and link.LINK_VERSION >= 1
    assert len(set(link.FEATURES)) == len(link.FEATURES)


def test_every_message_in_the_design_has_a_shape():
    names = {m.name for m in link.MESSAGES}
    assert names == {"state_report", "state_reply", "file_change", "file_change_result", "notice", "notice_accepted",
                     "notice_query", "notice_outcome", "button_press", "button_result", "handoff", "handoff_reply",
                     "archive_query", "archive_page"}
    for m in link.MESSAGES:
        assert m.direction in link.DIRECTIONS, m.name
        assert m.feature == "" or m.feature in link.FEATURES, m.name
        assert len({f.name for f in m.fields}) == len(m.fields), m.name
        for f in m.fields:
            assert f.kind in ("str", "int", "bool", "strs", "enum", "object", "items"), (m.name, f.name)
            assert (f.kind == "enum") == bool(f.choices), (m.name, f.name)
            assert (f.kind in ("object", "items")) == (f.of is not None), (m.name, f.name)
    # 알림 접수 결과는 지금의 notify가 돌려주는 값 그대로다
    result = next(f for f in link.NOTICE_ACCEPTED.fields if f.name == "result")
    assert set(result.choices) == {"queued", "off", "repeat", "full", "limited"}


# ---- 읽기와 만들기 ----

def test_a_message_survives_json_and_unknown_fields_are_ignored():
    sent = link.STATE_REPORT.build(**report())
    got = link.STATE_REPORT.read(json.loads(json.dumps(dict(sent, added_by_a_newer_version={"x": 1}))))
    assert got == sent and "added_by_a_newer_version" not in got
    assert "tools" not in got and "busy_paths" not in got  # 주지 않은 선택 필드는 채워 넣지 않는다
    assert link.STATE_REPORT.read(dict(report(), tools=None)) == sent  # null은 없는 것으로 본다


@pytest.mark.parametrize("change, reason, field", [
    (dict(platform=None), "missing", "platform"),
    (dict(seq="3"), "type", "seq"),
    (dict(seq=True), "type", "seq"),            # 정수 자리에 불리언을 받지 않는다
    (dict(selected=1), "type", "selected"),     # 불리언 자리에 숫자를 받지 않는다
    (dict(recording=-1), "range", "recording"),
    (dict(link_version=0), "range", "link_version"),
    (dict(platform="p" * 33), "too_long", "platform"),
    (dict(roots="chzzk"), "type", "roots"),
    (dict(roots=["a", 2]), "type", "roots[1]"),
    (dict(extensions=["e"] * 65), "too_many", "extensions"),
    (dict(busy_paths=["p"] * (link.MAX_ITEMS + 1)), "too_many", "busy_paths"),
])
def test_bad_fields_are_refused_by_name_without_echoing_the_value(change, reason, field):
    with pytest.raises(link.LinkError) as e:
        link.STATE_REPORT.read(report(**change))
    assert (e.value.reason, e.value.field) == (reason, field)
    with pytest.raises(link.LinkError):
        link.STATE_REPORT.read(["not", "an", "object"])


def test_error_text_never_carries_the_received_value():
    with pytest.raises(link.LinkError) as e:
        link.FILE_CHANGE.read(dict(request_id="r", op="shred-SECRETVALUE", path="a", actor="user"))
    assert e.value.reason == "choice" and "SECRETVALUE" not in str(e.value)
    with pytest.raises(link.LinkError) as e:
        link.NOTICE.read(dict(notice_id="n", title="t" * 301 + "SECRETVALUE", body="b", expires_at=NOW))
    assert e.value.reason == "too_long" and "SECRETVALUE" not in str(e.value)


def test_nested_items_and_enums():
    notice = link.NOTICE.build(notice_id="chzzk:chat:42", title="t", body="b", expires_at=NOW + 600,
                               buttons=[dict(label="확인", value="a1", extra="무시")])
    assert notice["buttons"] == [dict(label="확인", value="a1")]
    with pytest.raises(link.LinkError) as e:
        link.NOTICE.read(dict(notice, buttons=[dict(label="확인")]))
    assert (e.value.reason, e.value.field) == ("missing", "buttons[0].value")
    with pytest.raises(link.LinkError) as e:
        link.NOTICE.read(dict(notice, buttons=[dict(label="x", value="y")] * 9))
    assert e.value.reason == "too_many"
    assert link.FILE_CHANGE_RESULT.read(dict(request_id="r", ok=True, reason=""))["reason"] == ""
    assert link.STATE_REPLY.build(link_version=1, features=[], selected=False, selection=0, others_recording="unknown",
                                  disk_ok=True)["others_recording"] == "unknown"


def test_build_refuses_names_the_shape_does_not_have():
    with pytest.raises(link.LinkError) as e:
        link.HANDOFF.build(key="k", session=1, path="chzzk/a.mp4", kind="recording", sesion=2)
    assert (e.value.reason, e.value.field) == ("unknown", "sesion")


# ---- 판 맞춤 ----

def test_peer_with_the_same_version_shares_the_common_features_in_my_order():
    assert link.check_peer(link.LINK_VERSION, ["notify", "state", "from_the_future"]) == ("state", "notify")
    assert link.check_peer(link.LINK_VERSION, []) == ()


def test_peer_with_another_version_is_refused_with_both_numbers():
    with pytest.raises(link.LinkError) as e:
        link.check_peer(link.LINK_VERSION + 1, list(link.FEATURES))
    assert e.value.reason == "link_version"
    assert str(link.LINK_VERSION) in str(e.value) and str(link.LINK_VERSION + 1) in str(e.value)
    for version, features in ((True, []), ("1", []), (link.LINK_VERSION, "state"), (link.LINK_VERSION, [1])):
        with pytest.raises(link.LinkError) as e:
            link.check_peer(version, features)
        assert e.value.reason == "type"


# ---- 요청 서명 ----

def test_a_signed_request_verifies_once():
    guard = link.OnceGuard()
    sig = link.sign(KEY, **signed())
    assert sig.startswith(link.SIGNATURE_PREFIX) and len(sig) == len(link.SIGNATURE_PREFIX) + 64
    link.verify(KEY, sig, **signed(), version=link.LINK_VERSION, now=NOW + 5, guard=guard)
    with pytest.raises(link.LinkError) as e:  # 같은 요청을 다시 받지 않는다
        link.verify(KEY, sig, **signed(), version=link.LINK_VERSION, now=NOW + 6, guard=guard)
    assert e.value.reason == "reused"


def test_a_peer_on_another_version_is_authenticated_first_then_refused_by_version():
    """판이 다른 상대의 요청도 서명으로 진짜인지 가린 뒤에 판 불일치로 답한다(서명 오류로 뭉개지 않는다)."""
    newer = link.LINK_VERSION + 1
    sig = link.sign(KEY, **signed(), version=newer)
    assert sig != link.sign(KEY, **signed())  # 밝힌 판도 서명에 묶인다
    link.verify(KEY, sig, **signed(), version=newer, now=NOW, guard=link.OnceGuard())  # 서명은 통과한다
    with pytest.raises(link.LinkError) as e:
        link.check_peer(newer, list(link.FEATURES))
    assert e.value.reason == "link_version"
    with pytest.raises(link.LinkError) as e:  # 판을 속여 밝히면 서명이 맞지 않는다
        link.verify(KEY, sig, **signed(), version=link.LINK_VERSION, now=NOW, guard=link.OnceGuard())
    assert e.value.reason == "signature"
    for bad in ("1", True, 0, None):
        with pytest.raises(link.LinkError) as e:
            link.verify(KEY, sig, **signed(), version=bad, now=NOW, guard=link.OnceGuard())
        assert (e.value.reason, e.value.field) == ("type", "link_version")


@pytest.mark.parametrize("change", [
    dict(direction=link.PLATFORM_TO_HUB),      # 반대 방향
    dict(platform="youtube"),                  # 다른 플랫폼
    dict(method="DELETE"),
    dict(path="/link/file-change?x=2"),        # 질의 문자열까지 서명한다
    dict(ts=NOW + 1),
    dict(request_id="req_fedcba9876543210"),
    dict(body=b'{"a":2}'),
])
def test_any_changed_part_breaks_the_signature(change):
    sig = link.sign(KEY, **signed())
    with pytest.raises(link.LinkError) as e:
        link.verify(KEY, sig, **signed(**change), version=link.LINK_VERSION, now=NOW, guard=link.OnceGuard())
    assert e.value.reason == "signature"


def test_another_platforms_secret_does_not_pass_and_a_bad_request_is_not_remembered():
    guard = link.OnceGuard()
    forged = link.sign(OTHER, **signed())
    with pytest.raises(link.LinkError) as e:
        link.verify(KEY, forged, **signed(), version=link.LINK_VERSION, now=NOW, guard=guard)
    assert e.value.reason == "signature"
    for bad in (None, "", "v1=", 123, link.sign(KEY, **signed())[:-1]):
        with pytest.raises(link.LinkError):
            link.verify(KEY, bad, **signed(), version=link.LINK_VERSION, now=NOW, guard=guard)
    # 서명이 틀린 요청은 번호를 기억하지 않으므로 진짜 요청이 뒤에 와도 받는다
    link.verify(KEY, link.sign(KEY, **signed()), **signed(), version=link.LINK_VERSION, now=NOW, guard=guard)


def test_time_outside_the_window_is_refused_and_not_remembered():
    guard = link.OnceGuard()
    sig = link.sign(KEY, **signed())
    for now in (NOW + link.SKEW_SECONDS + 1, NOW - link.SKEW_SECONDS - 1):
        with pytest.raises(link.LinkError) as e:
            link.verify(KEY, sig, **signed(), version=link.LINK_VERSION, now=now, guard=guard)
        assert e.value.reason == "time"
    link.verify(KEY, sig, **signed(), version=link.LINK_VERSION, now=NOW + link.SKEW_SECONDS, guard=guard)  # 끝 값은 받는다
    with pytest.raises(link.LinkError) as e:
        link.verify(KEY, sig, **signed(ts=str(NOW)), version=link.LINK_VERSION, now=NOW, guard=guard)
    assert e.value.reason == "time"


def test_once_guard_forgets_only_what_the_time_check_already_refuses():
    guard = link.OnceGuard()
    assert guard.claim(link.HUB_TO_PLATFORM, "chzzk", REQ, NOW, NOW)
    assert not guard.claim(link.HUB_TO_PLATFORM, "chzzk", REQ, NOW, NOW + 2 * link.SKEW_SECONDS)  # 아직 기억한다
    assert guard.claim(link.HUB_TO_PLATFORM, "youtube", REQ, NOW, NOW)   # 플랫폼이 다르면 다른 요청이다
    assert guard.claim(link.PLATFORM_TO_HUB, "chzzk", REQ, NOW, NOW)     # 방향이 다르면 다른 요청이다
    assert guard.claim(link.HUB_TO_PLATFORM, "chzzk", REQ, NOW + 500, NOW + 500)  # 시각 검사에 걸릴 만큼 지나면 잊는다


def test_once_guard_fails_closed_when_full():
    guard = link.OnceGuard(capacity=2)
    assert guard.claim(link.HUB_TO_PLATFORM, "chzzk", "a" * 16, NOW, NOW)
    assert guard.claim(link.HUB_TO_PLATFORM, "chzzk", "b" * 16, NOW, NOW)
    assert not guard.claim(link.HUB_TO_PLATFORM, "chzzk", "c" * 16, NOW, NOW)
    with pytest.raises(link.LinkError) as e:
        link.verify(KEY, link.sign(KEY, **signed()), **signed(), version=link.LINK_VERSION, now=NOW, guard=guard)
    assert e.value.reason == "reused"


@pytest.mark.parametrize("change, reason", [
    (dict(direction="hub>hub"), "direction"),
    (dict(platform="Chzzk"), "platform"),
    (dict(platform="a\nb"), "platform"),
    (dict(method="post"), "method"),
    (dict(path="link/x"), "path"),
    (dict(path="/a\nb"), "path"),
    (dict(ts=0), "time"),
    (dict(ts=True), "time"),
    (dict(request_id="short"), "request_id"),
    (dict(request_id="a" * 15 + "\n"), "request_id"),
    (dict(body="text"), "body"),
])
def test_malformed_parts_are_refused_before_signing(change, reason):
    with pytest.raises(link.LinkError) as e:
        link.sign(KEY, **signed(**change))
    assert e.value.reason == reason


def test_secret_is_long_enough_and_never_shows():
    for short in (b"", b"k" * 31, "k" * 32, None):
        with pytest.raises(link.LinkError) as e:
            link.Secret(short)
        assert e.value.reason == "secret"
    marker = "S3CRET-" + "x" * 40
    secret = link.Secret.from_text(f"  {marker}\n")
    assert link.sign(secret, **signed()) == link.sign(link.Secret(marker.encode()), **signed())  # 앞뒤 공백은 뗀다
    assert marker not in repr(secret) and marker not in str(secret) and marker not in f"{[secret]}"
    with pytest.raises(TypeError):
        pickle.dumps(secret)
    assert not hasattr(secret, "__dict__")
    sig = link.sign(secret, **signed())
    with pytest.raises(link.LinkError) as e:
        link.verify(secret, sig[:-2] + "00", **signed(), version=link.LINK_VERSION, now=NOW, guard=link.OnceGuard())
    assert marker not in str(e.value) and sig[len(link.SIGNATURE_PREFIX):] not in str(e.value)


# ---- 넘김 서명: 허브가 화면·API 요청을 플랫폼으로 넘길 때 ----

BOOT = "1800000000000000000.0123456789abcdef"
NEWER_BOOT = "1800000000500000000.fedcba9876543210"
IDENT = link.pack_identity(link.IDENTITY.build(auth="session", prefix="/p/chzzk", client="10.0.0.9"))


def fwd(**over):
    args = dict(platform="chzzk", method="POST", target=b"/api/channels?x=1", ts=NOW, boot=BOOT, seq=1, identity=IDENT,
                body=b'{"a":1}', headers=((b"content-type", b"application/json"), (b"range", b"bytes=0-1")))
    args.update(over)
    return args


def fguard(**over):
    return link.ForwardGuard(**{"not_before": NOW - 1000, **over})


def check_forward(guard, now=NOW, sig=..., **over):
    args = fwd(**over)
    link.verify_forward(KEY, link.sign_forward(KEY, **args) if sig is ... else sig, **args,
                        version=link.LINK_VERSION, now=now, guard=guard)


def test_forward_is_a_feature_and_the_report_can_carry_extra_key_permissions():
    assert link.FORWARD in link.FEATURES
    assert link.STATE_REPORT.read(report(key_extras=["chat_read"]))["key_extras"] == ["chat_read"]
    assert "key_extras" not in link.STATE_REPORT.read(report())  # 선택 필드라 판은 그대로다


def test_a_forwarded_request_verifies_once():
    guard = fguard()
    sig = link.sign_forward(KEY, **fwd())
    assert sig.startswith(link.SIGNATURE_PREFIX) and len(sig) == len(link.SIGNATURE_PREFIX) + 64
    check_forward(guard)
    with pytest.raises(link.LinkError) as e:
        check_forward(guard, now=NOW + 1)
    assert e.value.reason == "reused"


@pytest.mark.parametrize("change", [
    dict(platform="youtube"),
    dict(method="DELETE"),
    dict(target=b"/api/channels?x=2"),          # 질의 문자열까지 묶는다
    dict(target=b"/api/channels"),
    dict(ts=NOW + 1),
    dict(boot=NEWER_BOOT),
    dict(seq=2),
    dict(identity=link.pack_identity(dict(auth="view", prefix="/p/chzzk", client="10.0.0.9"))),
    dict(body=b'{"a":2}'),
    dict(headers=((b"content-type", b"text/plain"), (b"range", b"bytes=0-1"))),
    dict(headers=((b"content-type", b"application/json"),)),
    dict(headers=((b"content-type", b"application/json"), (b"range", b"bytes=0-1"), (b"accept", b""))),
])
def test_any_changed_part_breaks_the_forward_signature(change):
    sig = link.sign_forward(KEY, **fwd())
    with pytest.raises(link.LinkError) as e:
        check_forward(fguard(), sig=sig, **change)
    assert e.value.reason == "signature"


def test_the_signed_headers_have_one_shape():
    """이름의 대소문자와 온 순서는 상관없고, 허용 목록 밖의 머리글은 묶지 않는다. 같은 이름이 둘이면 서명하지 않는다.
    값의 경계가 흔들리지 않는다(한 값에 다음 줄처럼 보이는 글을 넣어도 두 머리글과 다르다)."""
    base = link.sign_forward(KEY, **fwd())
    same = ((b"Range", b"bytes=0-1"), (b"x-other", b"1"), (b"Content-Type", b"application/json"))
    assert link.sign_forward(KEY, **fwd(headers=same)) == base
    one = link.sign_forward(KEY, **fwd(headers=((b"accept", b"a\naccept-language:1:b"),)))
    two = link.sign_forward(KEY, **fwd(headers=((b"accept", b"a"), (b"accept-language", b"b"))))
    assert one != two
    assert link.sign_forward(KEY, **fwd(headers=())) != link.sign_forward(KEY, **fwd(headers=((b"accept", b""),)))
    # 없음을 나타내는 표시와 같은 글자의 값도 없음과 다르다
    assert link.sign_forward(KEY, **fwd(headers=())) != link.sign_forward(KEY, **fwd(headers=((b"accept", b"-"),)))
    with pytest.raises(link.LinkError) as e:
        link.sign_forward(KEY, **fwd(headers=((b"range", b"1"), (b"Range", b"1"))))
    assert e.value.reason == "headers"


def test_forward_and_control_signatures_cannot_stand_in_for_each_other():
    """같은 비밀로 만든 제어 접점의 서명을 넘김 서명 자리에 넣어도(또는 반대로) 통과하지 않는다."""
    control = link.sign(KEY, direction=link.HUB_TO_PLATFORM, platform="chzzk", method="POST", path="/api/channels?x=1",
                        ts=NOW, request_id=REQ, body=b'{"a":1}')
    with pytest.raises(link.LinkError) as e:
        check_forward(fguard(), sig=control)
    assert e.value.reason == "signature"
    with pytest.raises(link.LinkError) as e:
        link.verify(KEY, link.sign_forward(KEY, **fwd()), direction=link.HUB_TO_PLATFORM, platform="chzzk", method="POST",
                    path="/api/channels?x=1", ts=NOW, request_id=REQ, body=b'{"a":1}', version=link.LINK_VERSION, now=NOW,
                    guard=link.OnceGuard())
    assert e.value.reason == "signature"


def test_a_long_target_is_signed_by_its_hash():
    """파일 경로나 긴 질의는 제어 접점의 2,048자 한도를 넘는다. 넘김은 해시로 묶어 길이에 걸리지 않는다."""
    long = b"/api/files/download?path=" + b"a" * 6000
    check_forward(fguard(), target=long)
    with pytest.raises(link.LinkError) as e:
        check_forward(fguard(), sig=link.sign_forward(KEY, **fwd(target=long)), target=long + b"b")
    assert e.value.reason == "signature"


def test_a_bad_forward_signature_or_time_leaves_the_guard_untouched():
    guard = fguard()
    for bad in (None, "", "v1=", 123, link.sign_forward(OTHER, **fwd(seq=5))):
        with pytest.raises(link.LinkError) as e:
            check_forward(guard, sig=bad, seq=5)
        assert e.value.reason == "signature"
    for now in (NOW + link.SKEW_SECONDS + 1, NOW - link.SKEW_SECONDS - 1):
        with pytest.raises(link.LinkError) as e:
            check_forward(guard, now=now, seq=5)
        assert e.value.reason == "time"
    with pytest.raises(link.LinkError) as e:  # 서명이 맞아도 기동 번호만 새것인 틀린 시각의 요청이 창을 갈아 끼우지 못한다
        check_forward(guard, now=NOW + 500, boot=NEWER_BOOT, seq=1)
    assert e.value.reason == "time"
    check_forward(guard, seq=5)               # 진짜 요청은 그 뒤에도 받는다
    check_forward(guard, now=NOW + link.SKEW_SECONDS, seq=6)  # 끝 값은 받는다


def test_sequence_window_takes_each_number_once_in_any_order():
    guard = fguard(window=8)
    for seq in (10, 12, 11, 5, 6):            # 늦게 온 것도 창 안이면 한 번은 받는다
        check_forward(guard, seq=seq)
    for seq in (10, 12, 11, 5, 6):
        with pytest.raises(link.LinkError) as e:
            check_forward(guard, seq=seq)
        assert e.value.reason == "reused"
    with pytest.raises(link.LinkError) as e:  # 창(가장 큰 번호에서 8개)보다 오래된 번호는 받았는지 알 수 없으므로 받지 않는다
        check_forward(guard, seq=4)
    assert e.value.reason == "reused"
    check_forward(guard, seq=20)              # 창이 밀리면
    for seq in (12, 11):                      # 밀려난 번호는 다시 와도 받지 않는다
        with pytest.raises(link.LinkError):
            check_forward(guard, seq=seq)
    check_forward(guard, seq=13)


def test_the_guard_never_fills_up():
    """요청 번호를 기억하는 방식(2만 개)과 달리, 아무리 많이 받아도 다음 요청을 받는다."""
    guard = fguard(window=64)
    for seq in range(1, 5001):
        assert guard.claim(BOOT, seq, NOW, NOW) is None
    assert guard.claim(BOOT, 5000, NOW, NOW) == "reused"
    assert guard.claim(BOOT, 5001, NOW, NOW) is None
    assert link.FORWARD_WINDOW >= 4096
    for bad in ("nope", "", None, 7):            # 꼴이 틀린 기동 번호는 받지 않고, 기억도 바꾸지 않는다
        assert guard.claim(bad, 6000, NOW, NOW) == "boot"
    assert guard.claim(BOOT, 5002, NOW, NOW) is None


def test_a_jump_far_past_the_window_keeps_only_the_new_number():
    """받는 쪽이 다시 뜨면 첫 요청의 순번은 허브가 그동안 센 만큼 크다. 창을 통째로 건너뛰어도 그 번호 하나만 받은 것으로 남는다."""
    guard = fguard(window=8)
    assert guard.claim(BOOT, 3, NOW, NOW) is None
    assert guard.claim(BOOT, 10 ** 12, NOW, NOW) is None
    assert guard._bits == 1
    assert guard.claim(BOOT, 10 ** 12, NOW, NOW) == "reused"
    assert guard.claim(BOOT, 10 ** 12 - 1, NOW, NOW) is None       # 창 안의 앞 번호는 아직 받지 않았다
    assert guard.claim(BOOT, 3, NOW, NOW) == "reused"
    fresh = fguard()                                               # 기본 창에서도 첫 요청이 큰 번호일 수 있다
    assert fresh.claim(BOOT, 2 ** 62, NOW, NOW) is None and fresh._bits == 1


def test_a_key_identity_names_its_key_and_other_identities_carry_no_key():
    key = dict(auth="key", prefix="/p/chzzk", client="10.0.0.9", key_id="k1", key_name="아카이브", key_prefix="vr_ab",
               key_scope="view")
    assert link.unpack_identity(link.pack_identity(key)) == key
    for missing in ("key_id", "key_name", "key_prefix", "key_scope"):
        for broken in ({k: v for k, v in key.items() if k != missing}, {**key, missing: ""}):
            if missing == "key_scope" and broken.get(missing) == "":
                continue                                           # 빈 값은 고를 수 있는 값이 아니라 형식에서 먼저 걸린다
            with pytest.raises(link.LinkError) as e:
                link.pack_identity(broken)
            assert (e.value.reason, e.value.field) == ("missing", missing)
    for auth in ("session", "view"):
        for extra in (dict(key_id="k1"), dict(key_scope="operate"), dict(key_extras=["chat_read"]), dict(wait_write_ms=0)):
            with pytest.raises(link.LinkError) as e:
                link.pack_identity({**dict(auth=auth, prefix="/p/chzzk", client="10.0.0.9"), **extra})
            assert e.value.reason == "unexpected"
    # 받는 쪽도 같은 규칙으로 읽는다
    raw = base64.urlsafe_b64encode(json.dumps(dict(auth="key", prefix="/p/chzzk", client="c")).encode()).decode().rstrip("=")
    with pytest.raises(link.LinkError) as e:
        link.unpack_identity(raw)
    assert e.value.reason == "missing"


def test_a_newer_hub_boot_replaces_the_old_one_and_the_old_one_is_refused():
    assert link.boot_start(BOOT) == 1800000000000000000
    assert link.boot_start("nope") is None and link.boot_start(None) is None
    guard = fguard()
    check_forward(guard, seq=7)
    check_forward(guard, now=NOW + 5, ts=NOW + 5, boot=NEWER_BOOT, seq=1)   # 허브가 다시 떴다: 순번이 1부터라도 받는다
    with pytest.raises(link.LinkError) as e:                                # 옛 기동 번호의 요청은 새 번호여도 받지 않는다
        check_forward(guard, now=NOW + 6, ts=NOW + 6, seq=8)
    assert e.value.reason == "boot"
    with pytest.raises(link.LinkError) as e:
        check_forward(guard, now=NOW + 6, ts=NOW + 5, boot=NEWER_BOOT, seq=1)
    assert e.value.reason == "reused"


def test_an_older_boot_is_taken_only_after_the_current_one_went_quiet():
    """허브 호스트의 시계가 뒤로 간 채 다시 뜬 경우. 지금 기동 번호의 마지막 요청이 시각 검사에 걸릴 만큼 지난 뒤에만 갈아탄다."""
    guard = fguard()
    check_forward(guard, ts=NOW, boot=NEWER_BOOT, seq=3)
    quiet = NOW + 2 * link.SKEW_SECONDS
    with pytest.raises(link.LinkError) as e:
        check_forward(guard, now=quiet, ts=quiet, boot=BOOT, seq=1)
    assert e.value.reason == "boot"
    check_forward(guard, now=quiet + 1, ts=quiet + 1, boot=BOOT, seq=1)
    with pytest.raises(link.LinkError) as e:  # 갈아탄 뒤 옛 요청을 다시 보내면: 번호는 더 새 기동이지만 시각 검사에 걸린다
        check_forward(guard, now=quiet + 2, ts=NOW, boot=NEWER_BOOT, seq=3)
    assert e.value.reason == "time"


def test_requests_signed_before_this_process_started_are_refused():
    """받는 쪽이 다시 뜨면 창을 잃는다. 뜨기 전에 서명된 요청을 받지 않아 그 틈의 재사용을 막는다."""
    guard = link.ForwardGuard(not_before=NOW)
    with pytest.raises(link.LinkError) as e:
        check_forward(guard, now=NOW + 1, ts=NOW - 1)
    assert e.value.reason == "time"
    check_forward(guard, now=NOW + 1, ts=NOW)


@pytest.mark.parametrize("change, reason", [
    (dict(platform="Chzzk"), "platform"),
    (dict(method="post"), "method"),
    (dict(target="/api/x"), "target"),
    (dict(target=b"api/x"), "target"),
    (dict(target=b"/a\nb"), "target"),
    (dict(target=b"/a b"), "target"),
    (dict(ts=True), "time"),
    (dict(boot="1800000000000000000"), "boot"),
    (dict(boot="x.0123456789abcdef"), "boot"),
    (dict(boot=BOOT + "\n"), "boot"),
    (dict(seq=0), "seq"),
    (dict(seq=True), "seq"),
    (dict(seq=2 ** 63), "seq"),
    (dict(identity="a b"), "identity"),
    (dict(identity=""), "identity"),
    (dict(identity="a" * (link.MAX_IDENTITY + 1)), "identity"),
    (dict(body="text"), "body"),
])
def test_malformed_forward_parts_are_refused_before_signing(change, reason):
    with pytest.raises(link.LinkError) as e:
        link.sign_forward(KEY, **fwd(**change))
    assert e.value.reason == reason


def test_identity_packs_into_one_header_value_and_reads_back():
    data = link.IDENTITY.build(auth="key", prefix="/p/chzzk", client="2001:db8::1", key_id="k1", key_name="아카이브 스크립트",
                               key_prefix="vr_abcd", key_scope="operate", key_extras=["chat_read"], wait_read_ms=0,
                               wait_write_ms=1500)
    text = link.pack_identity(data)
    assert text.isascii() and not set(text) & set("=+/ \r\n,;")   # 머리글 하나에 그대로 들어가는 글자만
    assert link.unpack_identity(text) == data
    raw = base64.urlsafe_b64encode(json.dumps({**data, "later": 1}).encode()).decode().rstrip("=")
    assert link.unpack_identity(raw) == data                               # 모르는 필드는 무시한다
    assert link.pack_identity(dict(reversed(list(data.items())))) == text          # 같은 내용은 같은 글이다


@pytest.mark.parametrize("text, reason", [
    ("", "identity"),
    ("!!!", "identity"),
    ("a" * 5, "identity"),                       # base64url이 아니다
    ("eyJh", "identity"),                        # 잘린 JSON
    ("W10", "type"),                             # 목록
    ("e30", "missing"),                          # 빈 객체
])
def test_bad_identity_is_refused(text, reason):
    with pytest.raises(link.LinkError) as e:
        link.unpack_identity(text)
    assert e.value.reason == reason
    with pytest.raises(link.LinkError):
        link.unpack_identity(None)


def test_an_identity_longer_than_the_limit_is_refused_even_when_it_would_read():
    body = json.dumps(dict(auth="session", prefix="/p/chzzk", client="10.0.0.9")) + " " * 3200  # 뒤 공백은 JSON이 받아 준다
    text = base64.urlsafe_b64encode(body.encode()).decode().rstrip("=")
    assert len(text) > link.MAX_IDENTITY
    with pytest.raises(link.LinkError) as e:
        link.unpack_identity(text)
    assert e.value.reason == "identity"
    assert link.unpack_identity(base64.urlsafe_b64encode(body[:-3000].encode()).decode().rstrip("="))["auth"] == "session"


def test_identity_refuses_values_outside_its_shape_without_echoing_them():
    for bad in (dict(auth="admin"), dict(prefix="p/chzzk"), dict(prefix="/p/chzzk/"), dict(prefix="/p/Chzzk"),
                dict(key_scope="root"), dict(wait_read_ms=-1), dict(client="x" * 65)):
        data = {**dict(auth="key", prefix="/p/chzzk", client="10.0.0.9", key_id="k1", key_name="n", key_prefix="vr_ab",
                       key_scope="view"), **bad}
        with pytest.raises(link.LinkError) as e:
            link.pack_identity(data)
        assert str(next(iter(bad.values()))) not in str(e.value) or len(str(next(iter(bad.values())))) < 3


def test_request_cannot_be_used_as_a_reply():
    with pytest.raises(link.LinkError, match="signature"):
        link.verify(KEY, link.sign(KEY, **signed()), **signed(), version=link.LINK_VERSION,
                    now=NOW, guard=link.OnceGuard(), reply=True)


def test_control_fields_for_hub_services():
    stamp = dict(dev=1, ino=2, size=3, mtime_ns=4)
    for op in ("reserve", "release", "publish", "replace"):
        change = dict(request_id=REQ, actor="reencode", op=op, path="p/source", dest="p/final",
                      expected=stamp, reservation_id="job")
        if op in ("publish", "replace"):
            change.update(inbox="p/.reencode-inbox/result", result_expected=stamp)
        assert link.FILE_CHANGE.build(**change) == change
    with pytest.raises(link.LinkError, match="missing"):
        link.FILE_CHANGE.build(**dict(change, expected={"dev": 1}))
    assert link.FILE_CHANGE.build(request_id=REQ, actor="archive", op="delete", path="p/file", expected=stamp,
                                  delete_mode="permanent")["expected"] == stamp
    assert link.HANDOFF.build(key="k", session=2, path="p/file", kind="recording", size=3, mtime_ns=4)["size"] == 3
    notice = dict(notice_id=REQ, event="start", channel_id="c", title="t", body="", expires_at=NOW,
                  rate=[dict(seconds=60, count=5)], remaining_ms=123)
    assert link.NOTICE.build(**notice) == notice
    assert link.NOTICE_OUTCOME.build(notice_id=REQ, outcome="limited")["outcome"] == "limited"
    assert link.STATE_REPORT.build(**report(activity_count=1))["activity_count"] == 1
    values = dict(link_version=1, features=[], selected=False, selection=0, others_recording="unknown",
                  disk_ok=True, others_reserved_bytes=2, platform_count=3, notify_enabled=True,
                  fm_enabled=True, fm_readonly=True, fm_roots=[], fm_show_hidden=False,
                  fm_trash=False, fm_zip_max_gib=1, dotdir_quarantine_enabled=False)
    assert link.STATE_REPLY.build(**values) == values


def test_control_routes_are_unambiguous_and_cover_all_messages():
    messages = []
    for path, route in link.ROUTES.items():
        assert path.startswith("/internal/link/") and "?" not in path
        assert route.direction == route.request.direction != route.reply.direction
        assert route.feature in link.FEATURES
        assert route.feature == (route.request.feature or "state") == (route.reply.feature or "state")
        messages.extend((route.request, route.reply))
    assert sorted(m.name for m in messages) == sorted(m.name for m in link.MESSAGES)


def test_notice_age_is_optional_and_counts_elapsed_milliseconds():
    fields = dict(notice_id="n", title="t", body="b", expires_at=NOW)
    assert "age_ms" not in link.NOTICE.build(**fields)
    for age in (0, 12000):
        assert link.NOTICE.build(**fields, remaining_ms=1, age_ms=age)["age_ms"] == age
    for age in (-1, True, 1.5):
        with pytest.raises(link.LinkError, match="age_ms"):
            link.NOTICE.read(dict(fields, age_ms=age))


def test_extension_button_value_round_trips_at_full_length():
    value = "x" * 40
    button = link.NOTICE_BUTTON.build(label="확인", value=value)
    press = dict(press_id=REQ, extension="demo", pressed_at=NOW)
    assert link.BUTTON_PRESS.build(**press, value=button["value"])["value"] == value
    for schema, data in ((link.NOTICE_BUTTON, button), (link.BUTTON_PRESS, press)):
        with pytest.raises(link.LinkError, match="too_long"):
            schema.read(dict(data, value=value + "x"))
        with pytest.raises(link.LinkError, match="missing"):
            schema.read(dict({k: v for k, v in data.items() if k != "value"}, ref="hub-ref"))
