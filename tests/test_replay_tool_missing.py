"""작업 폴더의 파일이 사라진 것을 '실행 도구 없음'으로 알리지 않는다."""
import asyncio
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from live_recorder.ext.downloads import manager as manager_mod
from live_recorder.ext.downloads.errors import classify_exception
from live_recorder.ext.downloads.manager import ReplayManager


def caught(fn):
    try:
        fn()
    except Exception as exc:  # noqa: BLE001
        return exc
    raise AssertionError('예외가 나지 않았다')


class ClassifyTests(unittest.TestCase):
    def test_missing_executable_is_tool_missing(self):
        exc = caught(lambda: subprocess.run(['lr-no-such-tool-vod54', '-version'], capture_output=True))
        self.assertIsInstance(exc, FileNotFoundError)
        self.assertEqual(classify_exception(exc), 'tool_missing')

    def test_missing_absolute_executable_is_tool_missing(self):
        with tempfile.TemporaryDirectory() as d:
            exc = caught(lambda: subprocess.Popen([os.path.join(d, 'ffmpeg')]))
        self.assertEqual(classify_exception(exc), 'tool_missing')

    def test_asyncio_missing_executable_is_tool_missing(self):
        async def spawn():
            await asyncio.create_subprocess_exec('lr-no-such-tool-vod54')
        exc = caught(lambda: asyncio.run(spawn()))
        self.assertEqual(classify_exception(exc), 'tool_missing')

    def test_vanished_file_is_not_tool_missing(self):
        with tempfile.TemporaryDirectory() as d:
            exc = caught(lambda: os.stat(os.path.join(d, 'resume.json.tmp')))
            self.assertEqual(classify_exception(exc), 'storage_unavailable')
            exc = caught(lambda: Path(d, 'gone', 'video.mp4').open('rb'))
            self.assertEqual(classify_exception(exc), 'storage_unavailable')


class Entry:
    """os.scandir 항목 흉내: 훑은 뒤 stat 전에 사라진 파일."""

    def __init__(self, name, size=None):
        self.name, self.size = name, size

    def is_symlink(self):
        return False

    def is_file(self, follow_symlinks=True):
        return True

    def stat(self, follow_symlinks=True):
        if self.size is None:
            raise FileNotFoundError(2, 'No such file or directory', self.name)
        return os.stat_result((0o100600, 0, 0, 1, 0, 0, self.size, 0, 0, 0))


class Listing(list):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class WorkBytesTests(unittest.TestCase):
    def test_vanished_entry_is_skipped(self):
        entries = Listing([Entry('video.mp4.part', 1000), Entry('resume.json.tmp'), Entry('seg-0001.ts', 24)])
        with mock.patch.object(manager_mod.os, 'scandir', return_value=entries):
            self.assertEqual(ReplayManager._bytes(Path('/work')), 1024)

    def test_real_folder(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, 'a').write_bytes(b'x' * 10)
            Path(d, 'b').write_bytes(b'y' * 5)
            self.assertEqual(ReplayManager._bytes(Path(d)), 15)


if __name__ == '__main__':
    unittest.main()
