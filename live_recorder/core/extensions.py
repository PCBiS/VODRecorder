"""확장 접점. 확장 하나가 중심부에 등록하는 것을 이 파일의 형식으로만 적는다.

확장은 `Extension`을 이어받아 아래를 채운다(쓰지 않는 것은 기본값 그대로 둔다).
- `name`·`title`·`version`·`requires`: 이름(설정·저장소·경로의 앞부분), 화면 이름, 버전, 필요한 다른 확장
- `routes(ctx)`와 `access_rules`: API 경로(FastAPI APIRouter)와 그 접근 규칙(PUBLIC·VIEW·LOGIN). 규칙이 없는 경로,
  다른 확장·중심부와 겹치는 경로가 있으면 서버가 뜨지 않는다. 로그인·CSRF·보기 전용 판정은 중심부 관문이 한다
- `tabs`·`settings_groups`·`scripts`·`styles`·`static_dir`: 위쪽 탭, 설정 하위 탭 안의 묶음, 화면 파일
  (`/static/ext/<이름>/<파일>`로 나간다). 화면 뼈대가 서버가 내려 준 순서대로 불러온다
- `settings`: 설정 키와 기본값·검증(`SettingSpec`). 값은 중심부 저장소의 설정 표에 `ext:<이름>:<키>`로 둔다
- `open_storage(ctx)`: 자기 저장소를 열고 옮긴다. 켜진 확장만 서버가 뜰 때 한 번 부른다
- `listeners()`: 듣는 사건(`core.events.EVENTS`의 이름 → 함수). 사건 스레드에서 차례로 불린다
- `start(ctx)`·`stop(ctx)`: 서버 시작·종료 때 할 일(비동기)
- `log_export(ctx)`·`log_fields`·`diagnostics(ctx)`: 로그 내려받기 묶음에 넣을 파일과 줄, 줄의 필드 가리기 규칙, 진단 요약
- `lock_targets(ctx)`: 파일 관리자가 건드리지 못하게 할 경로(쓰는 중인 파일)
- `channel_info(ctx, channel)`: 채널 화면 줄에 더할 정보(`ext.<이름>` 아래에 들어간다)
- `ctx.notify(title, body, key=, dedupe_seconds=, button=, on_result=)`: 텔레그램 알림. 어느 스레드에서 불러도 되고 결과를 글자로
  돌려준다. 상한은 `notify_rate`로 높일 수 있고, `ctx.buttons(처리 함수)`로 단추 누름을 받기 시작한다

꺼진 확장은 아무것도 등록하지 않는다: 경로·탭·설정 묶음·사건 듣기·백그라운드 일·저장소가 없다.
켜고 끄기는 설정 > 일반의 공통 탭(플랫폼 무관 확장) 또는 켜진 플랫폼 탭의 "이 플랫폼의 확장"에서 하고 다음 서버 시작부터 먹는다.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from ..instance import scope
from .config import ConfigError
from .pathguard import guard

if TYPE_CHECKING:  # 형식 표시만. 실제로 불러오지 않는다
    from .events import Event, EventBus

log = logging.getLogger("live_recorder.extensions")

PUBLIC, VIEW, LOGIN = "public", "view", "login"
KEY_NONE, KEY_VIEW, KEY_OPERATE = "none", "view", "operate"  # 접근 키 권한
SUBTABS = ("record", "notify", "account", "general")  # 중심부의 설정 하위 탭. 확장은 자기 하위 탭도 더한다
ENABLED_KEY = "ext:enabled"  # 켠 확장 이름 목록(설정 표)


class ExtensionError(Exception):
    """확장 등록이 규칙에 어긋난다. 서버를 띄우지 않는다."""


@dataclass(frozen=True)
class AccessRule:
    method: str
    path: str  # 경로, 접두사(*로 끝남), 또는 경로 꼴(`{이름}`이 한 마디)
    level: str  # PUBLIC | VIEW | LOGIN
    # 접근 키로 열 수 있는지와 필요한 권한: KEY_VIEW | KEY_OPERATE | KEY_NONE(키로는 열리지 않는다, 기본)
    key: str = "none"
    key_extra: str = ""


@dataclass(frozen=True)
class Tab:
    view: str  # 화면 이름(주소 #<view>, 요소 view-<view>)
    label: str


@dataclass(frozen=True)
class SettingsGroup:
    subtab: str  # SUBTABS 중 하나
    id: str  # 요소 ID(ext-group-<id>)
    title: str


@dataclass(frozen=True)
class SettingSpec:
    default: Any
    validate: Callable[[Any], Any] = lambda v: v  # 틀리면 ConfigError. 고친 값을 돌려준다
    label: str = ""
    list_value: bool = False  # 값이 목록이다(설정 API가 목록을 받는다)
    path: bool = False  # 경로다. 진단 요약에는 설정 여부만 적는다
    read_only: bool = False  # 화면 설정 API에서 바꿀 수 없다(읽기 전용 안내)


@dataclass
class LogFile:
    """로그 내려받기 묶음에 넣을 줄. 기간(`time_key`)으로 고르고 크기 한도에서 오래된 줄부터 뺀다.
    `fields`가 있으면 그 필드만 남기고 정해진 문장으로 다룬다(문장 안의 비밀만 가린다). 없으면 로그 줄과 같은 규칙이다."""

    name: str  # 묶음 안의 파일 이름
    rows: list[dict[str, Any]]
    time_key: str = "ts"
    fields: tuple[str, ...] | None = None

@dataclass
class ExtensionContext:
    """확장이 쓰는 중심부의 공개 접점."""

    name: str
    cfg: Any
    store: Any  # core.store.Store
    events: "EventBus"
    data_dir: Path  # <데이터 폴더>/ext/<이름>. 자기 저장소는 여기에 둔다
    log: logging.Logger
    disk_free: Callable[[Path], int] | None = None  # 여유 공간(시험이 바꿔 넣는다)
    gate_provider: Callable[[str], Any] | None = None  # 플랫폼 요청 창구(중심부가 넣는다)
    notifier: Any = None  # 중심부 알림(bind가 넣고 stop이 뺀다)
    peers: Any = None  # 함께 도는 다른 플랫폼의 녹화·디스크(instance.peers)
    live_states_provider: Callable[[str], dict[str, tuple[bool, int]]] | None = None
    live_states_with_ids_provider: Callable[[str], dict[str, tuple[bool, int, str | None]]] | None = None

    def request_gate(self, platform_id: str):
        """그 플랫폼의 요청 창구(core.gate.Gate). 목록 수집·분석은 EXTRA 줄로 쓴다. 없으면 None."""
        return self.gate_provider(platform_id) if self.gate_provider else None

    def live_states(self, platform_id: str) -> dict[str, tuple[bool, int]]:
        """그 플랫폼의 감시 엔진이 최근 확인한 채널 상태({채널 ID: (방송 중 여부, 확인 epoch)}). 없으면 빈 dict."""
        return self.live_states_provider(platform_id) if self.live_states_provider else {}

    def setting(self, key: str) -> Any:
        return get_setting(self.store, self.name, key)

    def settings(self) -> dict[str, Any]:
        """이 확장의 설정 값 전부."""
        ext = find(self.name)
        return {k: get_setting(self.store, self.name, k) for k in (ext.settings if ext else {})}

    def core_settings(self):
        """중심부 설정(core.config.Settings). 읽기만 한다."""
        return self.store.get_settings()

    def notify(self, title: str, body: str = "", *, key: str = "", dedupe_seconds: int = 0,
               button: tuple[str, str] | None = None, on_result: Callable[[str], None] | None = None) -> str:
        """텔레그램 알림. 어느 스레드에서 불러도 되고 기다리거나 예외를 내지 않는다.
        사건별 켜고 끄기는 확장이 정한다. key가 같은 알림은 dedupe_seconds 안에 다시 보내지 않는다(0이면 억제하지 않음).
        button=(글, 값)이면 단추를 붙인다(이 확장이 buttons()로 누름을 받고 있을 때만. 아니면 글만 보낸다).
        queued를 돌려준 알림의 최종 결과는 작업 스레드에서 on_result(까닭 글자: sent·failed·expired·off·repeat·limited·full)로 넘긴다.
        돌려주는 값: queued, off, repeat, full, limited, error."""
        notifier, store = self.notifier, self.store
        if notifier is None or store is None:
            return "off"
        try:
            settings = store.get_settings()
        except Exception:  # noqa: BLE001
            return "error"
        ext = find(self.name)
        return notifier.notify_ext(settings, self.name, title, body, key, dedupe_seconds,
                                   rate=getattr(ext, "notify_rate", None), button=button, on_result=on_result)

    def buttons(self, handler: Callable[[str], str | None] | None) -> bool:
        """알림 단추 누름을 받기 시작한다(처리 함수: 값 → 답할 글, 작업 스레드에서 불린다). None이면 그만둔다.
        같은 봇으로 갱신을 받는 곳은 하나여야 한다(텔레그램 제약). 알림이 없거나 단추를 꺼 둔 알림기이면 False."""
        notifier = self.notifier
        if notifier is None:
            return False
        notifier.set_button_handler(self.name, handler)
        return handler is None or not getattr(notifier, "buttons_off", False)


class Extension:
    name: str = ""
    title: str = ""
    description: str = ""  # 설정 > 일반의 공통·플랫폼 탭 확장 목록에 보이는 설명
    version: str = "0"
    requires: tuple[str, ...] = ()
    # 애드온이면 딸린 확장의 이름(`requires`에도 있어야 한다). 설정에서는 그 확장의 칸 안에 체크 칸과 이름만 보인다
    addon_of: str = ""
    # 켜져 있어야 하는 플랫폼(켜야 쓰는 플랫폼). 꺼져 있으면 이 확장을 켤 수 없다
    requires_platforms: tuple[str, ...] = ()
    # 이전 빌드에서 올라올 때 한 번 읽는 것: 켜고 끄기 키와 그 키가 없을 때의 값, Settings에 있던 설정 키
    legacy_enabled_key: str | None = None
    legacy_enabled_default: bool = False
    legacy_settings: tuple[str, ...] = ()
    http_errors: tuple[type, ...] = ()  # 이 예외(status·detail·extra)는 {**extra, "error": detail}로 응답한다
    log_not_included: tuple[str, ...] = ()  # 로그 묶음 안내(manifest.not_included)에 더할 것
    access_rules: tuple[AccessRule, ...] = ()
    tabs: tuple[Tab, ...] = ()
    settings_groups: tuple[SettingsGroup, ...] = ()
    scripts: tuple[str, ...] = ()
    styles: tuple[str, ...] = ()
    static_dir: Path | None = None
    # 화면 문서(index.html)의 자리(`<!-- lr-slot:<이름> -->`)에 넣을 HTML 조각: {자리: ui_dir 안의 파일}. 켜진 확장만 넣는다
    html: dict[str, str] = {}
    ui_dir: Path | None = None
    settings: dict[str, SettingSpec] = {}
    log_fields: dict[str, str] = {}  # 로그 줄 필드 → 가리기 규칙(logmask.FIELDS와 같은 값)
    # 알림 상한((창 초, 건수), ...). None이면 기본(notify.EXT_RATE). 창은 기본과 같고 건수는 기본 이상 notify.EXT_RATE_MAX 이하
    notify_rate: tuple[tuple[int, int], ...] | None = None
    dot_dirs: tuple[str, ...] = ()  # 녹화 루트 아래에 이 확장이 만드는 점 폴더 이름(또는 접두*)

    def available(self, cfg) -> bool:
        """이 서버에서 쓸 수 있는가. False면 확장 목록·켜기·화면에 나오지 않고 켜지지 않는다.
        컨테이너가 도는 동안 바뀌지 않는 것(환경변수·마운트)만 본다."""
        return True

    def routes(self, ctx: ExtensionContext):  # -> fastapi.APIRouter | None
        return None

    def open_storage(self, ctx: ExtensionContext) -> None:
        return None

    def listeners(self, ctx: ExtensionContext) -> dict[str, Callable[["Event"], None]]:
        return {}

    async def start(self, ctx: ExtensionContext) -> None:
        return None

    async def stop(self, ctx: ExtensionContext) -> None:
        return None

    def log_export(self, ctx: ExtensionContext) -> list:
        """로그 묶음에 넣을 줄: `LogFile` 목록(또는 (파일 이름, 줄 목록)). 이벤트 루프에서 부른다."""
        return []

    def log_names(self, ctx: ExtensionContext) -> dict[str, list]:
        """로그 가리기가 알아야 할 이름: {"titles": [제목], "channels": [(채널 ID, 이름)]}."""
        return {}

    async def settings_check(self, ctx: ExtensionContext, changes: dict[str, Any]) -> None:
        """설정 저장 전(설정 API 본문 전체). 거부하려면 예외."""
        return None

    async def settings_applied(self, ctx: ExtensionContext, changes: dict[str, Any]) -> None:
        """설정 저장 뒤(이 확장의 키가 바뀌었을 때)."""
        return None

    def archive_downloads(self, ctx: ExtensionContext) -> dict[Path, tuple[str, str]]:
        """받은 파일의 절대 경로와 채널의 (ID, 이름). 모르는 ID는 빈 글자다."""
        return {}

    def file_roots(self, ctx: ExtensionContext) -> list[tuple[str, str, str]]:
        """파일 관리자의 허용 폴더(실제 경로, 표시 이름, 출처)."""
        return []

    def diagnostics(self, ctx: ExtensionContext) -> dict[str, Any]:
        return {}

    def lock_targets(self, ctx: ExtensionContext) -> list[Path]:
        return []

    def internal_dot_dirs(self, ctx: ExtensionContext) -> tuple[str, ...] | list[str]:
        """녹화 루트 아래에 이 확장이 만드는 점 폴더 이름(또는 끝이 `*`인 접두) 목록."""
        return self.dot_dirs

    def file_annotations(self, ctx: ExtensionContext, root_path: str, dir_rel: str, entries: list[dict[str, Any]]) -> dict[str, Any]:
        """파일 탭 목록에 붙일 것: {항목 path: 값}. 값은 entry["ext"][확장 이름]에 들어간다.
        파일 관리자 스레드에서 불린다. 가볍게(파일을 열어 읽지 않게) 한다."""
        return {}

    def channel_info(self, ctx: ExtensionContext, channel: dict[str, Any]) -> dict[str, Any] | None:
        return None

    def about(self, ctx: ExtensionContext) -> list[tuple[str, str]]:
        """설정 > 정보에 보일 줄: [(이름, 값)]. 비밀값·경로는 넣지 않는다.
        스레드에서 불린다. 가볍게(외부 프로그램을 부르지 않게) 한다."""
        return []


# ---- 등록 ----
# 공용 확장: 이름 → (켜는 순서, 모듈). 플랫폼에 딸린 확장은 플랫폼 등록부(platforms.registry.EXTENSIONS)가 내놓는다
COMMON: dict[str, tuple[int, str]] = {
    "downloads": (10, "live_recorder.downloads.extension"),
    "reencode": (70, "live_recorder.ext.reencode.extension"),
}
# 공용 확장 가운데 허브 몫(자료 폴더가 `<자료>/hub/ext/<확장>/`). 나머지는 자기 플랫폼 폴더에 둔다.
HUB_EXTENSIONS: frozenset[str] = frozenset({"reencode"})


def _builtin() -> dict[str, str]:
    from ..platforms import registry

    merged = {**COMMON, **{name: (order, module) for name, (order, module, _) in registry.EXTENSIONS.items()}}
    if len(merged) != len(COMMON) + len(registry.EXTENSIONS) or len({order for order, _ in merged.values()}) != len(merged):
        raise ExtensionError("확장 표의 이름이나 순서 번호가 겹칩니다")
    return {name: module for name, (_, module) in sorted(merged.items(), key=lambda item: item[1][0])}


# 제품에 들어 있는 확장(이름 → 모듈, 이 순서로 켠다). 중심부는 이 표로만 안다(이름으로 불러 쓰지 않는다)
BUILTIN: dict[str, str] = _builtin()
_known: dict[str, Extension] = {}
_missing: set[str] = set()  # 이 설치본에 모듈이 없는 BUILTIN 확장 이름


def builtin_modules() -> dict[str, str]:
    """현재 프로세스에서 발견할 공용·자기 플랫폼 확장."""
    own = scope.platform()
    if own is None:
        return BUILTIN
    from ..platforms import registry

    return {name: module for name, module in BUILTIN.items()
            if name in COMMON or (name in registry.EXTENSIONS and registry.EXTENSIONS[name][2] == own)}


def register(ext: Extension) -> None:
    if not ext.name or not ext.name.replace("_", "").isalnum() or ext.name != ext.name.lower():
        raise ExtensionError(f"확장 이름이 틀립니다: {ext.name!r}")
    _known[ext.name] = ext


def unregister(name: str) -> None:
    _known.pop(name, None)


def known() -> list[Extension]:
    """들어 있는 확장(BUILTIN 순서) 다음에 시험 등이 등록한 확장."""
    import importlib

    modules = builtin_modules()
    for name, module in modules.items():
        if name in _known or name in _missing:
            continue
        try:
            loaded = importlib.import_module(module)
        except ModuleNotFoundError as e:
            # 확장 모듈이나 그 부모 꾸러미가 없을 때만 건너뛴다. 확장 안의 import 실패는 그대로 낸다
            if not e.name or not (module == e.name or module.startswith(e.name + ".")):
                raise
            _missing.add(name)  # 여기서는 로그를 남기지 않는다(로그 설정 전에도 불린다). ExtensionHost.load가 남긴다
            continue
        register(loaded.EXTENSION)
    builtin = [_known[n] for n in modules if n in _known]
    if scope.platform() is not None:
        return builtin
    return builtin + [e for n, e in _known.items() if n not in BUILTIN]


def missing_names() -> set[str]:
    """BUILTIN에는 있지만 이 설치본에 모듈이 없는 확장 이름."""
    known()
    return _missing.intersection(builtin_modules()) if scope.platform() is not None else set(_missing)


def find(name: str) -> Extension | None:
    return next((e for e in known() if e.name == name), None)


def known_dot_dirs() -> tuple[str, ...]:
    """들어 있는 기본 확장이 선언한 내부 점 폴더 이름(꺼진 동안에도 남는 작업 폴더를 보호한다)."""
    out: list[str] = []
    for ext in known():
        if ext.name not in BUILTIN:
            continue
        for item in getattr(ext, "dot_dirs", ()) or ():
            if isinstance(item, str) and item and item not in out:
                out.append(item)
    return tuple(out)


def is_available(ext: Extension, cfg) -> bool:
    # 허브 몫 확장은 허브에 물린 플랫폼에서 쓸 수 없는 확장으로 숨긴다(여러 프로세스가 같은 자료를 함께 돌리지 않게).
    # 저장해 둔 켜짐은 건드리지 않는다
    if ext.name in HUB_EXTENSIONS and getattr(cfg, "attached", False):
        return False
    try:
        return bool(ext.available(cfg))
    except Exception:  # noqa: BLE001 - 판단 오류면 쓸 수 없는 것으로 본다
        log.exception("확장 사용 가능 판단 오류", extra={"event": "extension_failed", "extension": ext.name})
        return False


def usable(cfg) -> list[Extension]:
    """이 서버에서 쓸 수 있는 확장(known 가운데 available). 확장 목록과 켜기에 쓴다."""
    return [e for e in known() if is_available(e, cfg)]


# ---- 켜고 끄기(설정 표) ----
def read_enabled(db_path: Path) -> list[str]:
    """서버가 뜰 때(저장소를 열기 전) 켠 확장 목록을 읽는다. 읽기만 하고 아무것도 고치지 않는다. 없으면 빈 목록."""
    import json
    import sqlite3

    if not Path(db_path).exists():
        return []
    try:
        db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            row = db.execute("SELECT value FROM settings WHERE key=?", (ENABLED_KEY,)).fetchone()
        finally:
            db.close()
    except sqlite3.DatabaseError:
        return []  # 깨진 저장소는 엔진이 열 때 알린다
    try:
        value = json.loads(row[0]) if row else []
    except ValueError:
        return []
    return [x for x in value if isinstance(x, str)] if isinstance(value, list) else []


def enabled_names(store) -> list[str]:
    value = store.get_extra(ENABLED_KEY, [])
    return [x for x in value if isinstance(x, str)] if isinstance(value, list) else []


def validate_enabled(names: list[str]) -> list[str]:
    """켤 확장 목록을 검사한다. 모르는 확장, 필요한 확장이 꺼진 확장은 켤 수 없다."""
    if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
        raise ConfigError("확장 목록의 형식이 틀립니다")
    clean: list[str] = []
    for name in names:
        ext = find(name)
        if ext is None:
            raise ConfigError(f"모르는 확장입니다: {name}")
        missing = [r for r in ext.requires if r not in names]
        if missing:
            raise ConfigError(f"{ext.title or name} 확장은 {', '.join(missing)} 확장이 켜져 있어야 켤 수 있습니다")
        if name not in clean:
            clean.append(name)
    return clean


def dependents(name: str, enabled: list[str]) -> list[str]:
    """이 확장을 끄면 함께 꺼지는 확장(켜진 것 가운데 이것이 필요한 것, 줄줄이)."""
    out: list[str] = []
    todo = [name]
    while todo:
        cur = todo.pop()
        for ext in known():
            if ext.name in enabled and cur in ext.requires and ext.name not in out:
                out.append(ext.name)
                todo.append(ext.name)
    return out


# ---- 이전 빌드에서 올라올 때 ----
def _legacy_moves(enabled_value_of: Callable[[str, Any], Any]) -> tuple[list[str], dict[str, tuple[str, str]]]:
    enabled: list[str] = []
    moves: dict[str, tuple[str, str]] = {}  # 옛 키 → (확장, 키)
    for ext in known():
        if ext.legacy_enabled_key:
            if enabled_value_of(ext.legacy_enabled_key, ext.legacy_enabled_default) is True:
                if all(r in enabled for r in ext.requires):
                    enabled.append(ext.name)
        for key in ext.legacy_settings:
            moves.setdefault(key, (ext.name, key))
    return enabled, moves


def upgrade_legacy_settings(db, from_version: int) -> None:
    """저장소를 옮길 때 한 번(이전 빌드에서 올라온 경우). 켜고 끄기 키가 켜져 있었으면(없으면 그 빌드의 기본값) 그 확장을 켜고,
    Settings에 있던 확장 몫의 설정을 `ext:<확장>:<키>`로 옮긴 뒤 옛 키를 지운다. 확장이 정한 것만 옮긴다(중심부는 이름을 모른다)."""
    import json

    # 아주 옛 저장소에는 설정 표가 없을 수 있다(그 빌드의 기본값으로 옮긴다)
    db.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    if db.execute("SELECT 1 FROM settings WHERE key=?", (ENABLED_KEY,)).fetchone():
        return
    stored = {r[0]: r[1] for r in db.execute("SELECT key, value FROM settings")}

    def value_of(key: str, default: Any) -> Any:
        try:
            return json.loads(stored[key]) if key in stored else default
        except ValueError:
            return default

    enabled, moves = _legacy_moves(value_of)
    upsert = "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value"
    db.execute(upsert, (ENABLED_KEY, json.dumps(enabled)))
    moved = []
    for old, (ext_name, key) in moves.items():
        if old in stored:
            db.execute(upsert, (setting_key(ext_name, key), stored[old]))
            moved.append(old)
    legacy_keys = {e.legacy_enabled_key for e in known() if e.legacy_enabled_key} | set(moves)
    for key in legacy_keys:
        db.execute("DELETE FROM settings WHERE key=?", (key,))
    log.info("이전 빌드의 설정을 확장 설정으로 옮겼다", extra={"event": "extensions_migrated", "from_version": from_version,
                                                             "extension": ",".join(enabled) or None, "keys": len(moved)})


def validate_legacy(key: str, value: Any) -> Any:
    """옛 설정 키(확장 몫)의 값 검사. 확장이 정한 규칙을 쓴다. 모르는 키면 ConfigError."""
    for ext in known():
        if key == ext.legacy_enabled_key:
            from .config import bool_value

            return bool_value(value)
        if key in ext.legacy_settings:
            return ext.settings[key].validate(value)
    raise ConfigError(f"모르는 설정 키: {key}")


def import_legacy_settings(store, values: dict[str, Any]) -> list[str]:
    """이전 도구(migrate)가 옛 설정 키로 읽은 값을 확장 설정으로 넣는다. 켠 확장 목록을 돌려준다.
    켜고 끄기 키가 없으면 그 빌드의 기본값을 따른다."""
    enabled, moves = _legacy_moves(lambda key, default: values.get(key, default))
    out: dict[str, Any] = {ENABLED_KEY: enabled}
    for old, (ext_name, key) in moves.items():
        if old in values:
            spec = find(ext_name).settings[key]
            out[setting_key(ext_name, key)] = spec.validate(values[old])
    store.set_extra(out)
    return enabled


def settings_snapshot(store) -> dict[str, dict[str, Any]]:
    """켠 확장의 설정 값(진단 요약용). {확장: {키: 값}}. 경로 설정은 설정 여부만 적는다."""
    out: dict[str, dict[str, Any]] = {}
    for name in enabled_names(store):
        ext = find(name)
        if ext is None:
            continue
        values = {}
        for key, spec in ext.settings.items():
            value = get_setting(store, name, key)
            values[key] = {"set": bool(value)} if spec.path else (list(value) if isinstance(value, tuple) else value)
        out[name] = values
    return out


def setting_key(ext_name: str, key: str) -> str:
    return f"ext:{ext_name}:{key}"


def get_setting(store, ext_name: str, key: str) -> Any:
    ext = find(ext_name)
    spec = ext.settings.get(key) if ext else None
    if spec is None:
        raise KeyError(key)
    default = spec.default() if callable(spec.default) else spec.default
    value = store.get_extra(setting_key(ext_name, key), default)
    try:
        return spec.validate(value)
    except ConfigError:
        return default


@dataclass
class ExtensionHost:
    """서버 한 번(시작부터 종료까지)의 켜진 확장들. 서버가 뜰 때 정하고 도는 동안 바꾸지 않는다."""

    cfg: Any
    events: "EventBus"
    active: list[Extension] = field(default_factory=list)
    contexts: dict[str, ExtensionContext] = field(default_factory=dict)

    @classmethod
    def load(cls, cfg, wanted: list[str], events, disk_free=None) -> "ExtensionHost":
        """켠 확장 가운데 알려진 것을 고른다. 필요한 확장이 꺼졌거나 없는 확장은 켜지 않는다."""
        host = cls(cfg, events)
        found = known()
        for name in builtin_modules():  # 서버 시작마다 한 줄
            if name in _missing:
                log.info("이 설치본에 없는 확장이라 건너뛰었다: %s", name,
                         extra={"event": "extension_missing", "extension": name})
        for ext in found:
            if ext.name not in wanted:
                continue
            if not is_available(ext, cfg):
                log.info("이 서버에서 쓸 수 없는 확장이라 켜지 않았다: %s", ext.name,
                         extra={"event": "extension_skipped", "extension": ext.name})
                continue
            missing = [r for r in ext.requires if r not in wanted or find(r) is None]
            if missing:
                log.warning("필요한 확장이 꺼져 있어 켜지 않았다: %s", ext.name,
                            extra={"event": "extension_skipped", "extension": ext.name})
                continue
            host.active.append(ext)
            ext_root = cfg.hub_extensions_dir if ext.name in HUB_EXTENSIONS else cfg.extensions_dir
            host.contexts[ext.name] = ExtensionContext(ext.name, cfg, None, events, ext_root / ext.name,
                                                       logging.getLogger(f"live_recorder.ext.{ext.name}"), disk_free)
        return host

    def bind(self, store, gate_provider=None, notifier=None, live_states_provider=None, live_states_with_ids_provider=None,
             peers=None) -> None:
        """엔진이 저장소를 연 뒤 부른다. gate_provider는 플랫폼 ID → 요청 창구, notifier는 중심부 알림."""
        for ctx in self.contexts.values():
            ctx.store = store
            ctx.gate_provider = gate_provider
            ctx.notifier = notifier
            ctx.live_states_provider = live_states_provider
            ctx.live_states_with_ids_provider = live_states_with_ids_provider
            ctx.peers = peers

    def ctx(self, ext: Extension) -> ExtensionContext:
        return self.contexts[ext.name]

    def open(self) -> None:
        """저장소를 열고 사건 듣기를 건다. 서버가 뜰 때 한 번."""
        for ext in self.active:
            ctx = self.ctx(ext)
            ctx.data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            ext.open_storage(ctx)
            for name, fn in ext.listeners(ctx).items():
                self.events.subscribe(name, fn, owner=ext.name)

    async def start(self) -> None:
        for ext in self.active:
            await ext.start(self.ctx(ext))

    async def stop(self) -> None:
        for ext in reversed(self.active):
            try:
                await ext.stop(self.ctx(ext))
            except Exception:  # noqa: BLE001 - 한 확장의 종료 오류로 다른 확장·녹화 종료를 막지 않는다
                log.exception("확장 종료 중 오류", extra={"event": "extension_stop_failed", "extension": ext.name})
            self.events.unsubscribe_owner(ext.name)
            notifier = self.ctx(ext).notifier
            if notifier is not None and hasattr(notifier, "set_button_handler"):
                notifier.set_button_handler(ext.name, None)  # 멈춘 확장은 단추 누름을 받지 않는다
            self.ctx(ext).notifier = None  # 멈춘 확장은 알림을 내지 못한다

    # ---- 화면·내려받기·파일 관리자가 묻는 것 ----
    def html_fragments(self) -> dict[str, str]:
        """자리 이름 → 켜진 확장들이 넣을 HTML(켜는 순서대로 이어 붙임)."""
        out: dict[str, str] = {}
        seen: set[tuple[str, Path]] = set()
        for ext in self.active:
            for slot, name in ext.html.items():
                path = (Path(ext.ui_dir) / name).resolve()
                if (slot, path) in seen:
                    continue  # 같은 조각 파일을 여러 확장이 밝히면 한 번만 넣는다(예: 공통 화면 조각)
                seen.add((slot, path))
                out[slot] = out.get(slot, "") + path.read_text(encoding="utf-8")
        return out

    def ui_manifest(self) -> dict[str, Any]:
        scripts, styles = [], []
        for ext in self.active:
            scripts += [f"/static/ext/{ext.name}/{s}" for s in ext.scripts]
            styles += [f"/static/ext/{ext.name}/{s}" for s in ext.styles]
        return {"scripts": scripts, "styles": styles,
                "tabs": [{"ext": e.name, "view": t.view, "label": t.label} for e in self.active for t in e.tabs],
                "groups": [{"ext": e.name, "subtab": g.subtab, "id": g.id, "title": g.title}
                           for e in self.active for g in e.settings_groups]}

    def log_export(self) -> dict[str, Any]:
        """로그 내려받기에 넣을 것. 이벤트 루프에서 부른다(확장의 DB 연결을 루프에서만 쓰는 경우가 있다).
        {"files": [LogFile], "diagnostics": {확장: 요약}, "fields": {필드: 규칙}, "titles": [...], "channels": [...],
         "not_included": [...]}"""
        out: dict[str, Any] = {"files": [], "diagnostics": {}, "fields": {}, "titles": [], "channels": [], "not_included": []}
        for ext in self.active:
            ctx = self.ctx(ext)
            try:
                for item in ext.log_export(ctx):
                    if isinstance(item, LogFile):
                        out["files"].append(item)
                    else:
                        name, rows = item
                        out["files"].append(LogFile(f"ext/{ext.name}/{name}", list(rows)))
                diag = ext.diagnostics(ctx)
                if diag:  # 진단 요약을 내놓는 확장만(없으면 diagnostics/extensions.json도 없다)
                    out["diagnostics"][ext.name] = {"version": ext.version, **diag}
                out["fields"].update(ext.log_fields)
                names = ext.log_names(ctx)
                out["titles"] += list(names.get("titles", []))
                out["channels"] += list(names.get("channels", []))
                out["not_included"] += list(ext.log_not_included)
            except Exception:  # noqa: BLE001 - 한 확장의 오류로 묶음을 못 만들게 하지 않는다
                log.exception("확장 로그 내보내기 오류", extra={"event": "extension_failed", "extension": ext.name})
        return out

    # ---- 설정: 켜진 확장의 설정 키는 설정 API에서 중심부 설정과 함께 보인다 ----
    def setting_owner(self, key: str) -> Extension | None:
        return next((e for e in self.active if key in e.settings), None)

    def settings_values(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for ext in self.active:
            out.update(self.ctx(ext).settings())
        return out

    def key_extras(self) -> set[str]:
        return {rule.key_extra for ext in self.active for rule in ext.access_rules if rule.key_extra}

    def list_keys(self) -> set[str]:
        return {k for e in self.active for k, spec in e.settings.items() if spec.list_value}

    def file_roots(self) -> list[tuple[str, str, str]]:
        out: list[tuple[str, str, str]] = []
        for ext in self.active:
            try:
                out += list(ext.file_roots(self.ctx(ext)))
            except Exception:  # noqa: BLE001
                log.exception("확장 허용 폴더 조회 오류", extra={"event": "extension_failed", "extension": ext.name})
        return out

    def lock_targets(self) -> list[Path]:
        out: list[Path] = []
        for ext in self.active:
            try:
                out += [Path(p) for p in ext.lock_targets(self.ctx(ext))]
            except Exception:  # noqa: BLE001
                log.exception("확장 잠금 대상 조회 오류", extra={"event": "extension_failed", "extension": ext.name})
                if guard.checking:
                    raise
        return out

    def allowed_dot_dirs(self) -> tuple[str, ...]:
        """기본 확장 선언 + 켜진 확장이 등록한 내부 점 폴더 허용 목록."""
        out: list[str] = list(known_dot_dirs())
        for ext in self.active:
            for item in getattr(ext, "dot_dirs", ()) or ():
                if isinstance(item, str) and item and item not in out:
                    out.append(item)
            try:
                extra = ext.internal_dot_dirs(self.ctx(ext)) or ()
            except Exception:  # noqa: BLE001
                log.exception("확장 내부 점 폴더 조회 오류", extra={"event": "extension_failed", "extension": ext.name})
                continue
            for item in extra:
                if isinstance(item, str) and item and item not in out:
                    out.append(item)
        return tuple(out)

    def file_annotations(self, root_path: str, dir_rel: str, entries: list[dict[str, Any]]) -> None:
        for ext in self.active:
            try:
                notes = ext.file_annotations(self.ctx(ext), root_path, dir_rel, entries) or {}
            except Exception:  # noqa: BLE001 - 한 확장의 오류로 목록을 못 보게 하지 않는다
                log.exception("확장 파일 목록 덧붙임 오류", extra={"event": "extension_failed", "extension": ext.name})
                continue
            for e in entries:
                if e["path"] in notes:
                    e.setdefault("ext", {})[ext.name] = notes[e["path"]]

    def about(self) -> list[dict[str, Any]]:
        """켜진 확장마다 이름·판과 확장이 밝힌 줄. 한 확장의 오류가 정보 탭을 막지 않는다."""
        out: list[dict[str, Any]] = []
        for ext in self.active:
            try:
                rows = [{"label": str(k)[:60], "value": str(v)[:200]} for k, v in (ext.about(self.ctx(ext)) or [])]
            except Exception:  # noqa: BLE001
                log.exception("확장 정보 조회 오류", extra={"event": "extension_failed", "extension": ext.name})
                rows = []
            out.append({"name": ext.name, "title": ext.title or ext.name, "version": ext.version, "rows": rows})
        return out

    def channel_info(self, channel: dict[str, Any]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for ext in self.active:
            try:
                info = ext.channel_info(self.ctx(ext), channel)
            except Exception:  # noqa: BLE001
                log.exception("확장 채널 정보 오류", extra={"event": "extension_failed", "extension": ext.name})
                continue
            if info:
                out[ext.name] = info
        return out
