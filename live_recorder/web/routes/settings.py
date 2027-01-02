"""경로 묶음: 설정. 다른 묶음을 부르지 않는다.
설정 저장에 끼어야 하는 묶음은 `ctx.settings_hooks`에 걸이를 단다."""

from __future__ import annotations

import asyncio
import os
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import StrictBool, StrictStr

from ... import about as about_info, notify
from ...platforms import registry
from ...core import extensions, naming, secretstore
from ...core import store as st
from ...core.config import HUB_SETTING_TYPES, ConfigError, Settings
from ...instance import scope
from ..auth import Strict

if TYPE_CHECKING:
    from ..context import WebContext

RESTART_NOTE = "확장을 켜고 끄는 것은 다음 서버 시작부터 적용됩니다"


class TelegramBody(Strict):
    bot_token: StrictStr | None = None
    chat_id: StrictStr | None = None


class ExtensionsBody(Strict):
    enabled: list[StrictStr]


class ExtensionsPatchBody(Strict):
    changes: dict[StrictStr, StrictBool]


NOTIFY_SECRET_HUB_ONLY = "허브에 연결된 동안에는 알림 봇 설정을 여기서 바꿀 수 없습니다"
NOTIFY_TEST_HUB_ONLY = "허브에 연결된 동안에는 테스트 알림을 허브에서 보내 주십시오"
HUB_SETTING_HUB_ONLY = "이 설정은 허브에서 바꿉니다. 이 화면에서는 저장되지 않습니다"


def _changes_hub_setting(current: Settings, body: dict[str, Any]) -> bool:
    """본문의 허브 몫 설정 가운데 저장된 값과 다른 것이 있는가. 저장할 때와 같은 정규화를 거쳐 견주고,
    목록(신뢰할 프록시)은 순서가 뜻을 갖지 않으므로 순서를 보지 않는다. 틀린 값은 ConfigError다."""
    def canonical(key: str, value: Any) -> Any:
        checked = Settings.validate(key, value)
        return sorted(checked) if isinstance(checked, tuple) else checked

    return any(canonical(key, body[key]) != canonical(key, getattr(current, key)) for key in HUB_SETTING_TYPES if key in body)


def build(ctx: "WebContext") -> APIRouter:
    r = APIRouter()
    cfg, engine = ctx.cfg, ctx.engine

    def settings_payload(current: Settings) -> dict[str, Any]:
        values = {k: getattr(current, k) for k in Settings.keys()}
        # 켜진 확장의 설정 키(예: downloads의 replay_*)도 같은 자리에 보인다. 꺼진 확장의 키는 없다
        values.update({k: list(v) if isinstance(v, tuple) else v for k, v in ctx.extensions.settings_values().items()})
        return {
            "settings": values,
            # 저장된 파일명 패턴을 쓸 수 없어 기본 패턴을 쓰는 중이면 저장된 값과 까닭
            "filename_pattern_problem": (lambda p: {"stored": p[0], "reason": p[1]} if p else None)(engine.store.filename_pattern_problem()),
            "telegram": engine.notifier.configured(),  # 설정 여부만. 값은 내보내지 않는다
            "events": [{"key": f"notify_{k}", "label": label, "required": required}
                       for k, (label, required) in notify.EVENTS.items()],
        }

    @r.get("/api/settings/filename-example")
    async def filename_example(pattern: str = Query(..., max_length=1000), date_format: str = Query(..., max_length=40),
                               time_format: str = Query(..., max_length=40)):
        """고른 모양과 패턴으로 만든 예시 이름. 녹화가 쓰는 naming.render를 그대로 쓴다(저장하지 않는다)."""
        try:
            Settings.validate("filename_date_format", date_format)
            Settings.validate("filename_time_format", time_format)
            Settings.validate("filename_pattern", pattern)
        except ConfigError as e:
            return JSONResponse({"error": str(e)}, status_code=400)
        now = datetime.now(naming.KST)
        name = naming.render(pattern, title="방송 제목: 예시", channel_name="채널 이름", quality="1080p", frame_rate="60",
                             extension=".mp4", broadcast_start=now - timedelta(minutes=5), recording_start=now, now=now,
                             date_shape=date_format, time_shape=time_format)
        return {"example": name}

    @r.get("/api/settings/filename-tokens")
    async def filename_tokens(date_format: str = Query(..., max_length=40), time_format: str = Query(..., max_length=40)):
        """쓸 수 있는 토큰과 뜻, 고른 모양으로 만든 예시 값. 토큰 목록은 서버가 받아 주는 목록(naming.TOKEN_HELP)이다."""
        try:
            Settings.validate("filename_date_format", date_format)
            Settings.validate("filename_time_format", time_format)
        except ConfigError as e:
            return JSONResponse({"error": str(e)}, status_code=400)
        now = datetime.now(naming.KST)
        values = naming.token_values(title="방송 제목: 예시", channel_name="채널 이름", quality="1080p", frame_rate="60",
                                     extension=".mp4", broadcast_start=now - timedelta(minutes=5), recording_start=now, now=now,
                                     date_shape=date_format, time_shape=time_format)
        return {"tokens": [{"token": name, "meaning": meaning, "example": values[name]} for name, meaning in naming.TOKEN_HELP]}

    @r.get("/api/display")
    async def display_get():
        """물린 플랫폼 화면이 자기 설정의 날짜·시각 모양을 읽는다(보기 전용에서도 열림)."""
        current = await ctx.current_settings()
        return {"display": {"date": current.display_date_format, "time": current.display_time_format}}

    @r.get("/api/settings")
    async def settings_get():
        return await ctx.db(lambda: settings_payload(engine.store.get_settings()))

    @r.patch("/api/settings")
    async def settings_patch(body: dict[str, Any]):
        # 정해진 키와 타입만 받는다(검증은 Settings.validate와 켜진 확장의 SettingSpec). 보낸 키만 바꾼다
        agree = {key: body.pop(key, False) for key in ("past_fill_agree", "past_start_agree")}
        if not all(isinstance(v, bool) for v in agree.values()):
            raise ConfigError("동의 표시는 참이나 거짓이어야 합니다")
        notices = {}
        if {"past_fill_seconds", "past_start_hours"} & body.keys():
            platform = next((p for p in registry.all_platforms() if p.features.past_segments), None)
            if platform is None:
                raise ConfigError("지난 구간 받기를 지원하지 않습니다")
            notices = {"past_fill_seconds": platform.past_fill_notice, "past_start_hours": platform.past_start_notice}
        list_keys = {"trusted_proxies", "fm_roots"} | ctx.extensions.list_keys()
        for key, value in body.items():
            if value is None or isinstance(value, dict) or (isinstance(value, list) and key not in list_keys):
                raise ConfigError(f"값의 형식이 틀립니다: {key}")
        # 허브 몫 설정은 허브만 읽는다. 물린 플랫폼이 저장하면 적용되지 않으므로, 바꾸려 하면 아무것도
        # 저장하지 않고 거절한다. 같은 값으로 실려 온 것은 빼고 나머지를 저장한다
        if scope.attached() and HUB_SETTING_TYPES.keys() & body.keys():
            if _changes_hub_setting(await ctx.db(engine.store.get_settings), body):
                return JSONResponse({"error": HUB_SETTING_HUB_ONLY, "code": "hub_setting"}, status_code=409)
            body = {key: value for key, value in body.items() if key not in HUB_SETTING_TYPES}
        if "fm_roots" in body:
            current_settings = await ctx.db(engine.store.get_settings)
            existing = {os.path.realpath(p) for p in current_settings.fm_roots if os.path.isabs(p)}
            for path in Settings.validate("fm_roots", body["fm_roots"]):
                problem = ctx.file_manager.root_problem(path, reject_new=os.path.realpath(path) not in existing)
                if problem:
                    raise ConfigError(f"허용 루트로 쓸 수 없습니다({problem}): {path}")
                # 플랫폼 역할은 자기 플랫폼 폴더 안의 폴더만 허용 루트로 받는다
                if scope.platform() is not None and (bound := st.output_dir_problem(ctx.cfg.record_root, path)) is not None:
                    raise ConfigError(f"허용 루트로 쓸 수 없습니다({bound}): {path}")
        owners = {k: ctx.extensions.setting_owner(k) for k in body}
        ext_changes = {k: v for k, v in body.items() if owners[k] is not None}
        core_changes = {k: v for k, v in body.items() if owners[k] is None}
        for k in ext_changes:
            if owners[k].settings[k].read_only:
                raise ConfigError(f"읽기 전용 설정이라 화면에서 바꿀 수 없습니다: {k}")
        for ext in ctx.extensions.active:  # 저장 전 검사(예: downloads는 진행 중인 작업이 있으면 거부한다)
            await ext.settings_check(ctx.extensions.ctx(ext), body)
        clean = {extensions.setting_key(owners[k].name, k): owners[k].settings[k].validate(v) for k, v in ext_changes.items()}
        try:
            current = await ctx.db(engine.store.set_settings, core_changes, **agree)
        except st.PastFillConsentRequired as e:
            return JSONResponse({"error": "위험 고지에 동의해 주십시오", "code": "consent_required", "setting": str(e),
                                 "notice": notices[str(e)]}, status_code=409)
        if clean:
            await ctx.db(engine.store.set_extra, clean)
        ctx.forget_settings()
        if current.login_limit_enabled and not ctx.limiter_state["enabled"] or body.get("login_limit_enabled") is False:
            ctx.limiter.clear()
        ctx.limiter_state["enabled"] = current.login_limit_enabled
        for ext in ctx.extensions.active:  # 저장 즉시 적용
            mine = {k: v for k, v in ext_changes.items() if owners[k] is ext}
            if mine:
                await ext.settings_applied(ctx.extensions.ctx(ext), mine)
        engine.events.emit("settings_changed", keys=sorted(body))
        return await ctx.db(settings_payload, current)

    @r.put("/api/notify/secret")
    async def telegram_save(body: TelegramBody):
        if scope.attached():  # 알림 비밀은 허브 몫 파일이다. 허브에 물린 플랫폼은 읽기만 한다
            raise HTTPException(409, NOTIFY_SECRET_HUB_ONLY)
        changes = body.model_dump(exclude_unset=True)

        def work() -> dict[str, bool]:
            current = secretstore.telegram_load(cfg.telegram_path)
            merged = dict(current)
            for k, v in changes.items():
                if v is not None:
                    merged[k] = v.strip()
            if engine.store.get_settings().notify_enabled and not (merged.get("bot_token") and merged.get("chat_id")):
                raise ConfigError("알림이 켜져 있는 동안에는 봇 토큰과 chat_id를 비울 수 없습니다")
            try:
                saved = secretstore.telegram_save(cfg.telegram_path, changes.get("bot_token"), changes.get("chat_id"))
            except ValueError as e:
                raise ConfigError(str(e)) from None
            engine.notifier.target_saved(current, saved)
            return engine.notifier.configured()

        return {"telegram": await ctx.db(work)}

    @r.post("/api/notify/test")
    async def telegram_test():
        """텔레그램 테스트 알림."""
        if scope.attached():
            raise HTTPException(409, NOTIFY_TEST_HUB_ONLY)
        ok, detail = await engine.notifier.send_test()
        return {"ok": ok, "detail": detail}

    # ---- 확장 켜고 끄기와 확장 설정 ----
    def extensions_payload() -> dict[str, Any]:
        enabled = extensions.enabled_names(engine.store)
        active = [e.name for e in ctx.extensions.active]
        known = extensions.usable(ctx.extensions.cfg)
        shown = {e.name for e in known}  # 쓸 수 없는 확장과 이 설치본에 없는 확장은 빠진다
        return {"extensions": [{"name": e.name, "title": e.title or e.name, "description": e.description, "version": e.version,
                                "requires": list(e.requires), "addon_of": e.addon_of or None,
                                # 켜져 있어야 하는 플랫폼의 이름
                                "requires_platforms": [getattr(registry.find(p), "name", p) for p in getattr(e, "requires_platforms", ())],
                                "requires_platform_ids": list(getattr(e, "requires_platforms", ())),
                                "required_by": [x.name for x in known if e.name in x.requires],  # 끌 때 함께 꺼진다
                                "enabled": e.name in enabled, "active": e.name in active} for e in known],
                "restart_needed": sorted(n for n in enabled if n in shown) != sorted(active), "note": RESTART_NOTE,
                "ui": ctx.extensions.ui_manifest()}

    @r.get("/api/extensions")
    async def extensions_get():
        return await ctx.db(extensions_payload)

    extensions_lock = asyncio.Lock()

    async def save_extensions(enabled: list[str]):
        usable_names = {e.name for e in extensions.usable(ctx.extensions.cfg)}
        for name in enabled:
            if extensions.find(name) is not None and name not in usable_names:
                raise ConfigError(f"이 서버에서 쓸 수 없는 확장입니다: {name}")
        clean = extensions.validate_enabled(list(enabled))
        # 쓸 수 없어 숨긴 확장과 이 설치본에 모듈이 없는 확장의 저장된 켜짐은 그대로 둔다(되살리면 다시 켜진다).
        # BUILTIN에도 없는 이름(옛 확장 ID)은 버린다
        missing = extensions.missing_names()
        outside = extensions.BUILTIN.keys() - extensions.builtin_modules().keys()
        stored = await ctx.db(extensions.enabled_names, engine.store)
        clean += [n for n in stored if n not in clean and n not in usable_names and (n in missing or n in outside or extensions.find(n) is not None)]
        for name in clean:  # 켜져 있어야 하는 플랫폼이 꺼져 있으면 그 확장을 켤 수 없다
            ext = extensions.find(name)
            for pid in getattr(ext, "requires_platforms", ()) if ext else ():
                if not await ctx.db(engine.platform_on, pid):
                    platform = registry.find(pid)
                    raise ConfigError(f"{ext.title or name} 확장은 {platform.name if platform else pid}을(를) 먼저 켜야 켤 수 있습니다")
        await ctx.db(engine.store.set_extra, {extensions.ENABLED_KEY: clean})
        return await ctx.db(extensions_payload)

    @r.put("/api/extensions")
    async def extensions_put(body: ExtensionsBody):
        async with extensions_lock:
            return await save_extensions(body.enabled)

    @r.patch("/api/extensions")
    async def extensions_patch(body: ExtensionsPatchBody):
        async with extensions_lock:
            usable = extensions.usable(ctx.extensions.cfg)
            usable_names = {ext.name for ext in usable}
            for name in body.changes:
                if extensions.find(name) is None:
                    raise ConfigError(f"모르는 확장입니다: {name}")
                if name not in usable_names:
                    raise ConfigError(f"이 서버에서 쓸 수 없는 확장입니다: {name}")
            stored = await ctx.db(extensions.enabled_names, engine.store)
            enabled = [ext.name for ext in usable if body.changes.get(ext.name, ext.name in stored)]
            return await save_extensions(enabled)

    def active_extension(name: str):
        ext = next((e for e in ctx.extensions.active if e.name == name), None)
        if ext is None:
            raise HTTPException(404, "켜진 확장이 아닙니다")
        return ext

    @r.get("/api/extensions/{name}/settings")
    async def extension_settings_get(name: str):
        ext = active_extension(name)
        return {"settings": {k: await ctx.db(extensions.get_setting, engine.store, name, k) for k in ext.settings}}

    @r.patch("/api/extensions/{name}/settings")
    async def extension_settings_patch(name: str, body: dict[str, Any]):
        ext = active_extension(name)
        for key in body:
            spec = ext.settings.get(key)
            if spec is None:
                raise ConfigError(f"모르는 설정입니다: {key}")
            if spec.read_only:
                raise ConfigError(f"읽기 전용 설정이라 화면에서 바꿀 수 없습니다: {key}")
        ext_ctx = ctx.extensions.ctx(ext)
        await ext.settings_check(ext_ctx, body)
        clean = {extensions.setting_key(name, key): ext.settings[key].validate(value) for key, value in body.items()}
        await ctx.db(engine.store.set_extra, clean)
        ctx.forget_settings()
        await ext.settings_applied(ext_ctx, body)
        engine.events.emit("settings_changed", keys=sorted(clean))
        return await extension_settings_get(name)

    # ---- 외부 도구. 플랫폼 모듈이 밝힌 도구의 상태와 조작. 관리자 설정과 같은 접근 수준·요청 보호 ----
    def tool_owner(name: str):
        for platform in registry.all_platforms():
            if name in platform.tool_names and engine.platform_on(platform.id):  # 꺼진 플랫폼의 도구는 없다
                return platform
        raise HTTPException(404, "모르는 도구입니다")

    # ---- 정보. 주요 요소의 판. FFmpeg·외부 도구를 실행하므로 스레드에서 읽는다 ----
    @r.get("/api/about")
    async def about():
        enabled = await ctx.db(engine.store.enabled_platforms)
        disabled = await ctx.db(engine.store.disabled_platforms)
        data = await asyncio.to_thread(about_info.collect, cfg, enabled, disabled)
        data["extensions"] = await asyncio.to_thread(ctx.extensions.about)
        return data

    @r.get("/api/tools")
    async def tools():
        out = []
        for platform in registry.all_platforms():
            if platform.tool_names and await ctx.db(engine.platform_on, platform.id):
                for item in await ctx.db(platform.tool_status, cfg):
                    out.append({**item, "platform": platform.id})
        return {"tools": out}

    @r.post("/api/tools/{name}/{action}")
    async def tool_action(name: str, action: str):
        platform = tool_owner(name)
        try:
            return await asyncio.to_thread(platform.tool_action, cfg, name, action)
        except KeyError:
            raise HTTPException(404, "모르는 조작입니다") from None
        except PermissionError as e:
            raise HTTPException(403, str(e)[:200]) from None
        except ValueError as e:
            raise HTTPException(409, str(e)[:300]) from None

    return r
