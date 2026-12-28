"""Inspect local project environments without starting interpreters or scripts."""

from __future__ import annotations

import json
import os
import re
import tomllib
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field
from pathlib import Path, PureWindowsPath

from agent.backends.workspace import VIRTUAL_PROJECT
from agent.core.projects import ProjectPathError, resolve_within_root

_MAX_MANIFEST_BYTES = 512 * 1024
_PYTHON_NAMES = {"python", "python3", "py", "pip", "pytest"}
_NODE_LOCKS = {
    "package-lock.json": "npm", "npm-shrinkwrap.json": "npm", "pnpm-lock.yaml": "pnpm",
    "yarn.lock": "yarn", "bun.lock": "bun", "bun.lockb": "bun",
}
_NODE_CLI_FILES = {
    "npm": ("npm/bin/npm-cli.js",),
    "pnpm": ("pnpm/bin/pnpm.cjs", "pnpm/bin/pnpm.mjs", "pnpm/bin/pnpm.js"),
    "yarn": ("yarn/bin/yarn.js",),
}
_NODE_DIRECTORY_FLAGS = {"npm": {"--prefix", "-C"}, "pnpm": {"--dir", "-C"}, "yarn": {"--cwd"}}
_PYTHON_PACKAGE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]*")
_NODE_PACKAGE = re.compile(r"(?:@[a-zA-Z0-9_-][\w.-]*/)?[a-zA-Z0-9_.-]+")

command_observer: ContextVar[Callable[[dict[str, str]], None] | None] = ContextVar("command_observer", default=None)


@dataclass(frozen=True)
class CommandEnvironment:
    argv: tuple[str, ...]
    cwd: Path
    source: str
    entrypoint: str | None = None
    venv: Path | None = None

    def child_env(self, env: dict[str, str]) -> dict[str, str]:
        if self.venv is not None:
            env.pop("PYTHONHOME", None)
            env["VIRTUAL_ENV"] = str(self.venv)
            scripts = str(self.venv / "Scripts")
            env["PATH"] = os.pathsep.join(filter(None, (scripts, env.get("PATH"))))
        return env


class EnvironmentCommandError(ValueError):
    def __init__(self, message: str, *, exit_code: int = 126) -> None:
        super().__init__(message)
        self.exit_code = exit_code


@dataclass
class PythonEnvironment:
    status: str
    executable: str | None = None
    source: str | None = None
    candidates: list[str] = field(default_factory=list)
    issues: list[str] = field(default_factory=list)
    missing_dependencies: list[str] | None = None


@dataclass
class NodeEnvironment:
    path: str
    status: str = "absent"
    manager: str | None = None
    declared: str | None = None
    executable: str | None = None
    entrypoint: str | None = None
    sources: dict[str, str] = field(default_factory=dict)
    scripts: list[str] = field(default_factory=list)
    issues: list[str] = field(default_factory=list)
    missing_dependencies: list[str] | None = None


class ProjectEnvironment:
    def __init__(self, root: Path) -> None:
        self.root = root

    def inspect(self) -> dict:
        pytest_source = self._pytest_source()
        python = self._python()
        if python.status == "project":
            self._inspect_python_dependencies(python, needs_pytest=pytest_source is not None)

        node = [self._node(self.root, inspect_dependencies=True)]
        for directory in sorted(self.root.iterdir(), key=lambda path: path.name.casefold()):
            if directory.name.startswith(".") or directory.name.casefold() in {"node_modules", "venv", "env"}:
                continue
            if self._file(directory / "package.json") is None:
                continue
            node.append(self._node(directory, inspect_dependencies=True))

        tests: list[dict[str, str | None]] = []
        if pytest_source:
            tests.append({"path": VIRTUAL_PROJECT, "name": "pytest", "command": "python -m pytest", "source": pytest_source})
        for package in node:
            for script in package.scripts:
                if script == "test" or re.fullmatch(r"test:[\w:.-]+", script):
                    command = f"{package.manager} run {script}" if package.manager in _NODE_CLI_FILES else None
                    if package.manager in _NODE_CLI_FILES and package.path != VIRTUAL_PROJECT:
                        directory = package.path.removeprefix(VIRTUAL_PROJECT + "/")
                        flag = {"npm": "--prefix", "pnpm": "--dir", "yarn": "--cwd"}[package.manager]
                        command = f'{package.manager} {flag} "{directory}" run {script}'
                    tests.append({"path": package.path, "name": script, "command": command, "source": "package.json"})
        return {"python": asdict(python), "node": [asdict(package) for package in node], "tests": tests}

    def resolve_command(self, argv: list[str]) -> CommandEnvironment:
        """Resolve an argv already accepted by the backend command permissions."""

        name = Path(argv[0]).name.lower().removesuffix(".exe").removesuffix(".cmd")
        if name in _PYTHON_NAMES:
            python = self._python()
            if python.executable is None or python.source is None:
                raise EnvironmentCommandError(" ".join(python.issues), exit_code=126 if python.status == "conflict" else 127)
            arguments = argv[1:]
            if name == "py" and arguments and re.match(r"-(?:[23]|V:)", arguments[0]):
                raise EnvironmentCommandError("本项目已解析 Python 环境，请用 python 命令直接运行脚本或模块。")
            if name in {"pip", "pytest"}:
                arguments = ["-m", name, *arguments]
            venv = self.root / python.source.split("/", 1)[0] if python.status == "project" else None
            return CommandEnvironment((python.executable, *arguments), self.root, python.source, venv=venv)
        if name in _NODE_CLI_FILES:
            cwd, arguments = self._node_command_directory(name, argv[1:])
            package = self._node(cwd)
            if package.status in {"conflict", "invalid", "unsupported"}:
                raise EnvironmentCommandError(" ".join(package.issues))
            if package.manager and name != package.manager:
                raise EnvironmentCommandError(f"{package.path} 选择了 {package.manager}，请使用该包管理器。")
            command = (package.executable, package.entrypoint) if package.manager else _package_manager_command(name)
            executable, entrypoint = command
            if executable is None:
                raise EnvironmentCommandError(_missing_manager(name), exit_code=127)
            prefix = (executable, entrypoint) if entrypoint else (executable,)
            source = "、".join(package.sources) or "PATH"
            return CommandEnvironment((*prefix, *arguments), cwd, source, entrypoint)

        executable = _path_executable(argv[0])
        if executable is None:
            raise EnvironmentCommandError(f"未找到命令：{argv[0]}", exit_code=127)
        return CommandEnvironment((executable, *argv[1:]), self.root, "PATH")

    def virtual_directory(self, path: Path) -> str:
        relative = path.relative_to(self.root)
        return f"{VIRTUAL_PROJECT}/{relative.as_posix()}" if relative.parts else VIRTUAL_PROJECT

    def _file(self, candidate: Path) -> Path | None:
        return self._contained(candidate) if candidate.is_file() else None

    def _contained(self, candidate: Path) -> Path | None:
        try:
            return Path(resolve_within_root(str(self.root), str(candidate), must_exist=True).path)
        except ProjectPathError:
            return None

    def _read(self, path: Path) -> str:
        resolved = self._file(path)
        if resolved is None:
            raise OSError("项目内的文件不可读")
        with resolved.open("rb") as stream:
            raw = stream.read(_MAX_MANIFEST_BYTES + 1)
        if len(raw) > _MAX_MANIFEST_BYTES:
            raise ValueError("文件超过大小上限")
        return raw.decode("utf-8-sig")

    def _python(self) -> PythonEnvironment:
        valid: list[tuple[str, Path]] = []
        issues = []
        for name in (".venv", "venv", "env"):
            folder = self.root / name
            target = folder / "Scripts" / "python.exe"
            config = folder / "pyvenv.cfg"
            if not os.path.lexists(folder) or (name == "env" and not (target.exists() or config.exists())):
                continue
            executable = self._file(target)
            try:
                metadata = self._read(config)
            except (OSError, ValueError):
                metadata = ""
            if executable and re.search(r"(?mi)^home[ \t]*=[ \t]*\S", metadata):
                valid.append((target.relative_to(self.root).as_posix(), executable))
            else:
                issues.append(f"{name} 缺少可读取的 pyvenv.cfg 或项目内的 Scripts/python.exe。")
        candidates = [source for source, _ in valid]
        if len(valid) > 1:
            return PythonEnvironment("conflict", candidates=candidates, issues=[
                *issues, f"检测到多个项目虚拟环境（{'、'.join(candidates)}），请保留一个可确认的环境。"
            ])
        if valid:
            source, executable = valid[0]
            return PythonEnvironment("project", str(executable), source, candidates, issues)
        system = next((path for name in ("python", "python3") if (path := _path_executable(name))), None)
        if system:
            return PythonEnvironment("system", system, "PATH", issues=[
                *issues, "未确认项目虚拟环境，使用 PATH 中的 Python。"
            ])
        return PythonEnvironment("missing", issues=[*issues, "未确认项目虚拟环境，PATH 中也没有可用的 Python。"])

    def _inspect_python_dependencies(self, python: PythonEnvironment, *, needs_pytest: bool) -> None:
        source = python.source
        assert source is not None
        folder = self.root / source.split("/", 1)[0]
        try:
            if re.search(r"(?mi)^include-system-site-packages\s*=\s*true\s*$", self._read(folder / "pyvenv.cfg")):
                python.issues.append("虚拟环境启用了系统包，本地文件无法完整确认依赖。")
                return
            declared = self._python_requirements()
            if needs_pytest:
                declared.add("pytest")
            packages = self._contained(folder / "Lib" / "site-packages")
            installed = set()
            if packages and packages.is_dir():
                installed = {
                    _normalize_requirement(entry.name.split("-", 1)[0])
                    for entry in packages.iterdir() if entry.name.endswith((".dist-info", ".egg-info"))
                }
        except (OSError, ValueError):
            python.issues.append("无法完整读取 Python 依赖清单。")
            return
        python.missing_dependencies = sorted(declared - installed)

    def _python_requirements(self) -> set[str]:
        requirements: list[str] = []
        if self._file(self.root / "pyproject.toml"):
            project = tomllib.loads(self._read(self.root / "pyproject.toml")).get("project")
            if isinstance(project, dict) and isinstance(project.get("dependencies"), list):
                requirements.extend(item for item in project["dependencies"] if isinstance(item, str))
        if self._file(self.root / "requirements.txt"):
            requirements.extend(line.split("#", 1)[0].strip() for line in self._read(self.root / "requirements.txt").splitlines())
        return {
            _normalize_requirement(match.group())
            for text in requirements if ";" not in text and (match := _PYTHON_PACKAGE.match(text))
            and (not (suffix := text[match.end():].lstrip()) or suffix[0] in "[@<>=!~")
        }

    def _pytest_source(self) -> str | None:
        for filename in ("pytest.ini", ".pytest.ini"):
            if self._file(self.root / filename):
                return filename
        for filename, pattern in (
            ("pyproject.toml", r"(?m)^\s*\[tool\.pytest(?:\.ini_options)?\]"),
            ("setup.cfg", r"(?m)^\s*\[tool:pytest\]"),
            ("tox.ini", r"(?m)^\s*\[pytest\]"),
        ):
            try:
                if re.search(pattern, self._read(self.root / filename)):
                    return filename
            except (OSError, ValueError):
                continue
        tests = self._contained(self.root / "tests")
        for directory in (self.root, tests):
            if directory and any(self._file(path) for pattern in ("test_*.py", "*_test.py") for path in directory.glob(pattern)):
                return "tests/" if directory != self.root else "test_*.py / *_test.py"
        return None

    def _node(self, directory: Path, *, inspect_dependencies: bool = False) -> NodeEnvironment:
        result = NodeEnvironment(self.virtual_directory(directory))
        result.sources.update((filename, manager) for filename, manager in _NODE_LOCKS.items() if self._file(directory / filename))
        manifest = directory / "package.json"
        package: dict = {}
        if os.path.lexists(manifest):
            try:
                package = json.loads(self._read(manifest))
                if not isinstance(package, dict):
                    raise ValueError("package.json 必须为对象")
            except (OSError, ValueError):
                result.status = "invalid"
                result.issues.append(f"{result.path} 的 package.json 无法读取或格式无效。")
                return result
            scripts = package.get("scripts")
            if isinstance(scripts, dict):
                result.scripts = [name for name, command in scripts.items() if isinstance(command, str) and 0 < len(name) <= 128]
            if "packageManager" in package:
                declared = package["packageManager"]
                match = re.fullmatch(r"([a-z][a-z0-9-]*)@([\w.+:/%-]{1,256})", declared) if isinstance(declared, str) else None
                if match is None:
                    result.status = "invalid"
                    result.issues.append(f"{result.path} 的 package.json packageManager 格式无效。")
                    return result
                result.declared = declared
                result.sources = {"package.json packageManager": match[1], **result.sources}
        managers = set(result.sources.values())
        if len(managers) > 1:
            choices = "、".join(f"{source} → {manager}" for source, manager in result.sources.items())
            result.status = "conflict"
            result.issues.append(f"{result.path} 的包管理器来源冲突（{choices}）。")
        elif managers:
            result.manager = managers.pop()
            if result.manager in _NODE_CLI_FILES:
                result.executable, result.entrypoint = _package_manager_command(result.manager)
                result.status = "ready" if result.executable else "missing"
                if result.executable is None:
                    result.issues.append(_missing_manager(result.manager))
            else:
                result.status = "unsupported"
                result.issues.append(f"{result.path} 声明了 {result.manager}，当前支持 npm、pnpm 和 yarn。")
        elif package or os.path.lexists(manifest):
            result.status = "unconfigured"
            result.issues.append("清单未声明 packageManager，也没有锁文件。请在命令中指定包管理器。")
        if inspect_dependencies and package:
            self._inspect_node_dependencies(result, directory, package)
        return result

    def _inspect_node_dependencies(self, result: NodeEnvironment, directory: Path, package: dict) -> None:
        names = set()
        for key in ("dependencies", "devDependencies"):
            if isinstance(package.get(key), dict):
                names.update(package[key])
        optional = package.get("optionalDependencies")
        if isinstance(optional, dict):
            names.difference_update(optional)
        names = {name for name in names if _NODE_PACKAGE.fullmatch(name) and name not in {".", ".."}}
        folders = [directory, *directory.parents[:len(directory.relative_to(self.root).parts)]]
        if names and any(self._file(folder / ".pnp.cjs") or self._file(folder / ".pnp.js") for folder in folders):
            result.issues.append("检测到 Yarn Plug'n'Play，未逐项检查依赖。")
            return
        result.missing_dependencies = sorted(
            name for name in names
            if not any(self._file(folder / "node_modules" / name / "package.json") for folder in folders)
        )

    def _node_command_directory(self, name: str, arguments: list[str]) -> tuple[Path, list[str]]:
        flags = _NODE_DIRECTORY_FLAGS[name]
        target = None
        args = []
        remaining = iter(arguments)
        for arg in remaining:
            if arg == "--":
                args.append(arg)
                args.extend(remaining)
                break
            key, equals, value = arg.partition("=")
            if key not in flags:
                args.append(arg)
                continue
            value = value if equals else next(remaining, "")
            if target is not None or not value or value.startswith("-"):
                raise EnvironmentCommandError("请为包管理器提供一个明确的项目内工作目录。")
            target = value.replace("\\", "/")
        if target is None:
            return self.root, args
        if target == VIRTUAL_PROJECT or target.startswith(VIRTUAL_PROJECT + "/"):
            target = target[len(VIRTUAL_PROJECT):].lstrip("/") or "."
        pure = PureWindowsPath(target)
        if pure.anchor or ".." in pure.parts or any(part.casefold() == ".secrets" for part in pure.parts):
            raise EnvironmentCommandError("包管理器的工作目录必须是项目内的相对路径。")
        folder = self._contained(self.root / target)
        if folder is None or not folder.is_dir():
            raise EnvironmentCommandError("包管理器的工作目录不存在或超出项目范围。")
        return folder, args


def _normalize_requirement(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _path_executable(name: str) -> str | None:
    """Use an executable on PATH, excluding Windows app aliases and shell shims."""

    filename = name if Path(name).suffix else name + ".exe"
    return _path_file(filename) if Path(filename).suffix.lower() == ".exe" else None


def _path_file(filename: str) -> str | None:
    for entry in os.get_exec_path():
        directory = Path(entry.strip('"'))
        if directory.is_absolute() and directory.name.casefold() != "windowsapps":
            candidate = directory / filename
            if candidate.is_file():
                return str(candidate)
    return None


def _package_manager_command(name: str) -> tuple[str | None, str | None]:
    executable = _path_executable(name)
    if executable:
        return executable, None
    shim = _path_file(name + ".cmd")
    if shim:
        home = Path(shim).parent
        sibling_node = home / "node.exe"
        node = str(sibling_node) if sibling_node.is_file() else _path_executable("node")
        for relative in _NODE_CLI_FILES[name]:
            cli = home / "node_modules" / relative
            if node and cli.is_file():
                return node, str(cli)
    return None, None


def _missing_manager(manager: str) -> str:
    return f"找不到可直接运行的 {manager}。请检查 PATH 中的包管理器和 Node.js 安装。"
