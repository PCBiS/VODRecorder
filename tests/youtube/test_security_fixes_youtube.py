"""유튜브 보안 시험 (test_security_fixes.py에서 떼어 옮김)."""

import os


def test_ytdlp_self_check_runs_isolated():
    from pathlib import Path

    text = (Path(__file__).resolve().parents[2] / "live_recorder" / "platforms" / "youtube" / "vendor.py").read_text(encoding="utf-8")
    assert '"-s", "-P", "-m"' in text and '"YTDLP_NO_PLUGINS": "1"' in text


# ---- B8. yt-dlp 교체 안내 ----
def test_ytdlp_update_notice_says_code_runs_during_check():
    from pathlib import Path

    text = (Path(__file__).resolve().parents[2] / "live_recorder" / "platforms" / "youtube" / "vendor.py").read_text(encoding="utf-8")
    assert "받는 즉시 이 점검 과정에서 실행" in text


def test_ytdlp_module_disables_plugins_in_this_process(monkeypatch):
    import importlib

    monkeypatch.delenv("YTDLP_NO_PLUGINS", raising=False)
    from live_recorder.platforms.youtube import ytdlp

    importlib.reload(ytdlp)
    assert os.environ["YTDLP_NO_PLUGINS"] == "1"
    monkeypatch.setenv("YTDLP_NO_PLUGINS", "keep")
    importlib.reload(ytdlp)
    assert os.environ["YTDLP_NO_PLUGINS"] == "keep"
