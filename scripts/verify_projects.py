"""验证项目路径规则。不启动 HTTP，也不写入业务 Store。"""

from __future__ import annotations

import ctypes
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from agent.core.projects import (  # noqa: E402
    PathPolicy,
    ProjectLocation,
    ProjectPathError,
    create_empty_project_directory,
    default_project_name,
    path_relation,
    confirm_created,
    prepare_create,
    prepare_register,
    prepare_relink,
    prepare_restore,
    probe_path_accessible,
    resolve_existing_directory,
    resolve_within_root,
)
from agent.core.settings import ARH_DATA_DIR, PROJECT_ROOT as PROGRAM_DIR  # noqa: E402

PASSES = 0
FAILURES: list[str] = []
LIMITS: list[str] = []


def check(name: str, fn) -> None:
    global PASSES
    try:
        outcome = fn()
    except Exception as exc:
        FAILURES.append(f"{name}: {exc}")
        print(f"FAIL {name}: {exc}")
        return
    if outcome == "LIMIT":
        return
    PASSES += 1
    print(f"PASS {name}")


def limit(name: str, reason: str) -> str:
    LIMITS.append(f"{name}: {reason}")
    print(f"LIMIT {name}: {reason}")
    return "LIMIT"


def expect(code: str, fn) -> ProjectPathError:
    try:
        fn()
    except ProjectPathError as exc:
        if exc.code != code:
            raise AssertionError(f"expected {code}, got {exc.code}: {exc.message} {exc.details}") from exc
        return exc
    raise AssertionError(f"expected ProjectPathError {code}")


def _short_path(path: Path) -> str | None:
    buffer = ctypes.create_unicode_buffer(32768)
    size = ctypes.windll.kernel32.GetShortPathNameW(str(path), buffer, len(buffer))
    if not size:
        return None
    short = buffer.value
    if short.casefold() == str(path).casefold():
        return None
    return short


def _other_drive_directory(system_drive: str) -> Path | None:
    bits = ctypes.windll.kernel32.GetLogicalDrives()
    for index in range(26):
        letter = chr(65 + index)
        if f"{letter}:" == system_drive.upper():
            continue
        if not bits & (1 << index):
            continue
        try:
            return Path(tempfile.mkdtemp(prefix="arh-proj-", dir=f"{letter}:\\"))
        except OSError:
            continue
    return None


def _run_mklink(kind: str, link: Path, target: Path) -> bool:
    completed = subprocess.run(
        ["cmd", "/c", "mklink", kind, str(link), str(target)],
        capture_output=True,
        text=True,
    )
    return completed.returncode == 0


def _username() -> str:
    return os.environ.get("USERNAME", "").strip()


def _icacls(args: list[str]) -> bool:
    completed = subprocess.run(["icacls", *args], capture_output=True, text=True)
    return completed.returncode == 0


def _verify_key_relations() -> None:
    if path_relation(r"C:\work\demo", r"c:\work\demo/") != "equal":
        raise AssertionError("case and trailing separator must be the same directory")
    if path_relation(r"C:\work\demo", r"C:\work\demo\bar") != "contains":
        raise AssertionError("parent must contain child")
    if path_relation(r"C:\work\demo\bar", r"C:\work\demo") != "contained":
        raise AssertionError("child must be contained")
    if path_relation(r"C:\work\foo", r"C:\work\foobar") != "disjoint":
        raise AssertionError("prefix text must not count as nesting")
    if path_relation("C:\\", r"C:\work") != "contains":
        raise AssertionError("drive root must contain its children")
    if path_relation(r"C:\work", r"D:\work") != "disjoint":
        raise AssertionError("different drives must be disjoint")
    if path_relation(r"\\server\share\a", r"\\server\share\a\b") != "contains":
        raise AssertionError("UNC parent must contain child")


def _verify_representations(root: Path) -> None:
    folder = root / "项目 目录"
    folder.mkdir()
    (folder / "keep.txt").write_text("keep", encoding="utf-8")
    before = sorted(path.name for path in folder.iterdir())
    direct = resolve_existing_directory(str(folder))
    variants = [
        str(folder) + "\\",
        str(folder).replace("\\", "/"),
        str(folder).swapcase() if str(folder).swapcase() != str(folder) else str(folder).upper(),
        str(folder / "."),
        str(folder / "sub" / ".."),
    ]
    # 盘符大小写单独覆盖，避免整段 upper 在非 ASCII 上改变含义。
    drive, tail = os.path.splitdrive(str(folder))
    variants.append(drive.swapcase() + tail)
    for variant in variants:
        resolved = resolve_existing_directory(variant)
        if resolved.path_key != direct.path_key:
            raise AssertionError(f"representation drifted: {variant} -> {resolved.path}")
    if default_project_name(direct) != "项目 目录":
        raise AssertionError(direct.path)
    registered = prepare_register(str(folder), [], policy=_isolated_policy(root))
    if registered.path_key != direct.path_key:
        raise AssertionError("register changed the resolved directory")
    after = sorted(path.name for path in folder.iterdir())
    if before != after or (folder / "keep.txt").read_text(encoding="utf-8") != "keep":
        raise AssertionError("register must leave directory contents unchanged")
    short = _short_path(folder)
    if short is None:
        limit("8.3 short name", "卷没有返回与长路径不同的 8.3 名称")
        return None
    short_resolved = resolve_existing_directory(short)
    if short.casefold() == direct.path_key:
        raise AssertionError("short name unexpectedly matched before resolution")
    if short_resolved.path_key != direct.path_key:
        raise AssertionError(f"short name resolved to {short_resolved.path}")
    return None


def _isolated_policy(root: Path) -> PathPolicy:
    program = root / "internal-program"
    data = root / "internal-data"
    program.mkdir(exist_ok=True)
    data.mkdir(exist_ok=True)
    return PathPolicy(program_dir=program, data_dir=data)


def _verify_links(root: Path) -> None:
    policy = _isolated_policy(root)
    target = root / "真实目录"
    target.mkdir()
    outside = root / "外部目录"
    outside.mkdir()
    (outside / "secret.txt").write_text("secret", encoding="utf-8")
    junction = root / "目录联接"
    if not _run_mklink("/J", junction, target):
        limit("junction", "mklink /J 失败，本环境未验证目录联接")
    else:
        resolved = resolve_existing_directory(str(junction))
        if resolved.path != resolve_existing_directory(str(target)).path:
            raise AssertionError(f"junction resolved to {resolved.path}")
        if str(junction).casefold() == resolved.path_key:
            raise AssertionError("junction key must come from the final target, not text casefold")
        duplicate = expect(
            "project_path_duplicate",
            lambda: prepare_register(
                str(junction),
                [ProjectLocation("p-target", resolved.path_key, "active")],
                policy=policy,
            ),
        )
        if duplicate.details.get("project_id") != "p-target":
            raise AssertionError(duplicate.details)
    link = root / "目录符号链接"
    try:
        os.symlink(target, link, target_is_directory=True)
    except OSError as exc:
        limit("symlink", f"无法创建目录符号链接（{exc.winerror if hasattr(exc, 'winerror') else exc}）")
        return None
    resolved_link = resolve_existing_directory(str(link))
    if resolved_link.path_key != resolve_existing_directory(str(target)).path_key:
        raise AssertionError(f"symlink resolved to {resolved_link.path}")
    if str(link).casefold() == resolved_link.path_key:
        raise AssertionError("symlink key collapsed by text casefold")
    return None


def _verify_containment(root: Path) -> None:
    project = root / "授权项目"
    project.mkdir()
    inside = project / "src"
    inside.mkdir()
    (inside / "app.txt").write_text("app", encoding="utf-8")
    outside = root / "授权外"
    outside.mkdir()
    (outside / "secret.txt").write_text("secret", encoding="utf-8")
    (project / "notes.txt").write_text("notes", encoding="utf-8")

    contained = resolve_within_root(str(project), r"src\app.txt", must_exist=True)
    project_key = resolve_existing_directory(str(project)).path_key
    if Path(contained.path).name != "app.txt" or path_relation(contained.path_key, project_key) != "contained":
        raise AssertionError(contained.path)
    absolute = resolve_within_root(str(project), str(inside / "app.txt"), must_exist=True)
    if absolute.path_key != contained.path_key:
        raise AssertionError(absolute.path)
    dotted = resolve_within_root(str(project), r"src\.\app.txt", must_exist=True)
    if dotted.path_key != contained.path_key:
        raise AssertionError(dotted.path)
    created = resolve_within_root(str(project), r"new\file.txt", must_exist=False)
    if path_relation(created.path_key, resolve_existing_directory(str(project)).path_key) != "contained":
        raise AssertionError(created.path)
    if os.path.exists(created.path):
        raise AssertionError("resolving a new path must not create it")

    expect("project_path_denied", lambda: resolve_within_root(str(project), r"..\授权外\secret.txt"))
    expect("project_path_denied", lambda: resolve_within_root(str(project), str(outside / "secret.txt")))
    expect("project_path_denied", lambda: resolve_within_root(str(project), r"\Windows"))
    expect("project_path_denied", lambda: resolve_within_root(str(project), "C:outside.txt"))
    expect("project_path_missing", lambda: resolve_within_root(str(project), "missing.txt", must_exist=True))
    expect("project_path_not_dir", lambda: resolve_within_root(str(project), r"notes.txt\child"))

    escape = project / "逃逸联接"
    if not _run_mklink("/J", escape, outside):
        limit("containment junction", "mklink /J 失败，未验证联接逃逸")
    else:
        expect("project_path_denied", lambda: resolve_within_root(str(project), r"逃逸联接\secret.txt", must_exist=True))
        expect("project_path_denied", lambda: resolve_within_root(str(project), r"逃逸联接\new.txt"))
    symlink = project / "逃逸链接"
    try:
        os.symlink(outside, symlink, target_is_directory=True)
    except OSError as exc:
        limit("containment symlink", f"无法创建符号链接（{getattr(exc, 'winerror', exc)}）")
        return None
    expect("project_path_denied", lambda: resolve_within_root(str(project), r"逃逸链接\secret.txt", must_exist=True))
    expect("project_path_denied", lambda: resolve_within_root(str(project), r"逃逸链接\brand-new.txt"))
    # Windows 在跟随符号链接之前折叠 ..，最终位置仍在授权根内。
    stayed = resolve_within_root(str(project), r"逃逸链接\..\src\app.txt", must_exist=True)
    if stayed.path_key != contained.path_key:
        raise AssertionError(stayed.path)
    return None


def _verify_conflicts_and_internal(root: Path) -> None:
    policy = _isolated_policy(root)
    parent = root / "工作区"
    child = parent / "子项目"
    sibling = root / "并列项目"
    parent.mkdir()
    child.mkdir()
    sibling.mkdir()
    parent_resolved = resolve_existing_directory(str(parent))
    child_resolved = resolve_existing_directory(str(child))
    archived = ProjectLocation("p-old", parent_resolved.path_key, "archived")
    active_child = ProjectLocation("p-child", child_resolved.path_key, "active")

    duplicate = expect(
        "project_path_duplicate",
        lambda: prepare_register(str(parent) + "\\", [archived], policy=policy),
    )
    if duplicate.details.get("status") != "archived" or duplicate.details.get("restorable") is not True:
        raise AssertionError(duplicate.details)
    expect(
        "project_path_overlap",
        lambda: prepare_register(str(child), [archived], policy=policy),
    )
    expect(
        "project_path_overlap",
        lambda: prepare_register(str(parent), [active_child], policy=policy),
    )
    sibling_resolved = prepare_register(str(sibling), [archived, active_child], policy=policy)
    if sibling_resolved.path_key == parent_resolved.path_key:
        raise AssertionError("sibling collapsed into parent")

    expect(
        "project_path_forbidden_internal",
        lambda: prepare_register(str(policy.program_dir), [], policy=policy),
    )
    nested_program = policy.program_dir / "agent"
    nested_program.mkdir()
    expect(
        "project_path_forbidden_internal",
        lambda: prepare_register(str(nested_program), [], policy=policy),
    )
    expect(
        "project_path_forbidden_internal",
        lambda: prepare_register(str(root), [], policy=policy),
    )
    future_data = root / "未来数据"
    future_policy = PathPolicy(program_dir=policy.program_dir, data_dir=future_data / "ARH")
    container = root / "未来数据"
    container.mkdir()
    expect(
        "project_path_forbidden_internal",
        lambda: prepare_register(str(container), [], policy=future_policy),
    )
    expect(
        "project_path_forbidden_internal",
        lambda: prepare_create(str(container), "ARH", [], policy=future_policy),
    )
    other = prepare_create(str(container), "其他", [], policy=future_policy)
    if Path(other.path).name != "其他" or Path(other.path).exists():
        raise AssertionError("prepare_create must only return the candidate path")

    program_error = expect(
        "project_path_forbidden_internal",
        lambda: prepare_register(str(PROGRAM_DIR), []),
    )
    if program_error.details.get("scope") != "program":
        raise AssertionError(program_error.details)


def _verify_create_relink_restore(root: Path) -> None:
    policy = _isolated_policy(root)
    parent = root / "新建父目录"
    parent.mkdir()
    for name in ["a/b", "a\\b", "..", ".", "CON", "aux.txt", "名字.", " 名字", ""]:
        expect("invalid_request", lambda name=name: prepare_create(str(parent), name, [], policy=policy))
    expect("project_path_missing", lambda: prepare_create(str(parent / "缺失"), "app", [], policy=policy))
    file_path = parent / "不是目录.txt"
    file_path.write_text("x", encoding="utf-8")
    expect("project_path_not_dir", lambda: prepare_register(str(file_path), [], policy=policy))
    expect("invalid_request", lambda: prepare_register("相对路径", [], policy=policy))
    expect("project_path_missing", lambda: prepare_register(str(parent / "缺失目录"), [], policy=policy))

    expected = prepare_create(str(parent), "新应用", [], policy=policy)
    parent_key = resolve_existing_directory(str(parent)).path_key
    if Path(expected.path).name != "新应用" or path_relation(expected.path_key, parent_key) != "contained":
        raise AssertionError(f"candidate drifted: {expected.path}")
    if Path(expected.path).exists():
        raise AssertionError("prepare_create created the folder")
    created = create_empty_project_directory(expected, [], policy=policy)
    if created.path_key != expected.path_key:
        raise AssertionError(f"created {created.path}")
    if any(Path(created.path).iterdir()):
        raise AssertionError("new project directory must stay empty")
    expect(
        "project_target_exists",
        lambda: prepare_create(str(parent), "新应用", [], policy=policy),
    )
    (Path(created.path) / "已有.txt").write_text("keep", encoding="utf-8")
    expect(
        "project_target_exists",
        lambda: confirm_created(expected, [], policy=policy),
    )
    if not (Path(created.path) / "已有.txt").is_file():
        raise AssertionError("confirm failure removed the directory")

    fresh = prepare_create(str(parent), "空项目", [], policy=policy)
    made = create_empty_project_directory(fresh, [], policy=policy)
    location = ProjectLocation("p-new", made.path_key, "active")
    rebound = prepare_relink(str(made.path), project_id="p-new", projects=[location], policy=policy)
    if rebound.path_key != made.path_key:
        raise AssertionError("relink to the same directory drifted")
    other = root / "迁移目标"
    other.mkdir()
    other_resolved = prepare_relink(str(other), project_id="p-new", projects=[location], policy=policy)
    occupied = ProjectLocation("p-other", other_resolved.path_key, "archived")
    taken = expect(
        "project_path_duplicate",
        lambda: prepare_relink(str(other), project_id="p-new", projects=[location, occupied], policy=policy),
    )
    if taken.details.get("restorable") is not True:
        raise AssertionError(taken.details)
    another = parent / "另一个"
    another.mkdir()
    another_location = ProjectLocation(
        "p-another",
        resolve_existing_directory(str(another)).path_key,
        "active",
    )
    expect(
        "project_path_overlap",
        lambda: prepare_relink(
            str(parent),
            project_id="p-new",
            projects=[location, another_location],
            policy=policy,
        ),
    )

    archived = ProjectLocation("p-new", made.path_key, "archived")
    restored = prepare_restore(archived, [archived], root_path=made.path, policy=policy)
    if restored.path_key != made.path_key:
        raise AssertionError(restored.path)
    shutil.rmtree(made.path)
    expect(
        "project_path_missing",
        lambda: prepare_restore(archived, [archived], root_path=made.path, policy=policy),
    )
    if Path(made.path).exists():
        raise AssertionError("restore created a missing directory")
    moved = expect(
        "project_path_denied",
        lambda: prepare_restore(archived, [archived], root_path=str(other), policy=policy),
    )
    if moved.details.get("project_id") != "p-new":
        raise AssertionError(moved.details)
    if not probe_path_accessible(str(other), root_path_key=other_resolved.path_key):
        raise AssertionError("existing directory must probe accessible")
    if probe_path_accessible(made.path, root_path_key=made.path_key):
        raise AssertionError("removed directory must probe inaccessible")
    if probe_path_accessible(str(other), root_path_key=made.path_key):
        raise AssertionError("key mismatch must probe inaccessible")


def _verify_other_drive(root: Path) -> str | None:
    policy = _isolated_policy(root)
    other_root = _other_drive_directory(Path(tempfile.gettempdir()).drive)
    if other_root is None:
        return limit("other drive", "没有可写的其他盘符，未验证跨盘真实目录")
    try:
        folder = other_root / "跨盘 项目"
        folder.mkdir()
        resolved = prepare_register(str(folder), [], policy=policy)
        if path_relation(resolved.path_key, resolve_existing_directory(str(root)).path_key) != "disjoint":
            raise AssertionError("other drive collapsed into the system drive")
        junction = root / "跨盘联接"
        if not _run_mklink("/J", junction, folder):
            limit("cross-drive junction", "mklink /J 失败，未验证不同盘符指向同一目录")
            return None
        linked = resolve_existing_directory(str(junction))
        if linked.path_key != resolved.path_key:
            raise AssertionError(f"cross-drive junction resolved to {linked.path}")
        if os.path.splitdrive(str(junction))[0].casefold() == os.path.splitdrive(linked.path)[0].casefold():
            raise AssertionError("junction and target stayed on the same drive letter")
        expect(
            "project_path_duplicate",
            lambda: prepare_register(
                str(junction),
                [ProjectLocation("p-drive", resolved.path_key, "active")],
                policy=policy,
            ),
        )
    finally:
        junction = root / "跨盘联接"
        if junction.exists():
            os.rmdir(junction)
        shutil.rmtree(other_root, ignore_errors=True)
    return None


def _verify_acl(root: Path) -> str | None:
    user = _username()
    if not user:
        return limit("acl", "缺少 USERNAME，未验证无权访问")
    hidden = root / "禁止访问"
    hidden.mkdir()
    (hidden / "secret.txt").write_text("secret", encoding="utf-8")
    read_limited = False
    if not _icacls([str(hidden), "/inheritance:r", "/deny", f"{user}:(OI)(CI)(F)"]):
        limit("acl read", "icacls 未能设置拒绝访问")
        read_limited = True
    else:
        try:
            try:
                resolve_existing_directory(str(hidden))
            except ProjectPathError as exc:
                if exc.code != "project_path_denied":
                    raise AssertionError(f"unexpected {exc.code}") from exc
            else:
                limit("acl read", "当前进程仍可读取被拒绝的目录，未形成无权访问")
                read_limited = True
        finally:
            _icacls([str(hidden), "/reset"])

    locked = root / "禁止写入"
    locked.mkdir()
    write_limited = False
    if not _icacls([str(locked), "/deny", f"{user}:(AD)"]):
        limit("acl write", "icacls 未能拒绝创建子目录")
        write_limited = True
    else:
        try:
            try:
                prepare_create(str(locked), "child", [], policy=_isolated_policy(root))
            except ProjectPathError as exc:
                if exc.code != "project_path_denied":
                    raise AssertionError(f"unexpected {exc.code}") from exc
            else:
                limit("acl write", "当前进程仍可在被拒绝的目录创建子目录")
                write_limited = True
        finally:
            _icacls([str(locked), "/remove:d", user])
    if read_limited and write_limited:
        return "LIMIT"
    return None


def main() -> None:
    check("path relation", _verify_key_relations)
    with tempfile.TemporaryDirectory(prefix="arh-projects-") as temporary:
        root = Path(temporary)
        check("representations", lambda: _verify_representations(root))
        check("links", lambda: _verify_links(root))
        check("containment", lambda: _verify_containment(root))
        check("conflicts and internal", lambda: _verify_conflicts_and_internal(root))
        check("create relink restore", lambda: _verify_create_relink_restore(root))
        check("other drive", lambda: _verify_other_drive(root))
        check("acl", lambda: _verify_acl(root))
        if ARH_DATA_DIR.exists():
            check(
                "real data dir",
                lambda: expect("project_path_forbidden_internal", lambda: prepare_register(str(ARH_DATA_DIR), []))
                or None,
            )
    print()
    print(f"verify_projects: {PASSES} checks passed, {len(LIMITS)} environment limits, {len(FAILURES)} failed")
    for item in LIMITS:
        print(f"LIMIT {item}")
    if FAILURES:
        sys.exit(1)


if __name__ == "__main__":
    main()
