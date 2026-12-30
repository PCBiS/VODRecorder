"""이미지의 설치 목록."""

import json

import pytest

from live_recorder.core import assembly
from live_recorder.core.config import ConfigError


def test_a_source_install_has_no_list(tmp_path):
    assert assembly.platforms(tmp_path / "assembly.json") is None


@pytest.mark.parametrize("names", [[], ["chzzk"], ["chzzk", "youtube"]])
def test_the_list_is_read_as_written(tmp_path, names):
    path = tmp_path / "assembly.json"
    path.write_text(json.dumps({"platforms": names}), encoding="utf-8")
    assert assembly.platforms(path) == tuple(names)


@pytest.mark.parametrize("text", ["", "[]", "{}", '{"platforms": "chzzk"}', '{"platforms": [""]}', '{"platforms": [1]}',
                                  '{"platforms": ["chzzk", "chzzk"]}'])
def test_a_broken_list_is_refused(tmp_path, text):
    path = tmp_path / "assembly.json"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ConfigError):
        assembly.platforms(path)
