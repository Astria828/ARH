from __future__ import annotations

import shutil
import sys
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_DIR = PROJECT_ROOT / "agent" / "skills"
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from agent.core.settings import SKILLS_DIR  # noqa: E402


def sync_skills() -> Path:
    """Use the bundled read-only skills or copy them to the configured resource directory."""

    target_dir = SKILLS_DIR
    if target_dir.resolve() == SOURCE_DIR.resolve():
        return target_dir
    target_dir.mkdir(parents=True, exist_ok=True)
    for source in SOURCE_DIR.iterdir():
        if not source.is_dir():
            continue
        shutil.copytree(source, target_dir / source.name, dirs_exist_ok=True)
    return target_dir


def main() -> None:
    target_dir = sync_skills()
    print(f"skills synced to: {target_dir}")


if __name__ == "__main__":
    main()
