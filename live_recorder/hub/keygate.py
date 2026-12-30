"""허브가 넘기는 접근 키 요청의 허브 쪽 일: 키 확인, 남은 대기 알리기, 끝난 뒤 차감·사용 기록·감사 기록.

경로의 권한과 "읽기인가 쓰기인가"는 플랫폼이 판정한다. 허브는 넘기기 전에 그 키의 두 한도가 풀릴 때까지 남은 시간을
신원에 싣고, 플랫폼이 답 머리글로 알려 준 종류만큼 차감한다. 함께 들어온 요청이 한도를 넘지 못하게, 넘겨 놓고 아직 끝나지
않은 요청 수를 여유에서 뺀다: 바꾸는 요청은 플랫폼이 읽기로 셀 수도 있어(채팅 도구 호출) 두 한도 모두에서 뺀다.
"""

from __future__ import annotations

import asyncio
import math
from typing import TYPE_CHECKING, Any

from fastapi import Request
from fastapi.responses import Response

from ..web import keyauth

if TYPE_CHECKING:
    from .context import HubContext

KINDS = ("read", "write")


def _holds(method: str) -> tuple[str, ...]:
    return ("read",) if method in keyauth.SAFE_METHODS else KINDS


async def identify(ctx: "HubContext", request: Request, value: str) -> dict[str, Any] | Response:
    """키를 확인한다. 맞으면 키 줄, 아니면 거부 응답."""
    return await keyauth.verify(ctx, request, value)


def open_request(ctx: "HubContext", key: dict[str, Any], method: str) -> dict[str, Any]:
    """본문을 다 받은 뒤, 넘기기 직전에 부른다. 신원에 실을 키 필드를 돌려주고, 이 요청을 진행 중으로 센다. 끝나면 꼭 release를 부른다."""
    out: dict[str, Any] = {"key_id": key["id"], "key_name": key["name"], "key_prefix": key["prefix"], "key_scope": key["scope"]}
    if key.get("extras"):
        out["key_extras"] = key["extras"]
    for kind in KINDS:
        wait = ctx.key_rates.wait(key["id"], kind, ctx.key_pending.get((key["id"], kind), 0))
        out[f"wait_{kind}_ms"] = int(math.ceil(wait * 1000))
    for kind in _holds(method):
        ctx.key_pending[(key["id"], kind)] = ctx.key_pending.get((key["id"], kind), 0) + 1
    return out


def release(ctx: "HubContext", key: dict[str, Any], method: str, charge: str | None) -> None:
    """넘긴 요청이 끝났다(실패·끊김 포함): 잡아 둔 자리를 풀고, 플랫폼이 알려 준 종류만큼 차감한다(실행하지 않았으면 None).
    답을 받기 전에 받는 쪽이 끊은 요청은 넘기기가 방식과 경로로 정한 종류를 넘긴다.
    기다리지 않는 함수다: 요청이 취소되어도 끝까지 돈다."""
    for kind in _holds(method):
        left = ctx.key_pending.get((key["id"], kind), 0) - 1
        if left > 0:
            ctx.key_pending[(key["id"], kind)] = left
        else:
            ctx.key_pending.pop((key["id"], kind), None)
    if charge in KINDS:
        ctx.key_rates.charge(key["id"], charge)


async def record(ctx: "HubContext", key: dict[str, Any], method: str, status: int, shape: str | None) -> None:
    """키의 마지막 사용 시각·횟수를 고치고, 바꾸는 요청은 플랫폼이 알려 준 경로 꼴로 한 줄 남긴다."""
    await asyncio.to_thread(ctx.keys.touch, key["id"])
    keyauth.audit(key, method, shape or keyauth.NO_ROUTE, status)
