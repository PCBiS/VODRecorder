"""분석 한 자리와 다운로드 한 자리를 가진 영속 대기열.

- 수신 프로세스는 `live_recorder.downloads.worker`다.
- 작업에는 쿠키·API 주소·ffmpeg 경로·연결 수를 표준 입력으로만 넘긴다. 저장소에는 넣지 않는다.
- 완료 파일은 `completed/<작업ID>.mp4`가 아니라 다시보기 폴더에 이름으로 둔다. 같은 이름이 있으면 번호를 붙인다.
- 진행률을 수신 프로세스가 계산해 보낸다. 받은 바이트도 함께 센다.
- 분석 실패 항목은 정해진 오류 코드의 문장을 보여 준다(로그인 필요를 알 수 있게).
- 파일 관리자 잠금을 위해 진행 중인 작업의 경로를 알려 준다(`active_paths`).

일시정지·이어받기와 다운로드 시간대:
- 상태 `paused`(일시정지). 이유 `pause_reason`: user(사용자)·global(전체)·window(시간대)·recording(녹화 중)·
  space(여유 공간 부족)·queue(사용자가 재개해 차례를 기다림). user가 아닌 일시정지는 입장이 열리면 대기열 순서대로 다시 시작한다.
- 일시정지한 작업은 작업 폴더(부분 파일)를 남긴다. 재시작해도 일시정지로 남는다(`interrupted`와 다르다).
- 입장(admission)이 닫히면 새 작업을 시작하지 않고, 멈춰야 하는 이유면 받는 중인 작업을 일시정지한다.
- 전송 속도와 남은 시간은 최근 10초의 받은 양·진행률로 추정한다.
- 선택 다운로드에서 분석에 실패한 영상은 실패한 작업으로 남긴다.
"""

import asyncio
import json
import math
import os
import re
import shutil
import signal
import stat
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from collections import deque
from contextlib import nullcontext

from .. import lowprio
from ..core import naming
from ..core.gate import EXTRA
from ..core.pathguard import guard
from . import admission as adm
from .errors import ERROR_MESSAGES, NETWORK_CODES, ReplayError, ReplayFailure, ResumeVerificationFailure, classify_exception, safe_code
from . import resume as resume_state  # #17. 부분 파일의 받은 양(이어받기 기록). 메서드 resume와 이름이 겹치지 않게
from .resume import has_prior
from ..instance import scope
from ..instance.peers import Alone
from .store import DB_NAME, DEFAULT_PLATFORM, LOCK_NAME, Store, canonical, directory, safe_path
from . import api
from .media import MAX_ITEMS, parse_section

TERMINAL = {'completed', 'failed', 'cancelled', 'interrupted'}
EXTENSION_OFF = 'extension'  # 작업 종류의 확장이 꺼져 멈춘 작업(멈춘 이유)
# 재개했지만 입장이 닫혀 바로 받지 못할 때 남기는 이유(작업 로그·재개 응답)와, 입장이 열려 시작할 때의 문장
RESUME_WAIT = {
    'recording': '실시간 녹화 중이라 지금은 받지 않습니다. 녹화와 마무리가 끝나면 자동으로 이어받습니다.',
    'window': '다운로드 시간대 밖이라 지금은 받지 않습니다. 시간대가 열리면 자동으로 이어받습니다.',
    'space': '다시보기 폴더의 여유 공간이 부족해 지금은 받지 않습니다. 공간이 생기면 자동으로 이어받습니다.',
    'global': '전체 일시정지 중이라 지금은 받지 않습니다. 전체 재개를 누르면 이어받습니다.',
}
RESUME_WAIT_OTHERS = '다른 플랫폼이 녹화 중이라 지금은 받지 않습니다. 녹화와 마무리가 끝나면 자동으로 이어받습니다.'
RESUME_SOLO = '전체 일시정지는 그대로 두고 이 작업만 받습니다.'
RESUME_START = {
    'recording': '녹화와 마무리가 끝나 재개한 작업을 시작합니다.',
    'window': '다운로드 시간대가 열려 재개한 작업을 시작합니다.',
    'space': '여유 공간이 생겨 재개한 작업을 시작합니다.',
    'global': '전체 일시정지가 풀려 재개한 작업을 시작합니다.',
}
SAFE_STAGES = {'analyzing', 'downloading', 'validating', 'finalizing'}
OWNER = 'admin'  # 관리자 계정은 하나다. 저장 형식의 owner 열은 그대로 둔다
WORK_DIR = '.work'
WORKER_LINE_LIMIT = 8 * 1024 * 1024  # 수신·분석 작업기가 내는 JSON 한 줄 상한(영상 50개·긴 제목·화질 목록)


def now():
    return datetime.now(timezone.utc).isoformat()


def clean_text(value, length=500):
    """표시 문자열 정리. 화면용 문자열이 주소를 옮기는 통로가 되지 않게 한다."""
    text = re.sub(r'[\x00-\x1f\x7f]', ' ', str(value or ''))
    text = re.sub(r'https?://\S+', '[주소]', text, flags=re.IGNORECASE)
    return text[:length]


ACTIVE = ('queued', 'running', 'finalizing', 'cancelling', 'paused')
UNFINISHED = ('failed', 'cancelled', 'interrupted')  # 끝났지만 받지 못한 작업. 내역을 지울 수 있다
UNFINISHED_KEEP = timedelta(days=7)  # 이만큼 지난 실패·취소·중단 내역은 스스로 정리한다
MAX_SELECT = 30
# 작업 목록 상태 필터. 확인 필요가 기본이고 완료는 완료 필터에서만 보인다. 일시정지는 확인 필요·진행에 든다
JOB_FILTERS = {'attention': ('queued', 'running', 'finalizing', 'cancelling', 'paused', 'failed', 'interrupted'),
               'active': ACTIVE, 'failed': ('failed', 'interrupted', 'cancelled'), 'completed': ('completed',)}
SPEED_WINDOW = 10.0  # 속도·남은 시간을 재는 구간(초)
NETWORK_BACKOFF = (30.0, 60.0, 120.0, 300.0)  # 회선 단절 연속 실패 대기 간격(초)
RESUME_MESSAGES = {  # 이어받기·처음부터 받기를 작업에 적는 문장
    'not_resumable': '구간 받기는 이어받을 수 없어 처음부터 다시 받습니다.',
    'no_range': '영상 서버가 범위 요청을 받지 않아 처음부터 다시 받습니다.',
    'changed': '영상 정보가 바뀌어 처음부터 다시 받습니다.',
    'mismatch': '부분 파일이 서버 내용과 맞지 않아 처음부터 다시 받습니다.',
    'no_state': '이어받을 기록이 없어 처음부터 다시 받습니다.',
    'unsupported': '이 재생목록 형식은 이어받을 수 없어 처음부터 다시 받습니다.',
}


class JobSuspended(Exception):
    """받는 중인 작업을 일시정지한다(이유: admission.REASON_LABELS)."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def estimate(samples, total_bytes):
    """(시각, 받은 바이트, 진행률) 표본으로 (초당 바이트, 남은 초)를 추정한다. 모르면 남은 초는 None."""
    if len(samples) < 2:
        return 0, None
    t0, b0, p0 = samples[0]
    t1, b1, p1 = samples[-1]
    span = t1 - t0
    if span <= 0:
        return 0, None
    speed = max(0.0, (b1 - b0) / span) if b0 is not None and b1 is not None else 0.0
    eta = None
    if total_bytes and b1 is not None and speed > 0:
        eta = max(0.0, (total_bytes - b1) / speed)
    elif p0 is not None and p1 is not None and p1 > p0:
        eta = max(0.0, (100.0 - p1) * span / (p1 - p0))
    return speed, None if eta is None else round(eta)


def video_key(url):
    """중복 판단 열쇠. 작업 종류가 정한다(다시보기는 영상 번호, 클립은 `clip:` 접두사를 붙인 클립 ID).
    꺼진 확장의 종류도 알아본다(받은 기록은 남아 있다)."""
    found = video_key_and_platform(url)
    return found[0] if found else None


def video_key_and_platform(url):
    """중복 판단 열쇠와 그 주소를 맡는 작업 종류의 플랫폼. 플랫폼을 밝히지 않은 종류는 저장소의 기본 플랫폼이다."""
    try:
        p, kind = api.parse_any(url)
    except (ReplayFailure, TypeError, ValueError):
        return None
    return kind.module().key(p), kind.platform or scope.platform() or DEFAULT_PLATFORM


def parse_url(url):
    """켜진 작업 종류로 주소를 알아본다. 꺼진 확장의 주소면 ReplayError(400, "<이름> 확장이 꺼져 있습니다")."""
    try:
        return api.parse(url)
    except api.DisabledKind as e:
        raise ReplayError(400, e.message) from None


class ReplayManager:
    def __init__(self, state_dir, download_root, min_free_bytes=5 * 1024 ** 3, worker_command=None,
                 analysis_timeout=180, job_timeout=86400, download_base=None, legacy_root=None, legacy_base=None,
                 legacy_excluded=(), *, ffprobe='ffprobe', ffmpeg='ffmpeg',
                 task_extras: Callable[[str | None], dict] | None = None, disk_free: Callable[[Path], int] | None = None,
                 low_priority: Callable[[], bool] | None = None, admission: Callable[[], dict] | None = None,
                 poll: float = 1.0, monitor_interval: float = .5, request_gate: Callable[[str], Any] | None = None,
                 preallocate: Callable[[], bool] | None = None, peers: Alone | None = None,
                 db_name: str = DB_NAME, lock_name: str = LOCK_NAME,
                 network_backoff: tuple[float, ...] | list[float] = NETWORK_BACKOFF):
        self.request_gate = request_gate  # 플랫폼 요청 창구(중심부의 것을 확장 접점으로 받는다)
        self.root = safe_path(download_root)
        self.download_base = safe_path(download_base) if download_base is not None else self.root.parent
        if not self.root.is_relative_to(self.download_base):
            raise ValueError('outside_download_base')
        # 옛 폴더 찾기·이름 피하기에서 내려가지 않을 폴더(호출부가 만든다)
        self.legacy_excluded = tuple(Path(os.path.abspath(p)) for p in legacy_excluded)
        self.legacy_base = None
        self.legacy_root = None
        if legacy_root is not None and scope.platform() is not None:
            try:
                base = Path(os.path.realpath(legacy_base)) if legacy_base is not None else self.download_base
                lroot = Path(os.path.realpath(legacy_root))
                if lroot.is_relative_to(base) and not self._is_excluded_path(lroot):
                    self.legacy_base = base
                    self.legacy_root = safe_path(lroot)
            except (OSError, ValueError):
                self.legacy_base = None
                self.legacy_root = None
        self.root = directory(self.root)
        self.work_root = directory(self.root / WORK_DIR)
        self.min_free_bytes = max(0, int(min_free_bytes))
        self.analysis_timeout = max(.05, float(analysis_timeout))
        self.job_timeout = max(.05, float(job_timeout))
        self.ffprobe = ffprobe
        self.ffmpeg = ffmpeg
        self.task_extras = task_extras or (lambda platform=None: {})
        self.disk_free = disk_free or (lambda path: shutil.disk_usage(path).free)
        self.low_priority = low_priority or (lambda: False)
        self.peers = peers or Alone()  # 같은 저장소를 쓰는 다른 플랫폼
        self.preallocate = preallocate or (lambda: True)  # 저장 공간 미리 잡기(설정 replay_preallocate)
        self.admission = admission or adm.open_state  # 전체 일시정지·시간대·녹화 중
        self.poll = max(.05, float(poll))  # 입장이 닫혀 있을 때 다시 보는 간격
        self.monitor_interval = max(.05, float(monitor_interval))
        self.command = list(worker_command) if worker_command is not None else [sys.executable, '-m', 'live_recorder.downloads.worker']
        if not self.command or any(not isinstance(x, str) for x in self.command):
            raise ValueError('invalid_worker_command')
        self.store = Store(state_dir, db_name=db_name, lock_name=lock_name)
        self.db = self.store.db
        self.wake = {'analysis': asyncio.Event(), 'job': asyncio.Event(), 'retention': asyncio.Event()}
        self.tasks = []
        self.processes = {}
        self.done = {}
        self.publishing = {}
        self.cancel_requested = set()
        self.suspend_labels = {}  # 작업 ID → 입장 상태가 준 멈춘 까닭의 글(다른 플랫폼의 녹화 등)
        self.receiving = set()  # 수신 프로세스를 띄운(띄우는) 다운로드
        self.suspend_requests = {}  # 작업 ID → 일시정지 이유. 받는 중인 작업을 멈출 때 쓴다
        self.held = set()  # 부분 파일을 남겨 둔 일시정지 작업(잠금)
        self.reserve = {}  # 받는 중인 작업 ID → 앞으로 더 쓸 공간
        self.claim_need = 0  # 차례가 된 작업이 시작하려면 더 있어야 하는 공간
        self.network_backoff = tuple(max(0.0, float(x)) for x in network_backoff) or NETWORK_BACKOFF
        self._net_streak = 0  # 회선 단절 연속 실패 수
        self._net_until = 0.0
        self._net_retry_at = None
        self._net_fails = {}  # 작업 ID → 연속 회선 실패 수
        self.close_task = None
        self.stopping = False
        self.closed = False
        with self.db:
            # 재시작하면 끝나지 않은 작업은 interrupted로 남긴다. 자동으로 다시 받지 않는다.
            # 일시정지한 작업은 일시정지로 남기고 부분 파일도 남긴다
            # 꺼진 확장의 작업은 지우거나 끊지 않는다: 부분 파일을 남긴 채 "확장 꺼짐"으로 멈춰 두고,
            # 그 확장을 다시 켜면 대기열 순서대로 이어서 받는다(일시정지·시간대 규칙을 따른다)
            for row in self.db.execute("SELECT owner,payload FROM records WHERE kind='job' AND status NOT IN ('completed','failed','cancelled','interrupted')").fetchall():
                data = json.loads(row['payload'])
                if api.find_kind(data.get('kind') or 'video') is None and not (data['status'] == 'paused' and data.get('pause_reason') == 'user'):
                    data.update(status='paused', stage='paused', pause_reason=EXTENSION_OFF, updated_at=now(),
                                speed_bps=0, eta_seconds=None)
                    self.store.save('job', row['owner'], data)
            for row in self.db.execute("SELECT kind,owner,payload FROM records WHERE status NOT IN ('completed','failed','cancelled','interrupted','paused')").fetchall():
                data = json.loads(row['payload'])
                data.update(status='interrupted', updated_at=now(), error='서버가 중단되었습니다. 다시 시도해 주세요.')
                if row['kind'] == 'job':
                    data.update(stage='interrupted', can_download=False, speed_bps=0, eta_seconds=None, run_while_paused=False)
                self.store.save(row['kind'], row['owner'], data)
                if row['kind'] == 'analysis' and data.get('_auto'):
                    self._auto_fail(row['owner'], data, 'interrupted', None, '서버가 중단되었습니다. 다시 시도해 주세요.')
                if not data.get('_resume_unverified'):
                    self._cleanup(self.work_root / data['id'])
            # 받은 영상 기억이 없던 저장소는 남아 있는 완료 작업 내역에서 채운다
            for row in self.db.execute("SELECT payload FROM records WHERE kind='job' AND status='completed'").fetchall():
                self._remember(json.loads(row['payload']))
            self.held = {row['id'] for row in self.db.execute(
                "SELECT id FROM records WHERE kind='job' AND (status='paused' OR "
                "(status IN ('failed','interrupted') AND json_extract(payload,'$._resume_unverified')=1))")}
        # 이어받을 수 있는 부분 파일은 남기고 나머지 임시 폴더를 정리한다.
        for entry in list(self.work_root.iterdir()):
            if re.fullmatch('[0-9a-f]{32}', entry.name) and entry.name not in self.held:
                self._cleanup(entry)

    @staticmethod
    def public(value):
        return {key: val for key, val in value.items() if not key.startswith('_')}

    def _get(self, kind, owner, ident):
        if not isinstance(ident, str) or not re.fullmatch('[0-9a-f]{32}', ident):
            raise ReplayError(404, '항목을 찾을 수 없습니다.')
        value = self.store.get(kind, owner, ident)
        if value is None:
            raise ReplayError(404, '항목을 찾을 수 없습니다.')
        return value

    def _save(self, kind, owner, value):
        with self.db:
            self.store.save(kind, owner, value)

    def _log(self, ident, message, level='info'):
        # 정해진 문장만 쓴다. 수신 프로세스나 도구의 예외 문장은 넣지 않는다
        with self.db:
            self.db.execute('INSERT INTO logs(job,at,level,message) VALUES(?,?,?,?)', (ident, now(), level, message))
            self.db.execute('DELETE FROM logs WHERE job=? AND seq NOT IN (SELECT seq FROM logs WHERE job=? ORDER BY seq DESC LIMIT 200)', (ident, ident))

    def _remember(self, job):
        found = video_key_and_platform(job.get('url'))
        if found and found[0] and isinstance(job.get('filename'), str):
            key, platform = found
            quality = str(job.get('quality') or '')
            # 플랫폼 칸에 실제 플랫폼을 쓴다(칸의 기본값에 기대지 않는다)
            self.db.execute('INSERT OR REPLACE INTO downloads(platform,video,quality,title,filename,completed_at) VALUES(?,?,?,?,?,?)',
                            (platform, key, quality, str(job.get('title') or ''), job['filename'],
                             job.get('completed_at') or job.get('updated_at') or now()))
            # 예전에 기본값으로 찍힌 같은 영상·화질의 줄은 지우지 않는다(열쇠만으로는 다른 플랫폼의 영상이 아니라고
            # 단정할 수 없다). 상태를 읽는 쪽(video_states)은 열쇠로 모아 보므로 두 줄이어도 하나로 보인다

    def _pending_auto(self):
        """선택 다운로드로 분석 대기·진행 중인 영상. 작업이 만들어지기 전까지는 "대기"로 본다."""
        out = {}
        for row in self.db.execute("SELECT payload FROM records WHERE kind='analysis' AND status IN ('queued','running')"):
            data = json.loads(row[0])
            if data.get('_auto'):
                for url, title in zip(data['_urls'], data['_auto'].get('titles', [])):
                    out[video_key(url)] = title
        return out

    @staticmethod
    def _is_file_quiet(path: Path) -> bool:
        try:
            return safe_path(path).is_file()
        except (OSError, ValueError):
            return False

    def _is_excluded_path(self, path: Path | None) -> bool:
        if path is None or not self.legacy_excluded:
            return False
        try:
            real = safe_path(path)
        except (OSError, ValueError):
            return True
        return any(real.is_relative_to(ex) for ex in self.legacy_excluded)

    def _legacy_dirs(self) -> tuple[Path, ...]:
        """이름 충돌 검사 등에서 함께 볼 읽기 전용 옛 폴더 목록(제외 폴더 안이면 빈 목록)."""
        if self.legacy_root is None or self._is_excluded_path(self.legacy_root):
            return ()
        return (self.legacy_root,)

    def _legacy_file_quiet(self, name: str) -> bool:
        if self.legacy_root is None or self._is_excluded_path(self.legacy_root):
            return False
        target = self.legacy_root / name
        if self._is_excluded_path(target):
            return False
        return self._is_file_quiet(target)

    def _existing_legacy_under(self, base: Path | None, root: Path | None, name: str) -> Path | None:
        if self._is_excluded_path(root):
            return None
        found = self._existing_under(base, root, name)
        if found is None or self._is_excluded_path(found):
            return None
        return found

    def _is_in_download_base_or_unsafe(self, root: Path) -> bool:
        try:
            return safe_path(root).is_relative_to(safe_path(self.download_base))
        except (OSError, ValueError):
            return True

    def video_states(self, keys):
        """목록 상태 칸: downloaded·missing·queued·running·failed 또는 None."""
        keys = set(keys)
        states = {}
        for row in self.db.execute("SELECT video,filename FROM downloads"):
            if row['video'] in keys:
                name = row['filename']
                exists = Path(name).name == name and (
                    self._is_file_quiet(self.root / name)
                    or self._legacy_file_quiet(name)
                )
                if exists or states.get(row['video']) != 'downloaded':
                    states[row['video']] = 'downloaded' if exists else 'missing'
        rank = {'failed': 1, 'queued': 2, 'running': 3}
        for row in self.db.execute("SELECT status,payload FROM records WHERE kind='job' AND status IN "
                                   "('queued','running','finalizing','cancelling','paused','failed','interrupted')"):
            key = video_key(json.loads(row['payload']).get('url'))
            if key not in keys:
                continue
            state = {'queued': 'queued', 'paused': 'queued', 'failed': 'failed', 'interrupted': 'failed'}.get(row['status'], 'running')
            current = states.get(key)
            if current in ('downloaded', 'missing') and state == 'failed':
                continue
            if current is None or rank.get(state, 0) > rank.get(current, 0):
                states[key] = state
        for key in self._pending_auto():
            if key in keys and states.get(key) not in ('running',):
                states[key] = 'queued'
        return states

    def duplicates(self, entries):
        """(열쇠, 제목) 목록 가운데 이미 받았거나 대기·진행 중인 것의 제목."""
        states = self.video_states(key for key, _ in entries)
        return [title for key, title in entries if states.get(key) not in (None, 'failed')]

    def _check_duplicates(self, entries, confirm):
        if confirm is True:
            return
        titles = self.duplicates(entries)
        if titles:
            raise ReplayError(409, '이미 받았거나 대기·진행 중인 영상이 있습니다. 확인한 뒤 다시 요청하십시오',
                              {'duplicates': titles[:MAX_SELECT]})

    async def select_download(self, owner, entries, confirm=False, targets=None):
        """고른 영상(주소, 제목)을 분석한 뒤 기본 화질(best)로 작업을 만든다. 분석·다운로드는 하나씩 차례로.
        목록(채널 다시보기)에서 고르는 일은 그 종류를 내놓은 확장이 하고 주소만 넘긴다(downloads 공개 접점)."""
        self._available()
        if not isinstance(entries, list) or not 1 <= len(entries) <= MAX_SELECT:
            raise ReplayError(400, f'한 번에 1~{MAX_SELECT}개를 고르십시오.')
        urls, titles, marks = [], [], []
        for index, (url, title) in enumerate(entries):
            url = parse_url(url)[0]['url']
            if url not in urls:
                urls.append(url)
                titles.append(clean_text(title, 300))
                # 채널 목록에서 고른 영상은 그 채널(플랫폼:채널 ID)을 적어 둔다. 채널별 시간대 규칙이 이것을 본다
                mark = targets[index] if isinstance(targets, list) and index < len(targets) else None
                marks.append(mark if isinstance(mark, str) and len(mark) <= 130 else None)
        self._check_duplicates([(video_key(u), t) for u, t in zip(urls, titles)], confirm)
        self._capacity(owner, len(urls))
        if self.db.execute("SELECT count(*) FROM records WHERE kind='analysis' AND status IN ('queued','running')").fetchone()[0] >= 20:
            raise ReplayError(429, '분석 대기열이 가득 찼습니다.')
        data = {'id': uuid.uuid4().hex, 'status': 'queued', 'items': [], '_urls': urls,
                '_auto': {'titles': titles, 'quality': 'best', 'targets': marks}, 'created_at': now(), 'updated_at': now(),
                'error': None, 'warnings': []}
        self._save('analysis', owner, data)
        self.wake['analysis'].set()
        return {'queued': len(urls), 'analysis_id': data['id']}

    def _auto_jobs(self, owner, analysis):
        """선택 다운로드의 분석이 끝나면 영상마다 기본 화질로 작업을 만든다.

        분석에 실패한 영상(로그인 필요 등)은 조용히 빠지지 않게 그 이유를 적은 실패 작업으로 남긴다.
        이 작업을 재시도하면 수신 프로세스가 다시 분석하고 같은 규칙으로 화질을 고른다.
        """
        from ..core.quality import Track, select
        rule = analysis['_auto'].get('quality', 'best')
        titles = dict(zip(analysis['_urls'], analysis['_auto'].get('titles', [])))
        marks = dict(zip(analysis['_urls'], analysis['_auto'].get('targets') or []))
        jobs, failed = [], []
        for item in analysis['items']:
            title = item.get('title') or titles.get(item.get('url')) or item.get('url') or ''
            if item.get('error') or not item.get('qualities'):
                code = item.get('error_code') or 'not_ready'
                failed.append(self._auto_failed_job(item.get('url') or '', title, rule, 'failed', code, item.get('error') or ERROR_MESSAGES[safe_code(code)]))
                continue
            tracks = [Track(q['id'], q.get('height'), None, None) for q in item['qualities']]
            chosen = select(tracks, rule)
            quality = chosen.track_id if chosen else item['qualities'][0]['id']
            try:
                spec = self.validate_options({'quality': quality, 'section': None}, item)
            except (ValueError, TypeError, ReplayFailure):
                failed.append(self._auto_failed_job(item['url'], title, rule, 'failed', 'engine_operation_failed',
                                                    ERROR_MESSAGES['engine_operation_failed']))
                continue
            jobs.append(self._new_job(spec))
            if marks.get(item.get('url')):
                jobs[-1]['policy_target'] = marks[item['url']]
        for job in failed:
            if marks.get(job.get('url')):
                job['policy_target'] = marks[job['url']]
        with self.db:
            for job in jobs + failed:
                self.store.save('job', owner, job)
        for job in jobs:
            self._log(job['id'], '선택 다운로드로 대기열에 등록했습니다.')
        for job in failed:
            self._log(job['id'], f"선택 다운로드의 영상 분석에 실패했습니다. {job['error']}", 'error')
        if jobs:
            self.wake['job'].set()
        return len(jobs)

    def _auto_failed_job(self, url, title, rule, status, code, message):
        """분석하지 못한 선택 다운로드 영상의 작업. 화질은 다시 시도할 때 규칙으로 고른다."""
        try:
            parsed, _ = api.parse_any(url)
        except (ReplayFailure, TypeError, ValueError):
            parsed = {'platform': '', 'kind': ''}
        job = self._new_job({'url': url, 'platform': parsed['platform'], 'kind': parsed['kind'], 'title': clean_text(title, 300),
                             'quality': None, 'quality_rule': rule, 'quality_label': '', 'section': None,
                             'duration_seconds': None, 'filename_hint': None})
        job.update(status=status, stage=status, error=message, error_code=safe_code(code) if status == 'failed' and code else None)
        return job

    def _auto_fail(self, owner, analysis, status, code, message):
        """선택 다운로드의 분석 자체가 실패·중단됐을 때: 고른 영상마다 실패(중단) 작업을 남긴다. 저장소 트랜잭션 안에서 부른다."""
        auto = analysis.get('_auto') or {}
        rule = auto.get('quality', 'best')
        jobs = [self._auto_failed_job(url, title, rule, status, code, message)
                for url, title in zip(analysis.get('_urls', []), auto.get('titles', []))]
        analysis['_auto'] = None
        self.store.save('analysis', owner, analysis)
        for job in jobs:
            self.store.save('job', owner, job)
            self.db.execute('INSERT INTO logs(job,at,level,message) VALUES(?,?,?,?)',
                            (job['id'], now(), 'error', f'선택 다운로드의 영상 분석에 실패했습니다. {message}'))
        return len(jobs)

    def active_count(self):
        """대기·진행 중인 작업 수(선택 다운로드로 분석을 기다리는 영상 포함). 일시정지한 작업은 넣지 않는다."""
        busy = tuple(s for s in ACTIVE if s != 'paused')
        jobs = self.db.execute(f"SELECT count(*) FROM records WHERE kind='job' AND status IN ({','.join('?' * len(busy))})", busy).fetchone()[0]
        return jobs + len(self._pending_auto())

    async def cancel_active(self, owner):
        """대기·진행 중인 작업과 선택 다운로드의 분석 대기를 모두 취소한다."""
        self._available()
        count = 0
        with self.db:
            for row in self.db.execute("SELECT payload FROM records WHERE kind='analysis' AND owner=? AND status IN ('queued','running')", (owner,)).fetchall():
                data = json.loads(row[0])
                if data.get('_auto'):
                    count += len(data['_urls'])
                    if data['status'] == 'queued':
                        data.update(status='failed', error='전체 취소로 취소했습니다.', updated_at=now())
                    data['_auto'] = None  # 분석 중이면 분석만 마치고 작업은 만들지 않는다
                    self.store.save('analysis', owner, data)
        # 일시정지한 작업은 넣지 않는다(부분 파일이 실수로 지워지지 않게. 줄에서 하나씩 취소한다)
        for row in self.db.execute("SELECT id FROM records WHERE kind='job' AND owner=? AND status IN ('queued','running','finalizing')", (owner,)).fetchall():
            await self.cancel(owner, row['id'])
            count += 1
        return {'cancelled': count}

    def has_active_work(self):
        return self.db.execute("SELECT 1 FROM records WHERE status NOT IN ('completed','failed','cancelled','interrupted') LIMIT 1").fetchone() is not None

    def active_paths(self):
        """진행 중인 다운로드의 작업 폴더와 내보내는 중인 파일.

        일시정지한 작업의 부분 파일(작업 폴더와 그 안의 파일)도 잠근다. 잠긴 파일의 상위 폴더도 함께 잠긴다."""
        paths = [self.work_root / ident for ident in self.processes]
        paths += [self.work_root / ident for ident in self.done]
        paths += list(self.publishing.values())
        for ident in list(self.held):
            work = self.work_root / ident
            paths.append(work)
            paths += [work / name for name in ('video.mp4', 'resume.json', 'seg')]
        return paths

    # ---- 입장과 일시정지 ----
    def _network_retry_at(self):
        if self._net_until and time.monotonic() < self._net_until:
            return self._net_retry_at
        self._net_until = 0.0
        self._net_retry_at = None
        return None

    def _net_failed(self, ident):
        self._net_streak += 1
        self._net_fails[ident] = self._net_fails.get(ident, 0) + 1
        delay = self.network_backoff[min(self._net_streak - 1, len(self.network_backoff) - 1)]
        self._net_until = time.monotonic() + delay
        self._net_retry_at = (datetime.now(timezone.utc) + timedelta(seconds=delay)).isoformat()

    def _net_reset(self):
        self._net_streak = 0
        self._net_until = 0.0
        self._net_retry_at = None
        self._net_fails.clear()

    def _net_wake(self, ident=None):
        self._net_until = 0.0
        self._net_retry_at = None
        if ident is not None:
            self._net_fails.pop(ident, None)

    def _order_jobs(self, rows):
        if not self._net_fails:
            return rows
        return sorted(rows, key=lambda r: self._net_fails.get(json.loads(r['payload'])['id'], 0) // 5)

    def _free_to_start(self):
        """새로 시작할 때 볼 여유 공간: 직접 잰 값에서 다른 플랫폼이 쓰겠다고 알린 양을 뺀다."""
        return self.peers.free_to_start(int(self.disk_free(safe_path(self.root))), self.min_free_bytes)

    def gate(self, need=None, target=None, running=None):
        """지금의 입장 상태. 여유 공간(최소 여유 공간)은 관리자가 잰다.
        target(작업의 `policy_target`)을 주면 그 채널의 시간대 규칙으로 따진 상태다.

        여유 공간 판단에는 받는 방식이 더 쓸 공간(need)을 더한다. HLS형은 조각과 담은 결과가 함께 있어
        영상 크기의 두 배가 든다. 크기를 모르면 더하지 않는다. need를 주지 않으면 받는 중이거나 차례를 기다리는 작업의 몫을 쓴다.

        running이면 받는 중인 작업이다. 그 몫은 이미 다른 플랫폼에 알렸으므로 직접 잰 여유로만 본다. 다른 플랫폼이 시작하며
        잠깐 크게 알리는 양 때문에 받던 것이 멈추지 않는다."""
        try:
            state = dict(self.admission(target) if target else self.admission())
        except Exception:  # noqa: BLE001 - 판단에 실패하면 열지 않는다
            state = dict(adm.open_state(), open=False, reason='global', suspend=False, error='입장 상태를 읽지 못했습니다')
        if need is None:
            need = max([self.claim_need, *self.reserve.values()])
            running = bool(self.receiving)
        try:
            free = self.disk_free(safe_path(self.root)) if running else self._free_to_start()
            low = free < self.min_free_bytes + max(0, int(need))
        except (OSError, ValueError):
            low = True
        state['space_need'] = max(0, int(need))
        return adm.with_network(adm.with_space(state, low), self._network_retry_at())

    @staticmethod
    def space_need(job, on_disk=None, prealloc=True):
        """작업이 앞으로 더 쓸 공간. HLS형(조각 받기)은 추정 크기의 두 배에서 이미 받은 조각을 뺀다.
        미리 잡는 범위 받기(file)는 수신 프로세스가 모자란다고 알린 양(prealloc_need)을 쓴다. 수신 프로세스의
        판단(예산 = 여유 공간 - 최소 여유 공간)과 같은 기준이라 멈췄다 바로 다시 뜨기를 되풀이하지 않는다. 그 값이 없으면
        영상 크기에서 이미 쥔 공간(allocated_bytes)을 뺀다. 미리 잡기를 껐으면(prealloc=False) 더하지 않는다."""
        estimate = job.get('size_estimate')
        if job.get('space_mode') == 'file':
            if not prealloc:
                return 0
            need = job.get('prealloc_need')
            if type(need) is int and need >= 0:
                return need
            if type(estimate) is int and estimate > 0:
                have = on_disk if on_disk is not None else (job.get('allocated_bytes') or 0)
                return max(0, estimate - int(have))
            return 0
        if job.get('space_mode') != 'hls' or type(estimate) is not int or estimate <= 0:
            return 0
        have = on_disk if on_disk is not None else (job.get('partial_bytes') or job.get('downloaded_bytes') or 0)
        return max(0, 2 * estimate - int(have))

    def paused_count(self):
        return self.db.execute("SELECT count(*) FROM records WHERE kind='job' AND status='paused'").fetchone()[0]

    def solo_count(self):
        """전체 일시정지를 무시하고 받기로 표시한 끝나지 않은 작업 수."""
        return self.db.execute(
            "SELECT count(*) FROM records WHERE kind='job' "
            "AND status NOT IN ('completed','failed','cancelled','interrupted') "
            "AND json_extract(payload,'$.run_while_paused')=1").fetchone()[0]

    def clear_solo(self):
        """전체 일시정지 스위치를 바꾸거나 다시 눌렀을 때 모든 작업의 단독 실행 표시를 지운다."""
        with self.db:
            rows = self.db.execute(
                "SELECT owner,payload FROM records WHERE kind='job' "
                "AND status NOT IN ('completed','failed','cancelled','interrupted') "
                "AND json_extract(payload,'$.run_while_paused')=1").fetchall()
            for row in rows:
                data = json.loads(row['payload'])
                data.update(run_while_paused=False, updated_at=now())
                self.store.save('job', row['owner'], data)
        return len(rows)

    @staticmethod
    def _partial_size(work, allocated=False):
        """작업 폴더(부분 파일)에 받아 둔 양. 조각 폴더(seg)와 나눠 받는 폴더까지 센다.

        범위 받기는 결과 파일을 전체 크기로 미리 잡는다(받지 않은 곳은 비어 있다). 그 파일 크기(st_size)를 더하면
        받은 양이 아니라 영상 전체 크기가 된다. 그래서 범위 받기 파일은 그 폴더의 이어받기 기록이
        적은 받은 범위의 합으로 센다(이어받을 때 "받아 둔 … 다음부터"와 같은 값). 나머지 파일은 실제로 차지한 양
        (블록 수, 파일 크기를 넘지 않게)으로 센다. 이어받기 기록 파일은 세지 않는다.

        allocated=True면 모든 파일을 실제로 차지한 양으로 센다(미리 잡은 파일이 이미 쥔 공간, 여유 공간 판단용)."""
        total = 0
        stack = [Path(work)]
        while stack:
            folder = stack.pop()
            try:
                entries = list(os.scandir(folder))
            except OSError:
                continue
            state = resume_state.load(folder)
            ranged = (state or {}).get('kind') == 'range' and isinstance(state.get('done'), list) and type(state.get('size')) is int
            for entry in entries:
                if entry.is_symlink():
                    continue
                if entry.is_dir(follow_symlinks=False):
                    stack.append(Path(entry.path))
                elif entry.is_file(follow_symlinks=False):
                    if entry.name in (resume_state.STATE, resume_state.STATE + '.tmp'):
                        continue  # 이어받기 기록은 받은 영상이 아니다
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if ranged and not allocated and info.st_size == state['size']:
                        try:
                            total += resume_state.covered([[int(a), int(b)] for a, b in state['done'] if 0 <= int(a) < int(b) <= state['size']])
                        except (TypeError, ValueError):
                            total += min(info.st_size, getattr(info, 'st_blocks', info.st_size // 512 + 1) * 512)
                        ranged = False  # 한 폴더의 범위 받기 파일은 하나다
                    else:
                        total += min(info.st_size, getattr(info, 'st_blocks', info.st_size // 512 + 1) * 512)
        return total

    async def pause(self, owner, ident):
        """대기 중이면 바로 일시정지하고, 받는 중이면 수신 프로세스를 멈추고 부분 파일을 남긴다."""
        self._available()
        job = self._get('job', owner, ident)
        status = job['status']
        if status == 'queued':
            job.update(status='paused', stage='paused', pause_reason='user', paused_at=now(), updated_at=now(),
                       speed_bps=0, eta_seconds=None, resume_wait=None, run_while_paused=False)
            self._save('job', owner, job)
            self._log(ident, '일시정지했습니다.')
        elif status == 'paused':
            if job.get('pause_reason') != 'user' or job.get('run_while_paused'):
                job.update(pause_reason='user', updated_at=now(), resume_wait=None, run_while_paused=False)
                self._save('job', owner, job)
                self._log(ident, '일시정지했습니다. 재개할 때까지 다시 시작하지 않습니다.')
        elif status == 'running' and ident in self.done:
            finished = self.done[ident]
            self.suspend_requests[ident] = 'user'
            self._log(ident, '일시정지를 요청했습니다.')
            await self._terminate(self.processes.get(ident))
            try:
                await asyncio.wait_for(finished.wait(), 8)
            except asyncio.TimeoutError:
                pass
        else:
            raise ReplayError(409, '검증·취소 중이거나 끝난 작업은 일시정지할 수 없습니다.')
        return self.get_job(owner, ident)

    async def resume(self, owner, ident):
        """일시정지한 작업을 대기열 순서대로 다시 받는다. 부분 파일이 있으면 이어받는다.
        전체 일시정지 중에는 대기(queued) 작업도 허용하고, 이 작업만 전체 일시정지를 무시한다."""
        self._available()
        job = self._get('job', owner, ident)
        state = self.gate(self.space_need(job, prealloc=self.preallocate()), job.get('policy_target'))
        global_paused = 'global' in (state.get('reasons') or ())
        if job['status'] not in ('paused', 'queued') or (job['status'] == 'queued' and not global_paused):
            raise ReplayError(409, '일시정지한 작업만 재개할 수 있습니다.')
        self._net_wake(ident)  # 사용자가 재개하면 회선 대기 시각을 기다리지 않고 바로 시도한다
        if api.find_kind(job.get('kind') or 'video') is None:
            job.update(pause_reason=EXTENSION_OFF, updated_at=now())  # 확장을 다시 켜면 차례대로 이어 받는다
        elif job['status'] == 'queued':
            job['updated_at'] = now()
        elif has_prior(self.work_root / ident):
            job.update(pause_reason='queue', updated_at=now())  # 부분 파일을 지키려고 일시정지 상태로 차례를 기다린다
        else:
            job.update(status='queued', stage='queued', pause_reason=None, paused_at=None, updated_at=now())
            self.held.discard(ident)
        # 입장이 닫혀 있으면(녹화 중 등) 바로 받지 않는다. 그 이유를 작업 로그와 응답에 남겨 왜 기다리는지 알린다
        wait = None
        notice = None
        if job.get('pause_reason') != EXTENSION_OFF:
            effective = adm.without_global(state) if global_paused else state
            if global_paused:
                job['run_while_paused'] = True
            if not effective['open'] and not effective.get('error') and effective.get('reason') in RESUME_WAIT:
                wait = effective['reason']
                notice = RESUME_WAIT_OTHERS if wait == 'recording' and effective.get('others_recording') else RESUME_WAIT[wait]
            elif global_paused:
                notice = RESUME_SOLO
        job['resume_wait'] = wait
        self._save('job', owner, job)
        self._log(ident, '재개를 요청했습니다.' + (' ' + notice if notice else ''))
        self.wake['job'].set()
        result = self.get_job(owner, ident)
        result['notice'] = notice
        return result

    def _available(self):
        if self.stopping or self.closed:
            raise ReplayError(503, '작업 관리자가 종료 중입니다.')

    async def start(self):
        self._available()
        if not self.tasks:
            self.tasks = [asyncio.create_task(self._loop(kind)) for kind in ('analysis', 'job')]
            self.tasks.append(asyncio.create_task(self._retention_loop()))
            for event in self.wake.values():
                event.set()

    def prune_completed(self, current_time=None):
        """완료된 작업의 내역은 1시간 뒤 정리한다. 영상 파일은 남긴다.
        실패·취소·중단한 작업의 내역은 7일 뒤 정리한다(그 전에는 재시도하거나 직접 지울 수 있다)."""
        current = current_time or datetime.now(timezone.utc)
        expired = set()
        rows = self.db.execute("SELECT id,status,payload FROM records WHERE kind='job' AND status IN ('completed','failed','cancelled','interrupted')").fetchall()
        for row in rows:
            job = json.loads(row['payload'])
            done = row['status'] == 'completed'
            try:
                ended = datetime.fromisoformat((job.get('completed_at') if done else None) or job['updated_at'])
                if ended.tzinfo is None:
                    continue
            except (KeyError, TypeError, ValueError):
                continue
            if ended <= current - (timedelta(hours=1) if done else UNFINISHED_KEEP) and row['id'] not in self.done:
                expired.add(row['id'])
        self._forget(expired)

    def _forget(self, expired):
        """작업 내역(기록·로그·요청 열쇠)을 지운다. 받은 영상 파일과 받은 영상 기억은 건드리지 않는다."""
        if not expired:
            return
        for ident in self.held.intersection(expired):
            self._cleanup(self.work_root / ident)
            self.held.discard(ident)
        with self.db:
            for row in self.db.execute('SELECT owner,key,ids FROM requests').fetchall():
                ids = json.loads(row['ids'])
                retained = [ident for ident in ids if ident not in expired]
                if retained == ids:
                    continue
                if retained:
                    self.db.execute('UPDATE requests SET ids=? WHERE owner=? AND key=?', (canonical(retained), row['owner'], row['key']))
                else:
                    self.db.execute('DELETE FROM requests WHERE owner=? AND key=?', (row['owner'], row['key']))
            for ident in expired:
                self.db.execute('DELETE FROM logs WHERE job=?', (ident,))
                self.db.execute('DELETE FROM records WHERE id=?', (ident,))

    async def _retention_loop(self):
        while not self.stopping:
            self.prune_completed()
            try:
                await asyncio.wait_for(self.wake['retention'].wait(), timeout=60)
            except asyncio.TimeoutError:
                pass
            self.wake['retention'].clear()

    async def analyze(self, owner, urls):
        """한 요청에 URL 10개까지."""
        self._available()
        if not isinstance(urls, list) or not 1 <= len(urls) <= 10:
            raise ReplayError(400, 'URL은 한 번에 1~10개 입력해 주세요.')
        normalized = []
        for url in urls:
            try:
                normalized.append(parse_url(url)[0]['url'])
            except (TypeError, ValueError):
                raise ReplayError(400, api.unknown_url_message()) from None  # 켜진 종류에 맞춘 안내
        if self.db.execute("SELECT count(*) FROM records WHERE kind='analysis' AND status IN ('queued','running')").fetchone()[0] >= 20:
            raise ReplayError(429, '분석 대기열이 가득 찼습니다.')
        if self.db.execute("SELECT count(*) FROM records WHERE kind='analysis' AND owner=?", (owner,)).fetchone()[0] >= 200:
            self._prune_analyses(owner)
        data = {'id': uuid.uuid4().hex, 'status': 'queued', 'items': [], '_urls': list(dict.fromkeys(normalized)),
                'created_at': now(), 'updated_at': now(), 'error': None, 'warnings': []}
        self._save('analysis', owner, data)
        self.wake['analysis'].set()
        return self.public(data)

    def _prune_analyses(self, owner):
        """분석 이력은 최근 100개만 남긴다(관리자가 하나라 오래된 것부터 지운다)."""
        with self.db:
            self.db.execute("DELETE FROM records WHERE kind='analysis' AND owner=? AND status IN ('completed','failed','interrupted') "
                            "AND id NOT IN (SELECT id FROM records WHERE kind='analysis' AND owner=? ORDER BY rowid DESC LIMIT 100)",
                            (owner, owner))

    def get_analysis(self, owner, ident):
        return self.public(self._get('analysis', owner, ident))

    def _new_job(self, spec):
        return dict(spec, id=uuid.uuid4().hex, created_at=now(), attempt=1, **self._queued_fields())

    def _queued_fields(self):
        return dict(status='queued', stage='queued', progress=None, speed_bps=0, eta_seconds=None, downloaded_bytes=0,
                    total_bytes=None, updated_at=now(), queued_at=now(), error=None, error_code=None, filename=None,
                    can_download=False, pause_reason=None, paused_at=None, partial_bytes=None, resume_note=None, resume_wait=None,
                    run_while_paused=False, allocated_bytes=None, prealloc_need=None, _download_root=str(self.root))

    def _capacity(self, owner, amount, *, new_records=True):
        if self.db.execute("SELECT count(*) FROM records WHERE kind='job' AND status NOT IN ('completed','failed','cancelled','interrupted')").fetchone()[0] + amount > 100:
            raise ReplayError(429, '대기·진행 작업은 최대 100개입니다.')
        if new_records and self.db.execute("SELECT count(*) FROM records WHERE kind='job' AND owner=?", (owner,)).fetchone()[0] + amount > 1000:
            raise ReplayError(429, '작업 이력 한도에 도달했습니다.')

    @staticmethod
    def validate_options(item, metadata):
        """분석 결과에 있는 화질과, 지원하는 영상의 구간만 받는다."""
        if not isinstance(item, dict) or item.get('quality') not in {q['id'] for q in metadata['qualities']}:
            raise ValueError('quality')
        section = item.get('section') or None
        if section is not None:
            if not isinstance(section, str) or not metadata['supports']['section']:
                raise ValueError('section')
            start, end = parse_section(section)
            duration = metadata.get('duration_seconds')
            if duration is not None and end > duration + 1:
                raise ValueError('section')
        kind = api.find_kind(metadata.get('kind'))
        if kind is None:
            raise ValueError('kind')
        hint = kind.module().filename(metadata)
        return {'url': metadata['url'], 'platform': metadata.get('platform', ''), 'kind': metadata.get('kind'),
                'title': metadata['title'], 'quality': item['quality'],
                'quality_label': next((q['label'] for q in metadata['qualities'] if q['id'] == item['quality']), ''),
                'section': section, 'duration_seconds': metadata.get('duration_seconds'), 'filename_hint': hint}

    async def create_jobs(self, owner, analysis_id, items, idempotency_key, confirm=False):
        self._available()
        if not isinstance(idempotency_key, str) or not re.fullmatch('[A-Za-z0-9_-]{8,100}', idempotency_key):
            raise ReplayError(400, '올바른 요청 키가 필요합니다.')
        if not isinstance(items, list) or not 1 <= len(items) <= MAX_ITEMS:
            raise ReplayError(400, '작업은 한 번에 1~50개 등록해 주세요.')
        normalized = []
        for item in items:
            if not isinstance(item, dict) or set(item) - {'url', 'quality', 'section'}:
                raise ReplayError(400, '작업 옵션이 올바르지 않습니다.')
            try:
                url = parse_url(item.get('url'))[0]['url']
                normalized.append({'url': url, 'quality': item.get('quality'), 'section': item.get('section') or None})
            except (ValueError, TypeError):
                raise ReplayError(400, '분석한 영상만 등록할 수 있습니다.') from None
        try:
            body = canonical({'analysis_id': analysis_id, 'items': normalized})
        except (ValueError, TypeError):
            raise ReplayError(400, '작업 옵션이 올바르지 않습니다.') from None
        with self.db:
            previous = self.db.execute('SELECT body,ids FROM requests WHERE owner=? AND key=?', (owner, idempotency_key)).fetchone()
            if previous:
                if previous['body'] != body:
                    raise ReplayError(409, '동일한 요청 키의 내용이 변경되었습니다.')
                return {'jobs': [self.get_job(owner, ident) for ident in json.loads(previous['ids'])]}
            analysis = self._get('analysis', owner, analysis_id)
            if analysis['status'] != 'completed':
                raise ReplayError(409, '분석이 완료된 뒤 등록해 주세요.')
            known = {item['url']: item for item in analysis['items'] if not item.get('error')}
            specs = []
            for item in normalized:
                if item['url'] not in known:
                    raise ReplayError(400, '분석한 영상만 등록할 수 있습니다.')
                try:
                    specs.append(self.validate_options(item, known[item['url']]))
                except (ValueError, TypeError):
                    raise ReplayError(400, '화질과 구간 옵션을 확인해 주세요. 구간은 HH:MM:SS~HH:MM:SS이고 영상 길이 안이어야 합니다.') from None
            self._check_duplicates([(video_key(spec['url']), spec['title']) for spec in specs], confirm)
            self._capacity(owner, len(specs))
            jobs = [self._new_job(spec) for spec in specs]
            for job in jobs:
                self.store.save('job', owner, job)
            self.db.execute('INSERT INTO requests VALUES(?,?,?,?)', (owner, idempotency_key, body, canonical([job['id'] for job in jobs])))
        for job in jobs:
            self._log(job['id'], '작업을 대기열에 등록했습니다.')
        self.wake['job'].set()
        return {'jobs': [self.public(job) for job in jobs]}

    def list_jobs(self, owner, status_filter=None):
        """필터를 주면 그 상태만 보이고, 필터마다 건수를 함께 준다."""
        counts = {name: 0 for name in JOB_FILTERS}
        for row in self.db.execute("SELECT status,count(*) FROM records WHERE kind='job' AND owner=? GROUP BY status", (owner,)):
            for name, statuses in JOB_FILTERS.items():
                if row[0] in statuses:
                    counts[name] += row[1]
        if status_filter is None:
            rows = self.db.execute("SELECT payload FROM records WHERE kind='job' AND owner=? ORDER BY rowid DESC LIMIT 200", (owner,))
        elif status_filter in JOB_FILTERS:
            statuses = JOB_FILTERS[status_filter]
            rows = self.db.execute(f"SELECT payload FROM records WHERE kind='job' AND owner=? AND status IN ({','.join('?' * len(statuses))}) "
                                   "ORDER BY rowid DESC LIMIT 200", (owner, *statuses))
        else:
            raise ReplayError(400, '상태 필터가 올바르지 않습니다.')
        return {'jobs': [self._with_block(self.public(json.loads(row[0]))) for row in rows], 'counts': counts}

    def _active_kind_of(self, url):
        try:
            return parse_url(url)[1]
        except (ReplayError, ReplayFailure, TypeError, ValueError):
            return None

    @staticmethod
    def _with_block(job):
        """꺼진 확장의 작업: 목록에 두되 진행하지 않는다는 표시를 붙인다(취소·삭제는 된다)."""
        job['run_while_paused'] = bool(job.get('run_while_paused'))
        if job.get('status') not in TERMINAL and api.find_kind(job.get('kind') or 'video') is None:
            job['blocked'] = api.BLOCKED
        return job

    def get_job(self, owner, ident):
        job = self._get('job', owner, ident)
        if job['status'] == 'completed':
            try:
                self.resolve_file(owner, ident)
            except ReplayError:
                job['can_download'] = False
        return self._with_block(self.public(job))

    def logs(self, owner, ident, after=0):
        self._get('job', owner, ident)
        if type(after) is not int or after < 0:
            raise ReplayError(400, '로그 커서가 올바르지 않습니다.')
        entries = [dict(row) for row in self.db.execute('SELECT seq,at,level,message FROM logs WHERE job=? AND seq>? ORDER BY seq LIMIT 200', (ident, after))]
        return {'logs': entries, 'next_cursor': entries[-1]['seq'] if entries else after}

    async def cancel(self, owner, ident):
        """종료 신호 뒤 기다렸다가 강제 종료한다. 임시 파일은 지운다."""
        self._available()
        job = self._get('job', owner, ident)
        if job['status'] in TERMINAL:
            return self.get_job(owner, ident)
        self._net_fails.pop(ident, None)
        finished = self.done.get(ident)
        active = finished is not None
        if active:
            self.cancel_requested.add(ident)
        job.update(status='cancelling' if active else 'cancelled', stage='cancelling' if active else 'cancelled',
                   run_while_paused=False, updated_at=now())
        self._save('job', owner, job)
        self._log(ident, '취소를 요청했습니다.')
        if not active:
            # 일시정지하며 남긴 부분 파일을 지운다
            self.held.discard(ident)
            self._cleanup(self.work_root / ident)
        await self._terminate(self.processes.get(ident))
        if active:
            try:
                await asyncio.wait_for(finished.wait(), 8)
            except asyncio.TimeoutError:
                pass
        return self.get_job(owner, ident)

    def remove(self, owner, ident):
        """실패·취소·중단한 작업 하나의 내역을 지운다. 남은 작업 폴더가 있으면 함께 지운다."""
        self._available()
        job = self._get('job', owner, ident)
        if job['status'] not in UNFINISHED:
            raise ReplayError(409, '실패·취소·중단한 작업만 지울 수 있습니다.')
        if ident in self.done:
            raise ReplayError(409, '이전 시도를 정리하고 있습니다.')
        self._cleanup(self.work_root / ident)
        self._forget({ident})
        return {'removed': 1}

    def remove_unfinished(self, owner):
        """실패·취소·중단한 작업의 내역을 모두 지운다."""
        self._available()
        idents = {row['id'] for row in self.db.execute(
            "SELECT id FROM records WHERE kind='job' AND owner=? AND status IN ('failed','cancelled','interrupted')", (owner,))} - set(self.done)
        for ident in idents:
            self._cleanup(self.work_root / ident)
        self._forget(idents)
        return {'removed': len(idents)}

    async def retry(self, owner, ident):
        """같은 작업을 다시 시도한다. 시도 횟수가 늘어난다."""
        self._available()
        previous = self._get('job', owner, ident)
        if previous['status'] not in ('failed', 'cancelled', 'interrupted'):
            raise ReplayError(409, '실패·취소·중단한 작업만 재시도할 수 있습니다.')
        if api.find_kind(previous.get('kind') or 'video') is None:
            raise ReplayError(409, api.BLOCKED)
        if ident in self.done:
            raise ReplayError(409, '이전 시도를 정리하고 있습니다.')
        with self.db:
            self._capacity(owner, 1, new_records=False)
            job = previous
            job.update(self._queued_fields(), attempt=previous.get('attempt', 1) + 1)
            self.store.save('job', owner, job)
        self._log(ident, f"{job['attempt']}번째 시도를 대기열에 등록했습니다.")
        self.wake['job'].set()
        return {'jobs': [self.public(job)]}

    @staticmethod
    def _existing_under(base: Path | None, root: Path | None, name: str) -> Path | None:
        if base is None or root is None:
            return None
        try:
            real_base = safe_path(base)
            real_root = safe_path(root)
            if not real_root.is_relative_to(real_base):
                return None
            path = safe_path(real_root / name)
            info = path.lstat()
            if stat.S_ISREG(info.st_mode) and info.st_size > 0:
                return path
        except (OSError, ValueError):
            return None
        return None

    @staticmethod
    def _job_root(job: dict[str, Any]) -> Path | None:
        root_value = job.get('_download_root')
        if not isinstance(root_value, str):
            return None
        root = Path(root_value)
        if not root.is_absolute() or '..' in root.parts:
            return None
        return root

    def resolve_file(self, owner, ident):
        job = self._get('job', owner, ident)
        name = job.get('filename')
        if (job['status'] != 'completed' or not job.get('can_download') or not isinstance(name, str)
                or Path(name).name != name or name in ('.', '..') or not name.endswith('.mp4')):
            raise ReplayError(404, '완료 파일을 찾을 수 없습니다.')
        job_root = self._job_root(job)
        if self.legacy_root is None and scope.platform() is None:
            found = self._existing_under(self.download_base, job_root, name)
            if found is not None:
                return found
            raise ReplayError(404, '완료 파일을 찾을 수 없습니다.')
        # 새 폴더에서 먼저 찾고, 없으면 옛 작업 저장 폴더(허용 범위 안)·옛 다운로드 폴더 순으로 읽기 전용 확인
        found = self._existing_under(self.download_base, self.root, name)
        if found is not None:
            return found
        if job_root is not None:
            found = self._existing_under(self.download_base, job_root, name)
            if found is not None:
                return found
            # 새 폴더 범위 안 작업이거나 심볼릭 링크·제외 폴더 안이면 옛 폴더로 넘어가지 않는다
            if self._is_in_download_base_or_unsafe(job_root) or self._is_excluded_path(job_root):
                raise ReplayError(404, '완료 파일을 찾을 수 없습니다.')
            if self.legacy_root is not None:
                found = self._existing_legacy_under(self.legacy_root, job_root, name)
                if found is not None:
                    return found
        if self.legacy_root is not None:
            found = self._existing_legacy_under(self.legacy_base, self.legacy_root, name)
            if found is not None:
                return found
        raise ReplayError(404, '완료 파일을 찾을 수 없습니다.')

    @staticmethod
    async def _terminate(proc):
        if proc is None:
            return
        # 우리가 띄운 프로세스의 그룹에만 신호를 보낸다. 자식(ffmpeg)이 남지 않게 그룹 전체에 보낸다
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            return
        try:
            await asyncio.wait_for(proc.wait(), 1.5)
        except asyncio.TimeoutError:
            pass
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        try:
            await asyncio.wait_for(proc.wait(), 1.5)
        except asyncio.TimeoutError:
            pass

    async def _spawn(self, ident, command, **kwargs):
        launch = asyncio.create_task(asyncio.create_subprocess_exec(*command, start_new_session=True, **kwargs))
        try:
            proc = await asyncio.shield(launch)
        except asyncio.CancelledError:
            proc = await launch
            await self._terminate(proc)
            raise
        self.processes[ident] = proc
        if self.stopping or ident in self.cancel_requested:
            await self._terminate(proc)
            raise ValueError('cancelled_during_spawn')
        return proc

    def _space(self):
        if self.disk_free(safe_path(self.root)) < self.min_free_bytes:
            raise ReplayFailure('insufficient_space')

    async def _claim_space(self, ident, task):
        """미리 잡기 전에 잡으려는 양을 알리고, 답을 받은 뒤의 여유로 예산을 다시 정한다. 답이 없으면 미리 잡지 않는다."""
        if not task.get('preallocate'):
            return
        if not await self.peers.announce(ident, task['space_budget']):
            task['preallocate'] = False
            return
        budget = min(task['space_budget'], max(0, self._free_to_start() - self.min_free_bytes))
        self.peers.hold(ident, budget, tell=True)
        task.update(space_budget=budget, space_floor=self.min_free_bytes)

    @staticmethod
    def _bytes(work):
        amount = 0
        with os.scandir(work) as entries:
            for count, item in enumerate(entries):
                if count >= 200 or item.is_symlink():
                    raise ValueError('unsafe_work_contents')
                try:
                    if item.is_file(follow_symlinks=False):
                        amount += item.stat(follow_symlinks=False).st_size
                except FileNotFoundError:
                    continue  # 수신 프로세스가 임시 파일을 바꿔 넣는 사이에 사라졌다(resume.json.tmp 등)
        return amount

    async def _operation(self, kind, owner, data, work):
        ident = data['id']
        if kind == 'analysis':
            url = data['_url']
            job_kind = self._active_kind_of(url)
            if job_kind is None:
                return {'items': [{'url': url[:200], 'error_code': 'extension_disabled'}]}
            task = {'urls': [url], 'handlers': {url: job_kind.handler}}
            if job_kind.context:
                task['contexts'] = {url: job_kind.context()}
        else:
            task = {key: data.get(key) for key in ('url', 'quality', 'section', 'quality_rule')}
            job_kind = api.find_kind(data.get('kind'))
            if job_kind is None:
                raise ReplayFailure('extension_disabled')
            task['handler'] = job_kind.handler
            if job_kind.context:
                task['context'] = job_kind.context()  # 종류가 넘기는 값(예: 서버가 고른 도구 판). 표준 입력으로만
        platform = job_kind.platform
        task.update(self.task_extras(platform))  # 쿠키·API 주소·연결 수. 표준 입력으로만 넘긴다
        task['ffmpeg'] = self.ffmpeg
        if kind == 'job':
            self.receiving.add(ident)
            try:  # 미리 잡아도 되는 양: 지금 여유 공간에서 최소 여유 공간을 뺀 것
                task['space_budget'] = max(0, self._free_to_start() - self.min_free_bytes)
                if self.peers.coordinated:
                    await self._claim_space(ident, task)
            except (OSError, ValueError):
                if self.peers.coordinated:
                    task['preallocate'] = False
        command = self.command + ['--operation', 'analyze' if kind == 'analysis' else 'download', '--work-dir', str(work)]
        if kind == 'job' and self.low_priority():
            command = lowprio.wrap(command)  # 다시보기 수신도 녹화 디스크를 쓰므로 우선순위를 낮춘다(README)
        proc = await self._spawn(ident, command,
                                 stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, limit=WORKER_LINE_LIMIT,
                                 env=_child_env())
        if self.stopping or self._get(kind, owner, ident)['status'] == 'cancelling':
            await self._terminate(proc)
            raise ValueError('cancelled_before_start')
        proc.stdin.write(canonical(task).encode())
        await proc.stdin.drain()
        proc.stdin.close()
        del task
        result = None
        worker_error = None
        reported = {}  # 수신 프로세스가 알린 받은 양과 전체 크기
        settled = False  # 미리 잡기를 지났다: 시작할 때 알린 예산 대신 실제로 더 쓸 양을 알린다
        allocated = False  # 저장 공간을 잡아 두었다: 받는 동안 여유가 더 줄지 않는다
        net_baseline = int(data.get('partial_bytes') or 0) if kind == 'job' else 0

        def remaining():
            if 'estimate' in reported:  # HLS형은 영상 크기의 두 배가 든다
                return max(0, 2 * reported['estimate'] - reported.get('bytes', 0))
            return 0 if allocated else max(0, reported.get('total', 0) - reported.get('bytes', 0))

        async def reader():
            nonlocal result, worker_error, settled, allocated, net_baseline
            async for raw in proc.stdout:
                event = json.loads(raw)
                if not isinstance(event, dict):
                    raise ValueError('invalid_worker_event')
                name = event.get('event')
                if name == 'result':
                    if result is not None:
                        raise ValueError('duplicate_result')
                    result = event.get('data')
                elif name == 'error':
                    failure = ResumeVerificationFailure if kind == 'job' and event.get('keep_partial') is True else ReplayFailure
                    worker_error = failure(safe_code(event.get('code')))
                elif name == 'refresh' and kind == 'job':
                    # 주소가 만료됐거나 거부돼 다시 분석해 새 주소로 잇는다
                    self._log(ident, '영상 주소를 다시 받아 이어받습니다.', 'warning')
                elif name == 'new_host' and kind == 'job':
                    hosts = [h for h in event.get('hosts') or [] if isinstance(h, str) and re.fullmatch(r'[a-z0-9._:-]{1,253}', h)]
                    if hosts:
                        self._log(ident, '처음 보는 호스트에서 영상을 받았습니다: ' + ', '.join(hosts[:5]))
                elif name in ('stage', 'progress', 'resume', 'meta', 'space', 'prealloc') and kind == 'job':
                    job = self._get('job', owner, ident)
                    if job['status'] == 'cancelling' or self.stopping:
                        continue
                    stage = event.get('stage')
                    if name == 'stage' and stage in SAFE_STAGES:
                        if stage != job.get('stage'):
                            self._log(ident, {'analyzing': '영상 정보를 다시 받았습니다.', 'downloading': '다운로드를 시작했습니다.',
                                              'finalizing': '받은 조각을 영상 파일 하나로 담고 있습니다.'}.get(stage, '단계를 바꿨습니다.'))
                        job['stage'] = stage
                    if name == 'progress' and 'progress' in event:
                        progress = event.get('progress')
                        if progress is None or type(progress) in (int, float) and math.isfinite(progress) and 0 <= progress < 100:
                            job['progress'] = progress
                    if name == 'progress' and 'bytes' in event:
                        amount, total = event.get('bytes'), event.get('total')
                        if type(amount) is int and amount >= 0:
                            reported['bytes'] = amount
                            if amount > net_baseline:
                                net_baseline = amount
                                self._net_reset()
                        if type(total) is int and total > 0:
                            reported['total'] = total
                        settled = settled or bool(reported.get('bytes'))
                    if name == 'space' and event.get('mode') == 'hls' and type(event.get('estimate')) is int and event['estimate'] > 0:
                        reported['estimate'] = event['estimate']  # 추정한 영상 크기
                        job.update(space_mode='hls', size_estimate=event['estimate'])
                    if name == 'space' and event.get('mode') == 'file' and type(event.get('estimate')) is int and event['estimate'] > 0:
                        # 미리 잡을 여유 공간이 모자라다. 크기를 적어 두고 공간이 생기면 다시 시작한다
                        need = event.get('need') if type(event.get('need')) is int and event['need'] >= 0 else event['estimate']
                        job.update(space_mode='file', size_estimate=event['estimate'], prealloc_need=need)  # 입장은 이 양으로 다시 연다
                        self._log(ident, f"영상 크기만큼 미리 잡을 여유 공간이 모자랍니다(더 필요한 양 {_size(need)}). 공간이 생기면 다시 받습니다.", 'warning')
                    if name == 'prealloc':
                        if event.get('ok') is True and type(event.get('bytes')) is int and type(event.get('total')) is int:
                            allocated = True
                            job.update(space_mode='file', size_estimate=event['total'])
                            self._log(ident, f"저장 공간을 영상 크기만큼 미리 잡았습니다({_size(event['bytes'])}).")
                        elif event.get('ok') is False:
                            self._log(ident, {'unsupported': '이 저장소는 공간 미리 잡기를 지원하지 않아 지금처럼 받습니다.',
                                              'no_space': '저장 공간을 미리 잡지 못해(공간 부족) 지금처럼 받습니다.'}.get(
                                event.get('reason'), '저장 공간을 미리 잡지 못해 지금처럼 받습니다.'), 'warning')
                    if name in ('prealloc', 'space'):
                        settled = True
                        self.peers.hold(ident, remaining(), tell=True)
                    if name == 'resume':
                        if event.get('mode') == 'restart':
                            net_baseline = 0
                        elif event.get('mode') in ('range', 'segments') and type(event.get('bytes')) is int:
                            net_baseline = max(net_baseline, event['bytes'])
                        self._resume_event(ident, job, event)
                    if name == 'meta' and job.get('quality') is None:
                        self._meta_event(job, event)
                    job['updated_at'] = now()
                    self._save('job', owner, job)
            return await proc.wait()

        async def monitor():
            nonlocal net_baseline
            samples = deque()
            while True:
                await asyncio.sleep(self.monitor_interval)
                if kind == 'job':
                    # 사용자 일시정지, 또는 멈춰야 하는 입장 상태(전체 정지·여유 공간·녹화 중·시간대 끝)
                    reason = self.suspend_requests.get(ident)
                    if reason is None and api.find_kind(data.get('kind') or 'video') is None:
                        # 받는 중에 그 종류를 쓸 수 없게 됐다(예: 플랫폼을 껐다): 부분 파일을 남기고 멈춘다
                        reason = self.suspend_requests[ident] = EXTENSION_OFF
                    if reason is None:
                        if 'estimate' in reported:
                            self.reserve[ident] = remaining()
                        if settled:
                            self.peers.hold(ident, remaining())
                        state = self.gate(self.reserve.get(ident, 0), data.get('policy_target'), running=True)
                        if self._get('job', owner, ident).get('run_while_paused'):
                            state = adm.without_global(state)
                        if state['suspend']:
                            reason = self.suspend_requests[ident] = state['reason']
                            self.suspend_labels[ident] = state.get('reason_label')
                    if reason is not None:
                        raise JobSuspended(reason)
                    if 'bytes' in reported:
                        amount = reported['bytes']
                    elif (work / 'resume.json').exists():
                        amount = 0  # 미리 잡은 파일 크기는 받은 양이 아니다
                    else:
                        amount = self._bytes(work)
                    if amount > net_baseline:
                        net_baseline = amount
                        self._net_reset()
                    job = self._get('job', owner, ident)
                    if job['status'] != 'cancelling' and not self.stopping:
                        moment = time.monotonic()
                        if samples and amount < samples[-1][1]:
                            samples.clear()  # 폴더 크기에서 수신 프로세스가 알린 양으로 바뀌었다(미리 잡은 파일 크기는 받은 양이 아니다)
                        samples.append((moment, amount, job.get('progress')))
                        while len(samples) > 2 and moment - samples[0][0] > SPEED_WINDOW:
                            samples.popleft()
                        speed, eta = estimate(samples, reported.get('total'))
                        job.update(downloaded_bytes=amount, total_bytes=reported.get('total'), speed_bps=speed,
                                   eta_seconds=eta, updated_at=now())
                        self._save('job', owner, job)

        reading = asyncio.create_task(reader())
        monitoring = asyncio.create_task(monitor())
        try:
            finished, _ = await asyncio.wait((reading, monitoring), timeout=self.job_timeout if kind == 'job' else None, return_when=asyncio.FIRST_COMPLETED)
            if not finished:
                raise ValueError('worker_timeout')
            for finished_task in finished:
                finished_task.result()
            if worker_error is not None:
                raise worker_error
            if reading not in finished or reading.result() != 0 or not isinstance(result, dict):
                raise ReplayFailure('engine_operation_failed')
            return result
        finally:
            await self._terminate(proc)
            for pending in (reading, monitoring):
                pending.cancel()
            await asyncio.gather(reading, monitoring, return_exceptions=True)
            self.processes.pop(ident, None)

    def _resume_event(self, ident, job, event):
        """이어받았는지, 왜 처음부터 받는지 작업과 로그에 적는다."""
        mode = event.get('mode')
        amount = event.get('bytes') if type(event.get('bytes')) is int else 0
        if mode == 'range':
            note = f'받아 둔 {_size(amount)} 다음부터 이어받습니다.'
        elif mode == 'segments':
            count = event.get('count') if type(event.get('count')) is int else 0
            note = f'받아 둔 조각 {count}개({_size(amount)}) 다음부터 이어받습니다.'
        elif mode == 'restart':
            note = RESUME_MESSAGES.get(event.get('reason'), RESUME_MESSAGES['no_state'])
        else:
            return
        job['resume_note'] = note
        self._log(ident, note, 'warning' if mode == 'restart' else 'info')

    @staticmethod
    def _meta_event(job, event):
        """규칙으로 화질을 고른 작업(실패 작업을 재시도할 때): 고른 화질과 파일 이름 틀을 적는다."""
        quality = event.get('quality')
        if isinstance(quality, str) and re.fullmatch('[A-Za-z0-9_.-]{1,100}', quality):
            job['quality'] = quality
            job['quality_label'] = clean_text(event.get('quality_label'), 60)
        hint = event.get('filename_hint')
        if isinstance(hint, str) and Path(hint).name == hint and hint.endswith('.mp4') and not hint.startswith('.'):
            job['filename_hint'] = hint

    @staticmethod
    def _analysis_items(result):
        items = result.get('items')
        if not isinstance(items, list) or not 1 <= len(items) <= MAX_ITEMS:
            raise ValueError('invalid_analysis_result')
        safe = []
        for item in items:
            try:
                p, item_kind = api.parse_any(item.get('url'))
            except (ReplayFailure, TypeError, ValueError):
                p, item_kind = {'url': '', 'kind': '', 'video_id': '', 'platform': ''}, None
            code = item.get('error_code')
            error = (item_kind.message(safe_code(code), ERROR_MESSAGES[safe_code(code)]) if item_kind
                     else ERROR_MESSAGES[safe_code(code)]) if code else None
            qs = item.get('qualities') or []
            qualities = []
            bad_quality = not isinstance(qs, list) or len(qs) > 200
            if not bad_quality:
                for q in qs:
                    if not isinstance(q, dict):
                        bad_quality = True
                        break
                    ident = q.get('id')
                    if not isinstance(ident, str) or not re.fullmatch('[A-Za-z0-9_.-]{1,100}', ident):
                        bad_quality = True
                        break
                    height = q.get('height') if type(q.get('height')) is int else None
                    qualities.append({'id': ident, 'label': clean_text(q.get('label'), 60), 'height': height})
            if bad_quality:
                qualities = []
                if not code:
                    code = 'engine_operation_failed'
                    error = (item_kind.message(code, ERROR_MESSAGES[code]) if item_kind
                             else ERROR_MESSAGES[code])
            if not error and not qualities:
                error = ERROR_MESSAGES['not_ready']
            duration = item.get('duration_seconds')
            if duration is not None and (type(duration) not in (int, float) or not math.isfinite(duration) or duration <= 0):
                duration = None
            thumb = item.get('thumbnail')
            if not (isinstance(thumb, str) and item_kind is not None and item_kind.module().thumbnail_ok(thumb)):
                thumb = None
            safe.append({'url': p['url'], 'platform': p.get('platform', ''), 'kind': p.get('kind', ''), 'video_id': p.get('video_id', ''),
                         'title': clean_text(item.get('title'), 300), 'channel': clean_text(item.get('channel'), 100),
                         'open_date': clean_text(item.get('open_date'), 19) if item.get('open_date') else None,
                         'duration_seconds': duration, 'adult': item.get('adult') is True, 'thumbnail': thumb,
                         'mode': item.get('mode') if item.get('mode') in ('dash', 'hls', 'clip', 'split') else None,
                         'qualities': qualities,
                         'supports': {'section': bool((item.get('supports') or {}).get('section'))},
                         'error': error, 'error_code': safe_code(code) if code else None})
        return safe

    async def _validate_output(self, ident, result, work):
        """ffprobe로 영상 스트림과 길이를 확인한다."""
        name = result.get('name')
        if not isinstance(name, str) or Path(name).name != name or name in ('.', '..'):
            raise ValueError('unsafe_result_name')
        source = safe_path(work / name)
        info = source.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size <= 0 or info.st_nlink != 1:
            raise ValueError('invalid_media_file')
        if not shutil.which(self.ffprobe):
            raise ReplayFailure('tool_missing')
        proc = await self._spawn(ident, [self.ffprobe, '-v', 'error', '-show_entries', 'format=duration,format_name:stream=codec_type', '-of', 'json', str(source)],
                                 stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, limit=65536)
        try:
            output, _ = await asyncio.wait_for(proc.communicate(), 120)
            if proc.returncode != 0 or len(output) > 65536:
                raise ValueError('invalid_media')
            media = json.loads(output)
            duration = float(media.get('format', {}).get('duration', 0))
            if not math.isfinite(duration) or duration <= 0 or not any(s.get('codec_type') == 'video' for s in media.get('streams', [])):
                raise ValueError('invalid_media')
            containers = media.get('format', {}).get('format_name', '').split(',')
            if not any(x in containers for x in ('mov', 'mp4')):
                raise ValueError('unsupported_media_container')
            return source, duration
        finally:
            await self._terminate(proc)

    def _publish(self, ident, source, hint):
        """다시보기 폴더에 정한 이름으로 둔다. 같은 이름이 있으면 번호를 붙인다. 덮어쓰지 않는다."""
        if not isinstance(hint, str) or Path(hint).name != hint or not hint.endswith('.mp4'):
            hint = f'{ident}.mp4'
        extra_dirs = self._legacy_dirs()
        with guard.reserve() as reservation:
            for _ in range(1000):
                target = safe_path(naming.unique_path(self.root, hint, extra_dirs=extra_dirs, reservation=reservation))
                self.publishing[ident] = target
                try:
                    os.link(source, target, follow_symlinks=False)  # 같은 파일 시스템의 하드 링크: 원자적이고 덮어쓰지 않는다
                except FileExistsError:
                    continue
                source.unlink()
                return target
        raise ValueError('output_conflict')

    def _cleanup(self, work):
        try:
            if work.parent == self.work_root and re.fullmatch('[0-9a-f]{32}', work.name):
                if work.is_symlink():
                    work.unlink()
                elif work.exists():
                    shutil.rmtree(safe_path(work))
        except OSError:
            pass

    def _analysis_gate(self, platform):
        return self.request_gate(platform) if self.request_gate is not None and platform else None

    async def _analyze_batch(self, owner, data, work):
        items, limited = [], set()
        deadline = asyncio.get_running_loop().time
        try:
            # 첫 창구를 기다린 뒤부터 배치가 끝날 때까지 한 번만 제한 시간을 잰다.
            async with asyncio.timeout(None) as budget:
                for url in data.get('_urls', []):
                    if self.stopping or self._get('analysis', owner, data['id'])['status'] == 'cancelling':
                        raise ValueError('cancelled')
                    kind = self._active_kind_of(url)
                    platform = kind.platform if kind else None
                    if platform in limited:
                        items.append({'url': url, 'error_code': 'rate_limited'})
                        continue
                    gate = self._analysis_gate(platform)
                    slot = gate.slot(EXTRA, min_gap=kind.analysis_gap) if gate is not None else nullcontext()
                    async with slot as ticket:
                        if budget.when() is None:
                            budget.reschedule(deadline() + self.analysis_timeout)
                        result = await self._operation('analysis', owner, dict(data, _url=url), work)
                        found = result.get('items')
                        if not isinstance(found, list) or len(found) != 1 or not isinstance(found[0], dict):
                            raise ValueError('invalid_analysis_result')
                        item = found[0]
                        if item.get('error_code') == 'rate_limited' and platform is not None:
                            limited.add(platform)
                            if ticket is not None:
                                ticket.blocked()
                        items.append(item)
        except TimeoutError:
            raise ValueError('worker_timeout') from None
        return {'items': items}

    def _next(self, kind):
        if kind == 'analysis':
            return self.db.execute("SELECT owner,payload FROM records WHERE kind='analysis' AND status='queued' ORDER BY json_extract(payload,'$.updated_at'), rowid LIMIT 1").fetchone()
        # 입장이 닫혀 있으면 새 작업을 시작하지 않는다. 열리면 대기열 순서대로(넣은 시각) 시작한다.
        # 사용자가 아닌 이유로 일시정지한 작업과 재개한 작업(queue)도 같은 순서로 다시 시작한다
        # 꺼진 확장의 작업은 대기열에 남기고 시작하지 않는다(다시 켜면 이어서 진행한다)
        active = [k.kind for k in api.kinds()]
        if not active:
            return None
        rows = self.db.execute(
            "SELECT owner,payload FROM records WHERE kind='job' AND (status='queued' OR (status='paused' AND "
            "COALESCE(json_extract(payload,'$.pause_reason'),'') != 'user')) "
            f"AND COALESCE(json_extract(payload,'$.kind'),'video') IN ({','.join('?' * len(active))}) "
            "ORDER BY COALESCE(json_extract(payload,'$.queued_at'), json_extract(payload,'$.updated_at')), rowid LIMIT 200",
            active).fetchall()
        rows = self._order_jobs(rows)
        # 대기열 순서대로 본다. 시간대는 작업의 채널마다 다를 수 있어(채널에 자기 규칙이 있으면 그것을 따른다)
        # 시간대 밖인 작업은 건너뛰고 다음 작업을 본다. 다른 이유(전체 정지·여유 공간·녹화 중)로 닫혀 있으면 아무것도 시작하지 않는다
        for row in rows:
            job = json.loads(row['payload'])
            # 크기를 아는 HLS형(이어받을 작업)은 앞으로 쓸 공간까지 있어야 시작한다. 모르면 0이다
            self.claim_need = self.space_need(job, prealloc=self.preallocate())
            state = self.gate(self.claim_need, job.get('policy_target'))
            solo = bool(job.get('run_while_paused'))
            if solo:
                state = adm.without_global(state)
            if state['open']:
                self.claim_need = 0
                return row
            if state.get('reason') != 'window' and not (not solo and state.get('reason') == 'global'):
                return None  # 기다리는 몫(claim_need)은 남겨 둔다: 상태 조회가 여유 공간 부족을 같은 값으로 보인다
        self.claim_need = 0
        return None

    async def _loop(self, kind):
        while not self.stopping:
            self.wake[kind].clear()
            row = self._next(kind)
            if row is None:
                if kind == 'job':
                    try:  # 입장 상태(시간대·녹화)는 시간에 따라 바뀌므로 깨우지 않아도 다시 본다
                        await asyncio.wait_for(self.wake[kind].wait(), self.poll)
                    except asyncio.TimeoutError:
                        pass
                else:
                    await self.wake[kind].wait()
                continue
            owner, data = row['owner'], json.loads(row['payload'])
            ident = data['id']
            done = self.done[ident] = asyncio.Event()
            work = self.work_root / ident
            keep = False
            cancelled_during_publish = False
            reservation = guard.reserve()
            try:
                # 프로세스가 등록되기 전과 종료 뒤 정리까지 작업 폴더를 보호한다.
                await asyncio.to_thread(reservation.hold, work)
                # 검증이나 합치기에 실패해 남긴 파일도 다음 시도에서 이어 쓴다
                resuming = kind == 'job' and (data['status'] == 'paused' or data.get('kept_parts')) and has_prior(work)
                if not resuming:
                    # 지난 시도가 남긴 부분 파일을 쓰지 않는다
                    self._cleanup(work)
                    safe_path(work).mkdir(mode=0o700)
                self.held.discard(ident)
                data.update(status='running', updated_at=now())
                if kind == 'job':
                    data['kept_parts'] = None
                    data.pop('_resume_unverified', None)
                    wait = data.get('resume_wait')
                    data.update(stage='analyzing', pause_reason=None, paused_at=None, resume_note=None, resume_wait=None, speed_bps=0, eta_seconds=None,
                                prealloc_need=None)
                    if wait in RESUME_START:  # 재개 뒤 입장을 기다리던 작업이 열려서 시작한다
                        self._log(ident, RESUME_START[wait])
                    self._log(ident, '이어받기를 준비합니다. 전용 작업 프로세스를 시작했습니다.' if resuming else '전용 작업 프로세스를 시작했습니다.')
                self._save(kind, owner, data)
                if kind == 'analysis':
                    result = await self._analyze_batch(owner, data, work)
                else:
                    result = await self._operation(kind, owner, data, work)
                self.suspend_requests.pop(ident, None)  # 끝난 뒤에 온 일시정지 요청은 버린다
                data = self._get(kind, owner, ident)
                if self.stopping or data['status'] == 'cancelling':
                    raise ValueError('cancelled')
                if kind == 'analysis':
                    data.update(status='completed', items=self._analysis_items(result))
                    if data.get('_auto'):
                        data['updated_at'] = now()
                        self._save(kind, owner, data)
                        self._auto_jobs(owner, data)
                        data['_auto'] = None
                else:
                    data.update(status='finalizing', stage='validating', updated_at=now())
                    self._save(kind, owner, data)
                    self._log(ident, '받은 파일을 검증하고 있습니다.')
                    source, duration = await self._validate_output(ident, result, work)
                    data = self._get(kind, owner, ident)
                    if self.stopping or data['status'] == 'cancelling':
                        raise ValueError('cancelled')
                    self._space()
                    publish = asyncio.create_task(asyncio.to_thread(self._publish, ident, source, data.get('filename_hint')))
                    # 내놓기는 되돌릴 수 없다. 종료 요청이 겹쳐도 스레드의 실제 결과를 기록한다.
                    while not publish.done():
                        try:
                            await asyncio.shield(publish)
                        except asyncio.CancelledError:
                            cancelled_during_publish = True
                    target = publish.result()
                    data.update(status='completed', stage='completed', completed_at=now(), filename=target.name, can_download=True,
                                progress=100, downloaded_bytes=target.stat().st_size, speed_bps=0, eta_seconds=None,
                                partial_bytes=None, media_seconds=round(duration, 3), run_while_paused=False)
                    with self.db:
                        self._remember(data)
                    self._log(ident, '검증을 마친 영상 파일을 저장했습니다.')
                    self._net_reset()
                data['updated_at'] = now()
                self._save(kind, owner, data)
                if cancelled_during_publish:
                    return
            except (Exception, asyncio.CancelledError) as failure:
                await self._terminate(self.processes.get(ident))
                data = self._get(kind, owner, ident)
                reason = self.suspend_requests.pop(ident, None) if kind == 'job' else None
                label = self.suspend_labels.pop(ident, None)
                if reason is None and isinstance(failure, JobSuspended):
                    reason = failure.reason
                if reason is None and kind == 'job' and isinstance(failure, ReplayFailure):
                    if failure.code == 'space_wait':
                        reason = 'space'  # 미리 잡을 공간이 모자라다: 실패가 아니라 기다린다
                        self._net_reset()
                    elif failure.code in NETWORK_CODES:
                        reason = 'network'  # 수신 프로세스가 알린 회선 오류: 부분 파일을 남기고 기다린다
                if reason is not None and data['status'] == 'running':
                    # 일시정지: 부분 파일을 남기고 이유를 적는다. 취소가 함께 왔으면 취소가 이긴다
                    keep = True
                    partial = await asyncio.to_thread(self._partial_size, work)
                    allocated = await asyncio.to_thread(self._partial_size, work, True)
                    data.update(status='paused', stage='paused', pause_reason=reason, paused_at=now(), updated_at=now(),
                                speed_bps=0, eta_seconds=None, partial_bytes=partial, allocated_bytes=allocated,
                                error=None, error_code=None)
                    if reason in ('user', 'global'):
                        data['run_while_paused'] = False
                    self.held.add(ident)
                    self._save(kind, owner, data)
                    kept = f"받은 부분({_size(partial)})을 남겼습니다." if partial else "아직 받은 부분이 없습니다."  # 공간 부족 대기는 받기 전에 멈춘다
                    self._log(ident, f"일시정지했습니다({label or adm.REASON_LABELS.get(reason, reason)}). {kept}")
                    if reason == 'network':
                        self._net_failed(ident)
                else:
                    status = 'interrupted' if self.stopping else 'cancelled' if data['status'] == 'cancelling' else 'failed'
                    if kind == 'job' and status == 'failed':
                        self._net_reset()
                    code = safe_code(classify_exception(failure))
                    owner_kind = api.registered_kind(data.get('kind')) if kind == 'job' else None
                    message = ('서버 종료로 작업이 중단되었습니다.' if status == 'interrupted' else
                               owner_kind.message(code, ERROR_MESSAGES[code]) if owner_kind else ERROR_MESSAGES[code])
                    if kind == 'job' and status == 'failed' and (
                            code == 'merge_failed' or isinstance(failure, ResumeVerificationFailure)):
                        keep = True
                        data['kept_parts'] = True
                        if isinstance(failure, ResumeVerificationFailure):
                            data['_resume_unverified'] = True
                            self.held.add(ident)
                    data.update(status=status, updated_at=now(), error=None if status == 'cancelled' else message,
                                error_code=code if status == 'failed' else None)
                    if kind == 'job':
                        data.update(stage=status, speed_bps=0, eta_seconds=None, can_download=False, run_while_paused=False)
                        self._log(ident, {'interrupted': '서버 종료로 작업이 중단되었습니다.', 'cancelled': '작업을 취소했습니다.'}.get(status, message), 'info' if status == 'cancelled' else 'error')
                    if kind == 'analysis' and data.get('_auto') and status in ('failed', 'interrupted'):
                        with self.db:  # 고른 영상이 조용히 빠지지 않게 한다
                            self._auto_fail(owner, data, status, code if status == 'failed' else None, message)
                    self._save(kind, owner, data)
            finally:
                self.processes.pop(ident, None)
                self.reserve.pop(ident, None)
                self.suspend_labels.pop(ident, None)
                self.receiving.discard(ident)
                self.peers.drop(ident)
                if not keep:
                    self._cleanup(work)
                self.publishing.pop(ident, None)
                done.set()
                self.done.pop(ident, None)
                self.cancel_requested.discard(ident)
                await asyncio.shield(asyncio.to_thread(reservation.release))
            if kind == 'analysis':
                # 종류가 정한 분석 간격(예: 유튜브는 앞 분석이 끝나고 5초 뒤)
                gap = max([0.0] + [k.analysis_gap for k in (self._active_kind_of(u) for u in data.get('_urls') or []) if k])
                if gap > 0 and not self.stopping:
                    await asyncio.sleep(gap)

    async def close(self):
        if self.close_task is None:
            self.stopping = True
            self.close_task = asyncio.create_task(self._close())
        await asyncio.shield(self.close_task)

    async def _close(self):
        if self.closed:
            return
        self.stopping = True
        for event in self.wake.values():
            event.set()
        await asyncio.gather(*(self._terminate(proc) for proc in list(self.processes.values())), return_exceptions=True)
        if self.tasks:
            try:
                await asyncio.wait_for(asyncio.gather(*self.tasks), 10)
            except asyncio.TimeoutError:
                for task in self.tasks:
                    task.cancel()
                await asyncio.gather(*self.tasks, return_exceptions=True)
        with self.db:
            for row in self.db.execute("SELECT kind,owner,payload FROM records WHERE status NOT IN ('completed','failed','cancelled','interrupted','paused')").fetchall():
                data = json.loads(row['payload'])
                data.update(status='interrupted', updated_at=now(), error='서버 종료로 작업이 중단되었습니다.')
                if row['kind'] == 'job':
                    data.update(stage='interrupted', speed_bps=0, eta_seconds=None, can_download=False, run_while_paused=False)
                self.store.save(row['kind'], row['owner'], data)
                if row['kind'] == 'analysis' and data.get('_auto'):
                    self._auto_fail(row['owner'], data, 'interrupted', None, '서버 종료로 작업이 중단되었습니다.')
        self.store.close()
        self.closed = True


def _size(n):
    """로그 문장용 크기 표시."""
    n = float(n or 0)
    for unit in ('B', 'KiB', 'MiB', 'GiB'):
        if n < 1024 or unit == 'GiB':
            return f'{n:.0f} {unit}' if unit == 'B' else f'{n:.1f} {unit}'
        n /= 1024


def _child_env():
    from ..core import childenv

    return childenv.child_env(str(Path(__file__).resolve().parents[2]))  # 필요한 변수만 넘긴다
