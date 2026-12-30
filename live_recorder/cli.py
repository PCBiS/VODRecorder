"""명령줄.

    python -m live_recorder --data-dir D --record-root R serve
    python -m live_recorder ... channel add <채널ID> --name 이름 --dir 폴더
    python -m live_recorder ... start|stop <채널ID>
    python -m live_recorder ... status | sessions | settings show|set | cookie set|status|clear
"""

from __future__ import annotations

import argparse
from pathlib import Path
import asyncio
import getpass
import json
import sys
import time

import os

from .core import apikeys, installed, logs, roles, secretstore
from .core import store as st
from .core.config import HUB_SETTING_TYPES, AppConfig, ConfigError, Settings
from .core.locks import InstanceLock, StartupError
from .instance import scope
from .platforms import credentials, registry


def _store(cfg: AppConfig) -> st.Store:
    cfg.instance_dir.mkdir(parents=True, exist_ok=True)
    st.reserve_dirs(cfg.data_dir, cfg.log_dir)
    if cfg.platform:
        st.reserve_tree(cfg.data_dir / "hub")
    return st.Store(cfg.db_path, cfg.record_root, None if cfg.attached else cfg.telegram_path)


def _control(cfg: AppConfig, store: st.Store, channel_id: str, action: str, wait: float = 15.0) -> int:
    if store.get_channel(channel_id) is None:
        print("없는 채널입니다", file=sys.stderr)
        return 1
    if not InstanceLock.held(cfg.lock_path):
        print("서버(serve)가 돌고 있지 않습니다", file=sys.stderr)
        return 1
    cid = store.push_control(channel_id, action)
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        row = store.get_control(cid)
        if row and row["done_at"]:
            print(row["result"])
            return 0
        time.sleep(0.2)
    print("요청을 넣었지만 서버가 아직 답하지 않았습니다", file=sys.stderr)
    return 1


def _prepare(cfg: AppConfig) -> int | None:
    """저장 위치를 만들고(없으면, 0700) 꼭 필요한 것을 본다. 모자라면 까닭을 알리고 뜨지 않는다."""
    from . import doctor

    for path in (cfg.data_dir, cfg.instance_dir, cfg.log_dir, cfg.instance_log_dir, cfg.record_root):
        try:
            Path(path).mkdir(parents=True, exist_ok=True)
        except OSError:
            pass  # 아래 점검이 까닭을 알린다
    problems = doctor.startup_problems(cfg, tools=not cfg.hub)
    if problems:
        print("기동 실패: 꼭 필요한 것이 없습니다. `vod-recorder doctor`로 자세히 볼 수 있습니다.", file=sys.stderr)
        for line in problems:
            print(f"  - {line}", file=sys.stderr)
        return 2
    return None


def cmd_serve(cfg: AppConfig, args: argparse.Namespace) -> int:
    # 녹화 엔진은 녹화하는 명령에서만 불러온다(허브 프로세스에 올라오지 않게)
    from .recording.engine import Engine

    failed = _prepare(cfg)
    if failed is not None:
        return failed
    logs.setup(cfg.instance_log_dir, console=not args.quiet, filename=cfg.log_filename, platform=cfg.platform)
    try:
        asyncio.run(Engine(cfg).serve())
    except (StartupError, st.StoreError, ConfigError) as e:
        print(f"기동 실패: {e}", file=sys.stderr)
        return 2
    return 0


def _hub_web(cfg: AppConfig, args: argparse.Namespace) -> int:
    """허브 역할의 web: 플랫폼의 상태 보고를 받는다. 녹화 엔진과 플랫폼 코드는 띄우지 않는다."""
    from .hub import app as hub_app
    from .hub.store import HubStoreError

    try:
        peers = hub_app.read_peers()  # 설정이 틀리면 폴더를 만들기 전에 끝낸다
    except ConfigError as e:
        print(f"기동 실패: {e}", file=sys.stderr)
        return 2
    failed = _prepare(cfg)
    if failed is not None:
        return failed
    logs.setup(cfg.instance_log_dir, console=not args.quiet, filename=cfg.log_filename, platform=cfg.platform)
    try:
        hub_app.run(cfg, peers, args.host, args.port)
    except (StartupError, HubStoreError, ConfigError) as e:
        print(f"기동 실패: {e}", file=sys.stderr)
        return 2
    return 0


def cmd_web(cfg: AppConfig, args: argparse.Namespace) -> int:
    if cfg.hub:
        return _hub_web(cfg, args)
    from . import web

    failed = _prepare(cfg)
    if failed is not None:
        return failed
    logs.setup(cfg.instance_log_dir, console=not args.quiet, filename=cfg.log_filename, platform=cfg.platform)
    if not cfg.attached and not secretstore.account_exists(cfg.account_path) and not os.environ.get("LIVE_RECORDER_ADMIN_USER"):
        # 계정이 없으면 보기 전용 모드로 뜬다. 녹화는 그대로 한다
        print("관리자 계정이 없어 보기 전용 모드로 뜹니다. 웹의 첫 설정 화면(/setup)에서 설정 코드로 계정을 만드십시오", file=sys.stderr)
    try:
        web.run(cfg, args.host, args.port)
    except (StartupError, st.StoreError, secretstore.AccountError, ConfigError) as e:
        print(f"기동 실패: {e}", file=sys.stderr)
        return 2
    return 0


def cmd_doctor(cfg: AppConfig, args: argparse.Namespace) -> int:
    """실행 환경 점검. 꼭 필요한 것이 모자라면 1."""
    from . import PROGRAM_NAME, __version__, doctor

    # 역할을 밝히지 않은 web이 실행기인 설치본이면 실행기로 뜰 때 필요한 것을 본다
    launcher = not roles.specified(None, os.environ) and roles.default_server().kind == roles.SUPERVISOR
    checks, code = doctor.run(cfg, args.host, args.port, launcher=launcher)
    print(f"{PROGRAM_NAME} {__version__} 점검")
    for c in checks:
        print(c.line())
    print("꼭 필요한 것이 모두 있습니다." if code == 0 else "꼭 필요한 것이 모자랍니다. 위의 고치는 방법을 따라 주십시오.")
    return code


def cmd_compare(cfg: AppConfig | None, args: argparse.Namespace) -> int:
    """다른 녹화 프로그램이 만든 파일과 새 녹화 파일 비교. 두 파일을 읽기만 한다."""
    from . import compare

    ffprobe = cfg.ffprobe if cfg else os.environ.get("LIVE_RECORDER_FFPROBE", "ffprobe")
    try:
        result = compare.compare(Path(args.baseline), Path(args.new), cfg, ffprobe, args.rewind, args.full)
    except (OSError, ValueError) as e:
        print(f"비교 실패: {e}", file=sys.stderr)
        return 2
    print(compare.to_json(result) if args.json else compare.render(result))
    return 0 if result["pass"] else 1


def cmd_diagnostics(cfg: AppConfig, args: argparse.Namespace) -> int:
    """진단팩을 로그 폴더 아래에 만든다. 외부로 보내지 않는다."""
    from . import diagnostics

    path = diagnostics.create(cfg, args.symptom)
    print(f"진단팩: {path} ({path.stat().st_size} 바이트)")
    return 0


def cmd_migrate(cfg: AppConfig, args: argparse.Namespace) -> int:
    """MIG. 기존 설정 이전. 기본은 미리 보기다."""
    from .migrate import MigrationError, run

    try:
        print(run(cfg, args.source, args.map or [], args.apply))
    except MigrationError as e:
        print(f"멈춤: {e}", file=sys.stderr)
        return 2
    return 0


def cmd_account(cfg: AppConfig, args: argparse.Namespace) -> int:
    """비밀번호는 인자로 받지 않는다. 입력을 받기 전에 규칙을 알려 준다."""
    if cfg.attached:
        raise ConfigError("허브에 연결된 동안에는 관리자 계정을 허브에서 다룹니다")
    if args.action in ("create", "passwd"):
        print(secretstore.PASSWORD_RULE, file=sys.stderr)
    if args.action == "create":
        secretstore.check_username(args.username)  # 비밀번호를 받기 전에 이름부터 확인한다
        if secretstore.account_exists(cfg.account_path):
            raise secretstore.AccountError("관리자 계정이 이미 있습니다")
        if sys.stdin.isatty():
            password = getpass.getpass("비밀번호: ")
            if getpass.getpass("한 번 더: ") != password:
                raise ConfigError("비밀번호가 서로 다릅니다")
        else:
            password = sys.stdin.readline().rstrip("\n")
        secretstore.create_account(cfg.account_path, args.username, password)
        secretstore.clear_setup_code(cfg.setup_code_path)  # 계정이 생기면 첫 설정 코드는 지운다
        print("관리자 계정을 만들었습니다")
    elif args.action == "passwd":
        if sys.stdin.isatty():
            password = getpass.getpass("새 비밀번호: ")
            if getpass.getpass("한 번 더: ") != password:
                raise ConfigError("비밀번호가 서로 다릅니다")
        else:
            password = sys.stdin.readline().rstrip("\n")
        secretstore.change_password(cfg.account_path, password)
        print("비밀번호를 바꿨습니다. 열려 있던 웹 세션은 모두 끊깁니다")
    elif args.action == "delete":
        secretstore.remove(cfg.account_path)
        revoked = apikeys.KeyStore(cfg.api_keys_path).revoke_all()  # 계정을 지우면 접근 키도 모두 폐기한다
        print("관리자 계정을 지웠습니다. 웹은 보기 전용이 되고, 첫 설정 화면(/setup)에서 새 계정을 만들 수 있습니다. "
              "설정 코드는 `account setup-code`로 볼 수 있습니다")
        if revoked:
            print(f"접근 키 {revoked}개도 모두 폐기했습니다")
    elif args.action == "setup-code":
        # 서버에 접근할 수 있는 사람만 실행할 수 있다. 코드는 이 출력과 컨테이너 로그에만 나온다
        if not secretstore.setup_code_enabled():
            secretstore.clear_setup_code(cfg.setup_code_path)
            print(secretstore.SETUP_CODE_DISABLED, file=sys.stderr)
            return 1
        code, _ = secretstore.ensure_setup_code(cfg.setup_code_path, cfg.account_path)
        if code is None:
            print("관리자 계정이 이미 있어 설정 코드가 없습니다", file=sys.stderr)
            return 1
        print(f"첫 설정 코드: {code}")
        print("웹의 첫 설정 화면(/setup)에 넣으십시오. 계정을 만들면 코드는 지워집니다", file=sys.stderr)
    else:
        name = secretstore.account_name(cfg.account_path)
        print(f"관리자 계정: {name if name else '없음'}")
    return 0


def cmd_channel(cfg: AppConfig, args: argparse.Namespace) -> int:
    store = _store(cfg)
    if args.action == "add":
        ch = store.add_channel(args.channel_id, args.name, args.dir, quality=args.quality, extension=args.ext, auto_record=not args.no_auto,
                               platform=args.platform)
        print(f"추가: {ch.channel_id} {ch.name} → {ch.output_dir}")
    elif args.action == "list":
        for ch in store.list_channels():
            print(f"{ch.channel_id}  {ch.name}  {ch.quality} {ch.extension}  자동={'켬' if ch.auto_record else '끔'}  {ch.output_dir}")
    elif args.action == "set":
        changes = {}
        for key, attr in (("name", "name"), ("output_dir", "dir"), ("quality", "quality"), ("extension", "ext")):
            if getattr(args, attr) is not None:
                changes[key] = getattr(args, attr)
        if args.auto is not None:
            changes["auto_record"] = args.auto == "on"
        ch = store.update_channel(args.channel_id, **changes)
        print(f"수정: {ch.channel_id} 자동={'켬' if ch.auto_record else '끔'}")
    elif args.action == "remove":
        if InstanceLock.held(cfg.lock_path):
            return _control(cfg, store, args.channel_id, "remove", wait=60)
        store.delete_channel(args.channel_id)
        print("삭제함")
    return 0


def _hub_settings(cfg: AppConfig, changes: dict[str, str]) -> int:
    """허브의 설정. 떠 있는 허브도 1초 안에 새 값을 읽는다."""
    from .hub.app import open_store
    from .hub.store import HubStoreError

    try:
        store = open_store(cfg)
        try:
            store.set_settings(changes, telegram_path=cfg.telegram_path)
            values = store.settings()
        finally:
            store.close()
    except HubStoreError as e:
        raise ConfigError(str(e)) from None
    for key, value in values.items():
        print(f"{key} = {value}")
    return 0


def cmd_settings(cfg: AppConfig, args: argparse.Namespace) -> int:
    changes = {}
    for item in args.pairs if args.action == "set" else ():
        if "=" not in item:
            raise ConfigError(f"키=값 형식이 아닙니다: {item}")
        key, value = item.split("=", 1)
        changes[key] = value
    if cfg.hub:
        return _hub_settings(cfg, changes)
    store = _store(cfg)
    if changes:
        if cfg.attached and (HUB_SETTING_TYPES.keys() & changes.keys()):
            raise ConfigError("허브에 연결된 동안에는 이 설정을 허브에서 바꿉니다")
        store.set_settings(changes)
    current = store.get_settings()
    for key in Settings.keys():
        print(f"{key} = {getattr(current, key)}")
    return 0


def cmd_cookie(cfg: AppConfig, args: argparse.Namespace) -> int:
    pid = scope.select(args.platform, registry.DEFAULT)
    if registry.find(pid) is None:
        raise ConfigError(f"모르는 플랫폼입니다: {pid}")
    keys = credentials.names(pid)
    if args.action == "set":
        # 값은 인자로 받지 않는다. 터미널이면 숨겨서 묻고, 아니면 표준 입력의 JSON을 읽는다.
        if sys.stdin.isatty():
            values = {k: getpass.getpass(f"{k}: ") for k in keys}
        else:
            values = json.loads(sys.stdin.read())
            if not isinstance(values, dict):
                raise ConfigError("쿠키 입력은 JSON 객체여야 합니다")
        credentials.save(cfg, pid, values)
    elif args.action == "clear":
        credentials.clear(cfg, pid)
    current = credentials.load(cfg, pid)
    for key in keys:
        print(f"{key}: {'설정됨' if current.get(key) else '없음'}")  # 값은 다시 내보내지 않는다
    return 0


def cmd_status(cfg: AppConfig, args: argparse.Namespace) -> int:
    store = _store(cfg)
    running = InstanceLock.held(cfg.lock_path)
    rows = []
    for ch in store.list_channels():
        state = store.get_state(ch.channel_id, ch.platform)
        session = store.get_session(state["session_id"]) if state.get("session_id") else None
        rows.append({
            "channel_id": ch.channel_id, "platform": ch.platform, "name": ch.name, "auto_record": ch.auto_record,
            "state": store.display_state(state) if running else st.STOPPED,
            "live_title": state.get("live_title") if session else None,
            "file": session["part_path"] if session else None,
            "started_at": session["started_at"] if session else None,
            "error": state.get("error"), "error_flag": bool(state.get("error_flag")),
            "last_check": state.get("last_check"), "last_check_at": state.get("last_check_at"),
        })
    if args.json:
        print(json.dumps({"server_running": running, "channels": rows}, ensure_ascii=False, indent=2))
        return 0
    print(f"서버: {'실행 중' if running else '정지'}")
    for r in rows:
        line = f"{r['name']} [{st.STATE_LABELS.get(r['state'], r['state'])}] 자동={'켬' if r['auto_record'] else '끔'}"
        if r["file"]:
            line += f" 파일={r['file']}"
        if r["error"]:
            line += f" 오류{'(표시)' if r['error_flag'] else ''}={r['error']}"
        print(line)
    return 0


def cmd_sessions(cfg: AppConfig, args: argparse.Namespace) -> int:
    store = _store(cfg)
    rows = store.list_sessions(args.channel_id, args.limit)
    if args.json:
        for r in rows:
            r.pop("pid", None)
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return 0
    for r in rows:
        print(f"#{r['id']} {r['started_at']} → {r['ended_at'] or '진행 중'} 사유={r['end_reason']} rc={r['exit_code']} "
              f"수신={r['source']} 크기={r['bytes']} 마무리={r['finalize_status']} "
              f"파일={r['output_path'] or r['part_path'] or '-'}"
              + (f" ({r['end_detail']})" if r["end_detail"] else "") + (f" [{r['note']}]" if r["note"] else ""))
    return 0


def cmd_refinalize(cfg: AppConfig, args: argparse.Namespace) -> int:
    """마무리 실패로 남은 `.raw.*` 원본을 세션 번호로 다시 마무리한다.
    서버가 돌고 있으면 서버에 맡기고, 아니면 이 프로세스가 잠금을 잡고 직접 한다."""
    from .recording.finalize import Finalizer, retry_source, session_output_problem

    store = _store(cfg)
    session = store.get_session(args.session_id)
    if session is None:
        print("없는 세션입니다", file=sys.stderr)
        return 1
    if (problem := session_output_problem(cfg.record_root, session)) is not None:
        print(f"저장 폴더 오류: {problem}", file=sys.stderr)
        return 1
    if retry_source(session) is None:
        print("다시 마무리할 원본이 없습니다(마무리 실패 기록과 .raw 원본이 있어야 합니다)", file=sys.stderr)
        return 1
    if InstanceLock.held(cfg.lock_path):
        return _control(cfg, store, session["channel_id"], f"refinalize:{args.session_id}")
    lock = InstanceLock(cfg.lock_path)
    lock.acquire()
    try:
        status = asyncio.run(Finalizer(cfg, store).finalize_session(args.session_id, retry=True))
    finally:
        lock.release()
    row = store.get_session(args.session_id) or {}
    print(f"마무리={status} {row.get('finalize_detail') or ''}".rstrip())
    return 0 if status == "done" else 1


def _role_arguments(parser: argparse.ArgumentParser) -> None:
    """기본값을 None으로 두어 인자를 주지 않은 것과 환경변수를 가린다(검사는 roles.resolve)."""
    parser.add_argument("--role", default=None,
                        help=f"역할: {', '.join(roles.ROLES)} ({roles.ENV_ROLE}, 한 프로세스는 {roles.ALL} 지정)")
    parser.add_argument("--platform", default=None, help=f"platform 역할이 맡을 플랫폼 ({roles.ENV_PLATFORM})")


def _hub_serve_refused() -> int:
    """허브에는 녹화 엔진이 없다. 자료 폴더를 열기 전에 끝낸다."""
    print("기동 실패: 허브 역할은 web으로 띄웁니다(녹화는 플랫폼 역할이 합니다).", file=sys.stderr)
    return 2


# 허브 역할에서 쓸 수 있는 명령. 허브에는 녹화 DB가 없으므로 채널·세션 같은 명령은 받지 않는다
HUB_COMMANDS = frozenset({"account", "settings", "diagnostics", "doctor"})
# 한 프로세스에서도 --platform을 받는 명령(자료가 하나라 나머지는 고를 것이 없다)
PLATFORM_ARGUMENT = frozenset({("channel", "add"), ("cookie", "set"), ("cookie", "status"), ("cookie", "clear")})


def _command_scope(args: argparse.Namespace) -> bool:
    """서버가 아닌 명령이 볼 자료를 정한다. 나뉜 자료 전체를 보는 명령(doctor)이면 참이다."""
    wanted = getattr(args, "platform", None)
    on_hub = getattr(args, "hub", False)
    if roles.specified(None, os.environ):
        role, attached = roles.resolve(None, None, os.environ, installed.platforms), None
    else:
        from . import supervisor

        role, attached = roles.default_server(), None
        base = AppConfig.from_env(args.data_dir, args.record_root, args.log_dir)
        if args.cmd != "doctor":
            supervisor.check_legacy(base.data_dir)
        if role.kind == roles.SUPERVISOR:
            if args.cmd == "doctor":
                return True
            if args.cmd == "migrate":
                raise ConfigError(f"migrate는 한 프로세스 자료에만 씁니다({roles.ENV_ROLE}={roles.ALL})")
            if args.cmd == "account" or on_hub:
                role = roles.Role(roles.HUB)
            elif wanted:
                role, attached = roles.resolve(roles.PLATFORM, wanted, {}, installed.platforms), True
            else:
                choice = "--hub나 --platform <이름>" if hasattr(args, "hub") else "--platform <이름>"
                raise ConfigError(f"{choice}을 주십시오 (설치된 플랫폼: {', '.join(installed.platforms())})")
    if role.kind == roles.ALL:
        if on_hub or (wanted and (args.cmd, getattr(args, "action", "")) not in PLATFORM_ARGUMENT):
            raise ConfigError("한 프로세스 실행에서는 이 명령에 --hub나 --platform을 줄 수 없습니다")
    elif role.kind == roles.HUB:
        if args.cmd not in HUB_COMMANDS or wanted:
            raise ConfigError(f"허브 역할에서는 쓸 수 없는 명령입니다: {args.cmd} "
                              "(채널·녹화·플랫폼 설정은 그 플랫폼에서 다룹니다)")
        scope.initialize(None, hub=True)
    else:
        if on_hub:
            raise ConfigError("허브의 설정과 진단은 허브에서 다룹니다")
        scope.initialize(role.platform, attached=roles.hub_attached(role, os.environ) if attached is None else attached)
        scope.select(wanted, registry.DEFAULT)
    return False


def _target_argument(parser: argparse.ArgumentParser, *, hub: bool = False) -> None:
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--platform", help="볼 플랫폼(나뉜 방식에서 필요합니다)")
    if hub:
        group.add_argument("--hub", action="store_true", help="허브의 것을 봅니다")


def build_parser() -> argparse.ArgumentParser:
    from . import PROGRAM_NAME, __version__

    p = argparse.ArgumentParser(prog="vod-recorder", description=f"{PROGRAM_NAME}: 실시간 녹화와 다시보기·영상 받기")
    p.add_argument("--version", action="version", version=f"{PROGRAM_NAME} {__version__}")
    p.add_argument("--data-dir", help="상태·세션·쿠키 폴더 (LIVE_RECORDER_DATA_DIR, 없으면 운영체제 관례 위치)")
    p.add_argument("--record-root", help="녹화 루트 (LIVE_RECORDER_RECORD_ROOT, 없으면 운영체제 관례 위치)")
    p.add_argument("--log-dir", help="로그 폴더 (LIVE_RECORDER_LOG_DIR, 없으면 자료 폴더 아래 logs나 운영체제 관례 위치)")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("serve", help="감시·녹화 서버를 돌립니다")
    s.add_argument("--quiet", action="store_true", help="콘솔 로그를 끕니다")
    _role_arguments(s)
    s.set_defaults(fn=cmd_serve)

    restart = sub.add_parser("restart", help="실행기의 플랫폼 하나를 다시 시작합니다")
    restart.add_argument("--platform", required=True)
    restart.add_argument("--force", action="store_true", help="녹화 중이거나 상태를 모를 때도 다시 시작합니다")

    dr = sub.add_parser("doctor", help="실행 환경을 점검합니다(ffmpeg, 파이썬, 저장 위치, 포트)")
    dr.add_argument("--host", default=os.environ.get("LIVE_RECORDER_HOST", "127.0.0.1"))
    dr.add_argument("--port", type=int, default=int(os.environ.get("LIVE_RECORDER_PORT", "8080")))
    dr.set_defaults(fn=cmd_doctor)

    w = sub.add_parser("web", help="웹 화면과 함께 서버를 돌립니다")
    w.add_argument("--host", default=os.environ.get("LIVE_RECORDER_HOST", "127.0.0.1"))
    w.add_argument("--port", type=int, default=int(os.environ.get("LIVE_RECORDER_PORT", "8080")))
    w.add_argument("--quiet", action="store_true")
    _role_arguments(w)
    w.set_defaults(fn=cmd_web)

    cp = sub.add_parser("compare", help="기준 녹화본과 이 프로그램의 녹화본 비교(읽기만)")
    cp.add_argument("baseline", help="기준 파일(다른 녹화 프로그램이 만든 mp4)")
    cp.add_argument("new", help="새 파일(이 도구가 만든 mp4)")
    cp.add_argument("--rewind", type=float, default=0.0, help="기준 쪽 되감기 초(예: 3600). 첫 시각 추정에 씁니다")
    cp.add_argument("--full", action="store_true", help="영상 패킷을 끝까지 읽어 길이를 잽니다(큰 파일은 오래 걸립니다)")
    cp.add_argument("--json", action="store_true")
    cp.set_defaults(fn=cmd_compare, needs_config=False)

    dg = sub.add_parser("diagnostics", help="진단팩 만들기(로그 폴더 아래, 최근 3개)")
    dg.add_argument("--symptom", default="other", choices=("start", "recording", "postprocessing", "ui", "storage",
                                                          "network", "other"))
    _target_argument(dg, hub=True)
    dg.set_defaults(fn=cmd_diagnostics)

    mg = sub.add_parser("migrate", help="기존 설정 가져오기(기본은 미리 보기)")
    mg.add_argument("--from", dest="source", required=True, help="channels.json·config.json·cookie.json·notification.json이 든 폴더")
    mg.add_argument("--map", action="append", metavar="옛경로=새경로", help="옛 컨테이너 경로를 새 경로로 바꿉니다(여러 번)")
    mg.add_argument("--apply", action="store_true", help="실제로 씁니다. 없으면 미리 보기만 합니다")
    mg.set_defaults(fn=cmd_migrate)

    ac = sub.add_parser("account", help="관리자 계정(하나)")
    acsub = ac.add_subparsers(dest="action", required=True)
    acc = acsub.add_parser("create")
    acc.add_argument("username")
    acsub.add_parser("passwd", help="비밀번호 변경(인자로 받지 않습니다)")
    acsub.add_parser("setup-code", help="계정이 없을 때 첫 설정 화면에 넣을 코드를 보여 줍니다")
    acsub.add_parser("status")
    acsub.add_parser("delete")
    ac.set_defaults(fn=cmd_account)

    platform_help = "플랫폼(한 프로세스에서 주지 않으면 치지직입니다)"
    c = sub.add_parser("channel", help="채널 관리")
    csub = c.add_subparsers(dest="action", required=True)
    a = csub.add_parser("add")
    a.add_argument("channel_id")
    a.add_argument("--name", required=True)
    a.add_argument("--dir", help="저장 폴더(녹화 루트 아래). 없으면 녹화 루트 아래 플랫폼 식별자 폴더")
    a.add_argument("--quality", default="best")
    a.add_argument("--ext", default=".mp4")
    a.add_argument("--no-auto", action="store_true")
    a.add_argument("--platform", help=platform_help)
    _target_argument(csub.add_parser("list"))
    e = csub.add_parser("set")
    _target_argument(e)
    e.add_argument("channel_id")
    e.add_argument("--name")
    e.add_argument("--dir")
    e.add_argument("--quality")
    e.add_argument("--ext")
    e.add_argument("--auto", choices=("on", "off"))
    r = csub.add_parser("remove")
    _target_argument(r)
    r.add_argument("channel_id")
    c.set_defaults(fn=cmd_channel)

    for name, text in (("start", "지금 방송 중이면 한 번 녹화합니다"), ("stop", "진행 중인 녹화를 중지합니다")):
        x = sub.add_parser(name, help=text)
        x.add_argument("channel_id")
        _target_argument(x)
        x.set_defaults(fn=lambda cfg, args, _n=name: _control(cfg, _store(cfg), args.channel_id, _n))

    g = sub.add_parser("settings", help="설정 보기·바꾸기")
    gsub = g.add_subparsers(dest="action", required=True)
    _target_argument(gsub.add_parser("show"), hub=True)
    gs = gsub.add_parser("set")
    _target_argument(gs, hub=True)
    gs.add_argument("pairs", nargs="+", metavar="키=값")
    g.set_defaults(fn=cmd_settings)

    k = sub.add_parser("cookie", help="플랫폼 쿠키(값은 표준 입력으로만 받습니다)")
    k.add_argument("action", choices=("set", "status", "clear"))
    k.add_argument("--platform", help=platform_help)
    k.set_defaults(fn=cmd_cookie)

    t = sub.add_parser("status", help="채널 상태")
    t.add_argument("--json", action="store_true")
    _target_argument(t)
    t.set_defaults(fn=cmd_status)

    rf = sub.add_parser("refinalize", help="마무리 실패로 남은 원본을 다시 마무리합니다")
    rf.add_argument("session_id", type=int)
    _target_argument(rf)
    rf.set_defaults(fn=cmd_refinalize)

    n = sub.add_parser("sessions", help="녹화 세션 기록")
    n.add_argument("channel_id", nargs="?")
    _target_argument(n)
    n.add_argument("--limit", type=int, default=20)
    n.add_argument("--json", action="store_true")
    n.set_defaults(fn=cmd_sessions)
    return p


OWNER_ONLY_UMASK = 0o077


def main(argv: list[str] | None = None) -> int:
    # 이 프로세스와 자식(수신기, ffmpeg, 다시보기 작업)이 만드는 파일·폴더를 소유자 전용(0600·0700)으로 한다.
    os.umask(OWNER_ONLY_UMASK)
    args = build_parser().parse_args(argv)
    whole = False
    try:
        if args.cmd == "restart":
            from . import supervisor
            try:
                return supervisor.restart(AppConfig.from_env(args.data_dir, args.record_root, args.log_dir), args)
            except OSError:
                raise ConfigError("다시 시작 요청 파일이나 잠금을 확인하십시오") from None
        if args.fn in (cmd_serve, cmd_web):
            # 역할은 자료 폴더를 열기 전에 검사한다. 한 프로세스(all)면 아래는 이 요구가 생기기 전과 같다
            role = roles.server(args.role, args.platform, os.environ, installed.platforms)
            if args.fn is cmd_serve and role.kind in (roles.HUB, roles.SUPERVISOR):
                if role.kind == roles.HUB:
                    return _hub_serve_refused()
                print("기동 실패: 기본 실행은 web을 쓰십시오. serve에는 --role platform 또는 --role all을 주십시오.",
                      file=sys.stderr)
                return 2
            if not roles.specified(args.role, os.environ):
                from . import supervisor
                base = AppConfig.from_env(args.data_dir, args.record_root, args.log_dir)
                if role.kind == roles.SUPERVISOR:
                    try:
                        supervisor.run(base, args.host, args.port, args.quiet)
                    except (StartupError, OSError) as exc:
                        raise ConfigError(f"실행기를 시작할 수 없습니다: {exc}") from None
                    return 0
                supervisor.check_legacy(base.data_dir)
            if role.kind == roles.ALL and registry.DEFAULT in registry.missing_names(registry.DEFAULT):
                available = ", ".join(installed.platforms())
                suffix = f" (설치된 플랫폼: {available})" if available else ""
                raise ConfigError(
                    "이 설치본에는 기본 플랫폼이 없어 한 프로세스로 뜰 수 없습니다. "
                    f"--role platform --platform <이름>으로 띄우십시오{suffix}"
                )
            if role.kind == roles.HUB:
                scope.initialize(None, hub=True)
            else:
                scope.initialize(role.platform or None, attached=roles.hub_attached(role, os.environ))
        elif getattr(args, "needs_config", True):
            # 자료 폴더를 여는 명령은 모두 서버와 같은 범위를 받는다(설정·계정 명령이 옛 자리에 파일을 만들지 않게)
            whole = _command_scope(args)
        try:
            cfg = AppConfig.from_env(args.data_dir, args.record_root, args.log_dir)
        except ConfigError:
            if getattr(args, "needs_config", True):
                raise
            cfg = None  # compare는 데이터 폴더 없이도 돈다(새 파일의 첫 시각만 알 수 없다)
        if cfg is not None and cfg.has_legacy_data():
            raise ConfigError("옛 자리의 자료가 있습니다. 자료 이전 도구로 먼저 옮기십시오")
        if cfg is not None and not cfg.split and not whole and getattr(args, "needs_config", True):
            marks = cfg.split_data_marks(registry.known_names())
            if marks:
                # 한 프로세스 실행이 나뉜 자료의 뿌리에 옛 꼴의 DB를 새로 만들지 않게 한다
                raise ConfigError(f"이 자료 폴더에는 역할별로 나뉜 자료가 있습니다({marks[0].parent.name}/{marks[0].name}). "
                                  "--role hub 또는 --role platform --platform <이름>으로 띄우십시오")
        return int(args.fn(cfg, args) or 0)
    except (ConfigError, scope.PlatformMismatch, st.ValidationError, secretstore.AccountError) as e:
        print(f"거부: {e}", file=sys.stderr)
        return 1
    except st.StoreError as e:
        print(f"저장소 오류: {e}", file=sys.stderr)
        return 2
