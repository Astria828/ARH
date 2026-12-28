"""Compare Git and plain-folder working changes against same-run baselines."""

import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agent.core.change_set import FILE_LIMIT, capture, collect_changes, diff_file


def exercise(root, output, *, git):
    root.mkdir()
    if git:
        subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    for name, body in {"untouched.txt": b"original\n", "modified.txt": b"old\r\n", "removed.txt": b"remove"}.items():
        (root / name).write_bytes(body)
    if git:
        subprocess.run(["git", "add", "."], cwd=root, check=True)
        # Preserve the existing staged entry and a second, pre-run working change.
        (root / "untouched.txt").write_bytes(b"already dirty\n")
    start = capture(root)
    assert start.kind == ("git" if git else "files")
    (root / "modified.txt").write_bytes(b"new\r\n")
    (root / "removed.txt").unlink()
    (root / "added.txt").write_bytes(b"added\n")
    (root / "bytes.bin").write_bytes(b"\0data")
    (root / "large.txt").write_bytes(b"a" * (FILE_LIMIT + 1))
    end = capture(root, kind=start.kind)
    rows, note = collect_changes(start, end, output)
    assert note is None
    changes = {row["path"]: row for row in rows}
    assert set(changes) == {"modified.txt", "removed.txt", "added.txt", "bytes.bin", "large.txt"}, changes
    for name, expected in (("modified.txt", "modified"), ("removed.txt", "deleted"), ("added.txt", "added")):
        change = changes[name]
        assert change["change_type"] == expected and change["content_kind"] == "text"
        result = diff_file({"skip_reason": None, "before_path": None, "after_path": None, **change}, output)
        assert "@@" in result["diff_text"]
    assert changes["bytes.bin"]["content_kind"] == "binary"
    assert changes["large.txt"]["content_kind"] == "truncated"
    assert (root / ".git").exists() == git


def main():
    with tempfile.TemporaryDirectory(prefix="arh-changes-") as path:
        root = Path(path)
        exercise(root / "plain", root / "plain-output", git=False)
        exercise(root / "git", root / "git-output", git=True)
    print("Git and plain-folder Diff verification passed")


if __name__ == "__main__":
    main()
