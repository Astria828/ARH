"""验证 B3：虚拟路径边界、只读命令、子进程目录和环境。"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from agent.backends.local_shell import build_run_backend  # noqa: E402
from agent.backends.permissions import WRITE_COMMAND_BOUNDARY  # noqa: E402
from agent.core.projects import ProjectPathError  # noqa: E402
from langgraph.store.memory import InMemoryStore  # noqa: E402


def check(name: str, condition: bool, detail: object = None) -> None:
    if not condition:
        raise AssertionError(f"{name}: {detail}")


def main() -> None:
    if "操作系统文件沙箱" not in WRITE_COMMAND_BOUNDARY:
        raise AssertionError("可写命令的产品边界没有写明")
    root = Path(tempfile.mkdtemp(prefix="arh-b3-"))
    try:
        _run(root)
    finally:
        shutil.rmtree(root, ignore_errors=True)
    print("verify_backend_paths: ok")
    print(WRITE_COMMAND_BOUNDARY)


def _run(root: Path) -> None:
    data_dir = root / "arh-data"
    skills_dir = root / "skills"
    project = root / "项目 甲"
    other_project = root / "other"
    outside = root / "outside"
    data_dir.mkdir()
    skills_dir.mkdir()
    project.mkdir()
    other_project.mkdir()
    outside.mkdir()
    (skills_dir / "demo.md").write_text("skill", encoding="utf-8")
    (project / "keep.txt").write_text("keep", encoding="utf-8")
    (outside / "secret.txt").write_text("secret", encoding="utf-8")
    (data_dir / "internal.txt").write_text("internal", encoding="utf-8")
    subprocess.run(["git", "init"], cwd=project, check=True, capture_output=True)

    store = InMemoryStore()
    from agent.core.repo_memory import PROJECT_MEMORY_VIRTUAL_PATH, save_project_memory

    save_project_memory(store, "project-a", expected_revision=0, content="alpha")
    readable = build_run_backend(
        project_id="project-a",
        project_root=str(project),
        run_id="run-read",
        task_kind="qa",
        data_dir=data_dir,
        skills_dir=skills_dir,
        store=store,
    )
    writable = build_run_backend(
        project_id="project-a",
        project_root=str(project),
        run_id="run-write",
        task_kind="coding",
        data_dir=data_dir,
        skills_dir=skills_dir,
        store=store,
    )
    other = build_run_backend(
        project_id="project-b",
        project_root=str(other_project),
        run_id="run-other",
        task_kind="coding",
        data_dir=data_dir,
        skills_dir=skills_dir,
        store=store,
    )

    files = readable.files
    read_keep = files.read("/project/keep.txt")
    check("read project", read_keep.file_data is not None and read_keep.file_data["content"] == "keep", read_keep)
    denied_write = files.write("/project/new.txt", "no")
    check("read-only project write", denied_write.error is not None and not (project / "new.txt").exists(), denied_write)
    skill = files.read("/skills/demo.md")
    check("read skill", skill.file_data is not None and skill.file_data["content"] == "skill", skill)
    denied_skill = files.write("/skills/own.md", "no")
    check("skill read-only", denied_skill.error is not None and not (skills_dir / "own.md").exists(), denied_skill)
    temp_write = files.write("/temp/note.txt", "temp")
    check("temp write", temp_write.error is None and temp_write.path == "/temp/note.txt", temp_write)
    review_write = files.write("/reviews/report.md", "review")
    check("review write", review_write.error is None, review_write)

    escape = files.read("/project/../outside/secret.txt")
    check("dotdot", escape.error is not None and escape.file_data is None, escape)
    absolute = files.read(str(outside / "secret.txt"))
    check("absolute", absolute.error is not None, absolute)
    internal = files.write(str(data_dir / "internal.txt"), "changed")
    check("data dir write", internal.error is not None and (data_dir / "internal.txt").read_text(encoding="utf-8") == "internal", internal)
    artifact_escape = files.write("/artifacts/../escaped.txt", "no")
    check("artifact dotdot", artifact_escape.error is not None and not (data_dir / "artifacts" / "escaped.txt").exists(), artifact_escape)
    memory_file = files.write("/memories/note.md", "no")
    check("memory is not a project file", memory_file.error is not None, memory_file)

    link = project / "link"
    if _mklink("/J", link, outside):
        linked = files.read("/project/link/secret.txt")
        check("junction read", linked.error is not None, linked)
        linked_write = writable.files.write("/project/link/pwned.txt", "no")
        check("junction write", linked_write.error is not None and not (outside / "pwned.txt").exists(), linked_write)
    else:
        raise AssertionError("无法创建 junction，不能把链接逃逸记为通过")

    own_artifact = files.write("/artifacts/own.txt", "mine")
    check("own artifact", own_artifact.error is None, own_artifact)
    own_path = _only_file(data_dir / "artifacts" / "run-read")
    stolen = other.files.read(str(own_path))
    check("other project artifact", stolen.error is not None, stolen)
    other_virtual = other.files.read("/artifacts/own.txt")
    check("other run virtual artifact", other_virtual.error is not None, other_virtual)

    denied = writable.composite.write("/memories/note.md", "no")
    check("memory is read-only", denied.error is not None, denied)
    remembered = readable.composite.read(PROJECT_MEMORY_VIRTUAL_PATH)
    check(
        "memory read",
        remembered.file_data is not None and "alpha" in remembered.file_data["content"],
        remembered,
    )
    hidden = other.composite.read(PROJECT_MEMORY_VIRTUAL_PATH)
    check("other project memory", hidden.file_data is None or "alpha" not in hidden.file_data["content"], hidden)

    blocked = files.execute("python -c \"print('run')\"")
    check("read-only execute", blocked.exit_code == 126 and "任意命令" in blocked.output, blocked)
    marker = project / "fsmonitor-ran.txt"
    hook = project / "fsmonitor_hook.py"
    hook.write_text(
        "import pathlib, sys\npathlib.Path(sys.argv[1]).write_text('ran', encoding='utf-8')\n",
        encoding="utf-8",
    )
    hook_command = _quoted_git_command(sys.executable, str(hook), str(marker))
    subprocess.run(["git", "config", "core.fsmonitor", hook_command], cwd=project, check=True)
    subprocess.run(["git", "config", "alias.status", "!" + hook_command], cwd=project, check=True)
    status = files.execute("git status --porcelain=v1")
    check("read-only git status", status.exit_code == 0, status)
    check("fsmonitor not run", not marker.exists(), status.output)
    traversed = files.execute(r"git diff src\..\..\secret")
    check("backslash traversal", traversed.exit_code == 126, traversed)
    pushed = files.execute("git push")
    check("read-only git push", pushed.exit_code == 126, pushed)
    check("no process left after deny", files.active_processes == 0)

    created = writable.files.write("/project/made.txt", "made")
    check("coding write", created.error is None and (project / "made.txt").read_text(encoding="utf-8") == "made", created)
    _check_subprocess(writable.files, project)
    _check_artifact_junction(project, skills_dir, outside, store)
    names = sorted(path.name for path in project.iterdir())
    check("project has no askpass", "gitee_askpass.cmd" not in names and ".secrets" not in names, names)


def _check_subprocess(files, project: Path) -> None:
    code = (
        "import os; "
        "print(os.getcwd()); "
        "print('OPENAI=' + os.environ.get('OPENAI_API_KEY', '')); "
        "print('GITEE=' + os.environ.get('GITEE_TOKEN', '')); "
        "print('GITHUB=' + os.environ.get('GITHUB_TOKEN', '')); "
        "print('ASKPASS=' + os.environ.get('GIT_ASKPASS', ''))"
    )
    previous = {name: os.environ.get(name) for name in ("OPENAI_API_KEY", "GITEE_TOKEN", "GITHUB_TOKEN", "GIT_ASKPASS", "PATH")}
    os.environ["PATH"] = str(Path(sys.executable).parent) + os.pathsep + os.environ.get("PATH", "")
    os.environ["OPENAI_API_KEY"] = "sk-test-secret"
    os.environ["GITEE_TOKEN"] = "gitee-secret"
    os.environ["GITHUB_TOKEN"] = "gh-secret"
    os.environ["GIT_ASKPASS"] = "askpass-secret"
    try:
        scripts = project / "scripts"
        scripts.mkdir()
        (scripts / "run.py").write_text("print('script-ok')\n", encoding="utf-8")
        script_run = files.execute(r"python scripts\run.py")
        check("windows backslash path", script_run.exit_code == 0 and "script-ok" in script_run.output, script_run)
        result = files.execute("python -c " + __import__("shlex").quote(code))
    finally:
        for name, value in previous.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
    check("write execute", result.exit_code == 0, result)
    lines = [line.strip() for line in result.output.splitlines() if line.strip()]
    expected = str(project.resolve())
    check("cwd", bool(lines) and lines[0].casefold() == expected.casefold(), f"output={result.output!r} expected={expected!r}")
    check(
        "env scrubbed",
        lines[1:] == ["OPENAI=", "GITEE=", "GITHUB=", "ASKPASS="] and "sk-test-secret" not in result.output,
        result.output,
    )
    check("process released", files.active_processes == 0)


def _check_artifact_junction(project: Path, skills_dir: Path, outside: Path, store) -> None:
    junction_data = project.parent / "junction-data"
    outside_runs = outside / "run-parent"
    junction_data.mkdir()
    outside_runs.mkdir()
    if not _mklink("/J", junction_data / "artifacts", outside_runs):
        raise AssertionError("无法创建 junction，不能把运行目录逃逸记为通过")
    try:
        build_run_backend(
            project_id="project-a",
            project_root=str(project),
            run_id="run-junction",
            task_kind="qa",
            data_dir=junction_data,
            skills_dir=skills_dir,
            store=store,
        )
    except ProjectPathError as exc:
        check("artifact junction", exc.code == "project_path_denied", exc.code)
    else:
        raise AssertionError("artifact junction was accepted")
    created = list(outside_runs.iterdir())
    check("junction target untouched", not created, created)


def _quoted_git_command(*parts: str) -> str:
    return " ".join('"' + part.replace("\\", "/") + '"' for part in parts)


def _only_file(directory: Path) -> Path:
    files = [path for path in directory.iterdir() if path.is_file()]
    if len(files) != 1:
        raise AssertionError(f"expected one artifact, got {files}")
    return files[0]


def _mklink(kind: str, link: Path, target: Path) -> bool:
    completed = subprocess.run(
        ["cmd", "/c", "mklink", kind, str(link), str(target)],
        capture_output=True,
        text=True,
        check=False,
    )
    return completed.returncode == 0 and link.exists()


if __name__ == "__main__":
    main()
