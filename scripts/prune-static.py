"""Record a successful frontend build and retire unused hashed artifacts."""

import json
import re
import time
from pathlib import Path

HASHED_NAME = re.compile(r"\.[0-9a-f]{20}\.")
GRACE_SECONDS = 7 * 24 * 3600


def run(dist: Path, collected: Path, state: Path):
    current = sorted(entry.name for entry in dist.iterdir() if entry.is_file() and HASHED_NAME.search(entry.name))
    if not current:
        raise ValueError("没有识别到前端哈希产物，跳过静态文件清理")
    history = json.loads(state.read_text(encoding="utf-8")) if state.is_file() else []
    if not history or history[0] != current:
        history = [current, *history[:1]]

    pending = state.with_suffix(".tmp")
    pending.write_text(json.dumps(history), encoding="utf-8")
    pending.replace(state)
    if len(history) < 2:
        return

    retained = set(history[0]) | set(history[1])
    cutoff = time.time() - GRACE_SECONDS
    for entry in collected.iterdir():
        if entry.is_symlink() or not entry.is_file() or not HASHED_NAME.search(entry.name):
            continue
        if entry.name not in retained and entry.stat().st_mtime < cutoff:
            entry.unlink()


if __name__ == "__main__":
    run(Path("/app/frontend/dist"), Path("/app/staticfiles"), Path("/app/run/static-releases.json"))
