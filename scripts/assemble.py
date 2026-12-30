"""이미지에 넣을 플랫폼을 고른다. Dockerfile이 부른다(표준 라이브러리만 쓴다).

    assemble.py list <PLATFORMS 값> <적을 파일>    값을 검사하고 설치 목록(JSON)을 적는다
    assemble.py prune <앱 폴더> <설치 목록>        고르지 않은 플랫폼의 소스를 지우고 설치 목록을 앱에 넣는다
"""

import json
from pathlib import Path
import shutil
import sys

# 플랫폼마다 소스 폴더. 치지직만 쓰는 두 작업기의 규약 모듈은 치지직과 함께 넣고 뺀다
SOURCES = {
    "chzzk": ("live_recorder/platforms/chzzk", "chat_worker", "ssalmuk_worker"),
    "youtube": ("live_recorder/platforms/youtube",),
    "cime": ("live_recorder/platforms/cime",),
}


def parse(text: str) -> list[str]:
    """쉼표로 이은 이름. 아주 비우면 허브만이다. 순서와 되풀이는 상관없다."""
    names = [name.strip() for name in text.split(",")] if text.strip() else []
    if "" in names:
        raise SystemExit(f"거부: PLATFORMS에 빈 항목이 있습니다: '{text}'")
    for name in names:
        if name not in SOURCES:
            raise SystemExit(f"거부: 알 수 없는 플랫폼입니다: '{name}' (쓸 수 있는 값: {', '.join(SOURCES)})")
    return [name for name in SOURCES if name in names]


def prune(app: Path, listed: Path) -> None:
    chosen = json.loads(listed.read_text(encoding="utf-8"))["platforms"]
    for name, folders in SOURCES.items():
        if name not in chosen:
            for folder in folders:
                shutil.rmtree(app / folder)
    shutil.copyfile(listed, app / "live_recorder" / "assembly.json")


if __name__ == "__main__":
    command, first, second = sys.argv[1:]
    if command == "list":
        Path(second).write_text(json.dumps({"platforms": parse(first)}) + "\n", encoding="utf-8")
    elif command == "prune":
        prune(Path(first), Path(second))
    else:
        raise SystemExit(f"모르는 명령입니다: {command}")
