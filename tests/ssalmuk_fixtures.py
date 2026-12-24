"""시청 확장 시험 보조(픽스처·서버 흉내). 공개 conftest에 시청 이름을 넣지 않으려고 따로 둔다."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from conftest import Harness
from live_recorder import web
from live_recorder.core import extensions, logs, secretstore
from live_recorder.ext.chzzk_log_ssalmuk import extension as watch_ext
from ssalmuk_fake_worker import FakeWorker
from test_web import PASSWORD, USER

NAME = "chzzk_log_ssalmuk"


class Clock:
    """벽시계와 단조 시계를 함께 움직인다."""

    def __init__(self, start: float | None = None) -> None:
        self.t = start if start is not None else time.time()
        self.m = 1000.0

    def __call__(self) -> float:
        return self.t

    def mono(self) -> float:
        return self.m

    def advance(self, sec: float) -> None:
        self.t += sec
        self.m += sec


@pytest.fixture
def fresh_watch_probe(monkeypatch):
    """확장은 프로세스에 하나라 큐 판단을 기억한다. 시험마다 새로 보게 하고 끝에서 되돌린다."""
    monkeypatch.setattr(watch_ext.EXTENSION, "_queue", None)
    monkeypatch.delenv("SSALMUK_WORKER_QUEUE", raising=False)
    monkeypatch.delenv("SSALMUK_WORKER_TEST_NOMOUNT", raising=False)
    yield monkeypatch
    watch_ext.EXTENSION._queue = None
    watch_ext.EXTENSION.service = None
    watch_ext.EXTENSION.broken = None


def make_queue(tmp_path: Path) -> Path:
    q = tmp_path / "watchq"
    q.mkdir(mode=0o700, exist_ok=True)
    return q


class WatchSite:
    """관리자 로그인한 서버. 확장 1초 루프는 멈춰 두고(간격을 길게) 시험이 service.step()을 직접 부른다."""

    def __init__(self, tmp_path, server, tools, monkeypatch, *, enabled=True, worker=True, dev=False, clock=None,
                 telegram=False, loop=False, prepare=None):
        self.tmp_path = tmp_path
        self.q = make_queue(tmp_path)
        monkeypatch.setenv("SSALMUK_WORKER_QUEUE", str(self.q))
        monkeypatch.setenv("SSALMUK_WORKER_TEST_NOMOUNT", "1")
        self.clock = clock or Clock()
        from live_recorder.ext.chzzk_log_ssalmuk import service as svc_mod

        if not loop:
            monkeypatch.setattr(svc_mod.WatchService, "interval", 3600.0)
        orig_init = svc_mod.WatchService.__init__
        fake = self.clock

        def init(svc, *a, **k):
            k.setdefault("clock", fake)
            k.setdefault("mono", fake.mono)
            orig_init(svc, *a, **k)

        monkeypatch.setattr(svc_mod.WatchService, "__init__", init)
        self.w = FakeWorker(self.q, dev=dev, clock=self.clock) if worker else None
        self.h = Harness(tmp_path, server, tools)
        if telegram:
            self.h.enable_telegram()
        if enabled:
            self.h.store.set_extra({extensions.ENABLED_KEY: [NAME]})
        if not secretstore.account_exists(self.h.cfg.account_path):
            secretstore.create_account(self.h.cfg.account_path, USER, PASSWORD)
        if prepare:
            prepare(self)
        logs.setup(self.h.cfg.log_dir, console=False)
        self.app = web.create_app(self.h.cfg, self.h.timings, disk_free=self.h.disk_free)
        self.client = TestClient(self.app, base_url="http://testserver", follow_redirects=False)
        self.csrf = ""

    @property
    def ext(self):
        return watch_ext.EXTENSION

    @property
    def svc(self):
        return watch_ext.EXTENSION.service

    @property
    def data_dir(self) -> Path:
        return self.h.cfg.data_dir / "ext" / NAME

    def __enter__(self):
        self.client.__enter__()
        r = self.client.post("/api/login", json={"username": USER, "password": PASSWORD})
        assert r.status_code == 200, r.text
        self.csrf = self.client.get("/api/session").json()["csrf"]
        return self

    def __exit__(self, *exc):
        self.client.__exit__(*exc)
        logs.setup(None, console=False)
        if self.w is not None:
            self.w.close()

    def call(self, method, path, **kwargs):
        return self.client.request(method, path, headers={"X-CSRF-Token": self.csrf}, **kwargs)

    def state(self) -> dict:
        r = self.client.get("/api/watch/state")
        assert r.status_code == 200, r.text
        return r.json()

    def step(self, n: int = 1, sec: float = 0.0) -> None:
        for _ in range(n):
            if sec:
                self.clock.advance(sec)
            self.svc.step()

    def live(self) -> None:
        """작업기를 살아 있는 상태(ok)로 만든다: hello·status를 쓰고 seq가 바뀌는 것을 보인다."""
        self.w.hello()
        self.w.status()
        self.step(sec=5.1)
        self.w.status()
        self.step(sec=2.1)
        assert self.svc.state == "ok", (self.svc.state, self.svc.code)

    def beat(self, sec: float = 2.1) -> None:
        self.w.status()
        self.step(sec=sec)

    def log_text(self) -> str:
        return self.h.log_text()


@pytest.fixture
def watch_site(tmp_path, server, tools, fresh_watch_probe):
    sites = []

    def make(**kwargs) -> WatchSite:
        site = WatchSite(tmp_path, server, tools, fresh_watch_probe, **kwargs)
        sites.append(site)
        return site

    yield make


def read_json(path: Path):
    return json.loads(Path(path).read_text())


# ---- 녹화기 쪽 자료(치지직 로그인·녹화 채널) ----
def rec_login(site, tag: str = "a") -> dict:
    """녹화기 치지직 자격 파일을 쓴다(쿠키 탭과 같은 저장). 값은 표식이 든 가짜 값."""
    from live_recorder.platforms import credentials as CR

    values = {n: f"SENTINEL{tag}{i}" + "q" * 24 for i, n in enumerate(CR.names("chzzk"))}
    CR.save(site.h.cfg, "chzzk", values)
    return values


def rec_logout(site) -> None:
    from live_recorder.platforms import credentials as CR

    CR.clear(site.h.cfg, "chzzk")


def rec_channel(site, cid: str, name: str = "채널", *, auto: bool = True):
    """녹화 채널(치지직)을 넣는다. 1순위는 GROUP_EVERY(5초)마다 다시 만든다."""
    return site.h.store.add_channel(cid, name, f"ch-{cid[:6]}", auto_record=auto, platform="chzzk")
