"""Host discovery and project configuration for ``cw-plugin dev``."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import click
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import InvalidVersion, Version

HOST_ENV_VARS = ("CW_HOST_PATH", "CW_APP_PATH")
PROJECT_CONFIG_FILENAME = ".cwdev.json"
USER_CONFIG_ENV = "CW_SDK_CONFIG"

PACKAGE_EXECUTABLES = (
    "ClassWidgets-2.exe",
    "Class Widgets 2.exe",
    "ClassWidgets-2",
    "Class Widgets 2",
)


class DevHostError(RuntimeError):
    """A host or development config cannot be used."""


@dataclass
class ProjectConfig:
    host: str | None = None
    work_dir: Path | None = None
    watch: list[Path] | bool = False
    shared_data: bool = False
    pass_args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    source_path: Path | None = None


@dataclass
class HostCandidate:
    path: Path
    kind: str
    command: list[str]
    cwd: Path
    label: str = ""
    version: str = ""
    api_version: str = ""
    problem: str = ""

    @property
    def valid(self) -> bool:
        return not self.problem

    def display(self) -> str:
        mode = "源码" if self.kind == "source" else "打包版"
        versions = ""
        if self.version:
            versions = f" v{self.version}"
            if self.api_version:
                versions += f" (API {self.api_version})"
        return f"{self.path} [{mode}{versions}]"


def user_config_path() -> Path:
    override = os.environ.get(USER_CONFIG_ENV, "").strip()
    if override:
        return Path(override).expanduser()
    return Path(click.get_app_dir("class-widgets-sdk", roaming=False)) / "config.json"


def _read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as error:
        raise DevHostError(f"JSON 格式错误：{path}（{error}）") from error
    except OSError as error:
        raise DevHostError(f"无法读取配置：{path}（{error}）") from error
    if not isinstance(data, dict):
        raise DevHostError(f"配置顶层必须是对象：{path}")
    return data


def load_user_config() -> dict[str, Any]:
    path = user_config_path()
    if not path.is_file():
        return {}
    return _read_json(path)


def save_user_config(data: dict[str, Any]) -> Path:
    path = user_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def load_project_config(plugin_dir: Path) -> ProjectConfig:
    config_path = plugin_dir / PROJECT_CONFIG_FILENAME
    if not config_path.is_file():
        return ProjectConfig(source_path=None)

    data = _read_json(config_path)
    host_value = data.get("host")
    if host_value is not None and not isinstance(host_value, str):
        raise DevHostError(f"{config_path}: host 必须是字符串路径或 \"auto\"")

    work_dir_value = data.get("work_dir")
    if work_dir_value is not None and not isinstance(work_dir_value, str):
        raise DevHostError(f"{config_path}: work_dir 必须是字符串")
    work_dir = None
    if work_dir_value:
        candidate = Path(work_dir_value).expanduser()
        work_dir = candidate if candidate.is_absolute() else (plugin_dir / candidate)
        work_dir = work_dir.absolute()

    watch_value = data.get("watch", False)
    watch: list[Path] | bool
    if isinstance(watch_value, bool):
        watch = watch_value
    elif isinstance(watch_value, list) and all(isinstance(item, str) for item in watch_value):
        entries = []
        for item in watch_value:
            candidate = Path(item).expanduser()
            entries.append(candidate if candidate.is_absolute() else plugin_dir / candidate)
        watch = entries
    else:
        raise DevHostError(f"{config_path}: watch 必须是布尔值或路径字符串数组")

    shared_data = data.get("shared_data", False)
    if not isinstance(shared_data, bool):
        raise DevHostError(f"{config_path}: shared_data 必须是布尔值")

    pass_args = data.get("pass_args", [])
    if not isinstance(pass_args, list) or not all(isinstance(item, str) for item in pass_args):
        raise DevHostError(f"{config_path}: pass_args 必须是字符串数组")

    env = data.get("env", {})
    if not isinstance(env, dict) or not all(
        isinstance(key, str) and isinstance(value, str) for key, value in env.items()
    ):
        raise DevHostError(f"{config_path}: env 必须是字符串到字符串的对象")

    return ProjectConfig(
        host=host_value,
        work_dir=work_dir,
        watch=watch,
        shared_data=shared_data,
        pass_args=list(pass_args),
        env=dict(env),
        source_path=config_path,
    )


def project_default_work_dir(plugin_dir: Path) -> Path:
    return (plugin_dir / ".cwdev" / "work").absolute()


def _python_for_source(source_root: Path) -> Path | None:
    if sys.platform == "win32":
        candidates = [
            source_root / ".venv" / "Scripts" / "python.exe",
            source_root / "venv" / "Scripts" / "python.exe",
        ]
    else:
        candidates = [
            source_root / ".venv" / "bin" / "python",
            source_root / "venv" / "bin" / "python",
        ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    if importlib.util.find_spec("PySide6") is not None:
        return Path(sys.executable)
    return None


def _find_packaged_executable(directory: Path) -> Path | None:
    if not directory.is_dir():
        return None
    lowered = {entry.name.lower(): entry for entry in directory.iterdir() if entry.is_file()}
    for name in PACKAGE_EXECUTABLES:
        executable = lowered.get(name.lower())
        if executable is not None:
            return executable
    return None


def resolve_host_path(raw_path: Path) -> HostCandidate:
    path = raw_path.expanduser().resolve()
    if path.is_file():
        if (
            path.name.lower().endswith(".py")
            and path.name == "app.py"
            and path.parent.name == "src"
        ):
            source_root = path.parent.parent
            python = _python_for_source(source_root)
            if python is None:
                raise DevHostError(
                    f"源码宿主缺少可用的 Python 环境：{source_root}"
                    "（需要 .venv 或已安装 PySide6 的 Python）"
                )
            return HostCandidate(
                path=source_root,
                kind="source",
                command=[str(python), str(path)],
                cwd=source_root,
            )
        return HostCandidate(
            path=path,
            kind="package",
            command=[str(path)],
            cwd=path.parent,
        )

    if path.is_dir():
        app_py = path / "src" / "app.py"
        if app_py.is_file():
            python = _python_for_source(path)
            if python is None:
                raise DevHostError(
                    f"源码宿主缺少可用的 Python 环境：{path}"
                    "（需要 .venv 或已安装 PySide6 的 Python）"
                )
            return HostCandidate(
                path=path,
                kind="source",
                command=[str(python), str(app_py)],
                cwd=path,
            )
        executable = _find_packaged_executable(path)
        if executable is not None:
            return HostCandidate(
                path=executable,
                kind="package",
                command=[str(executable)],
                cwd=executable.parent,
            )
        # An install directory may keep the executable under a nested bin folder.
        for subdir in ("bin", "app"):
            executable = _find_packaged_executable(path / subdir)
            if executable is not None:
                return HostCandidate(
                    path=executable,
                    kind="package",
                    command=[str(executable)],
                    cwd=executable.parent,
                )

    raise DevHostError(f"无法识别为 Class Widgets 2 宿主：{raw_path}")


def probe_host(candidate: HostCandidate, timeout: float = 8.0) -> HostCandidate:
    env = os.environ.copy()
    env.setdefault("QT_QPA_PLATFORM", "offscreen")
    creationflags = 0
    if sys.platform == "win32":
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    try:
        result = subprocess.run(
            [*candidate.command, "--version"],
            cwd=str(candidate.cwd),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=creationflags,
            check=False,
        )
    except subprocess.TimeoutExpired:
        candidate.problem = "宿主不支持 --version 或启动超时（可能版本过旧，需要更新主程序）"
        return candidate
    except OSError as error:
        candidate.problem = f"无法启动宿主：{error}"
        return candidate

    output = f"{result.stdout}\n{result.stderr}"
    app_match = re.search(r"Class Widgets 2\s+(\S+)", output)
    api_match = re.search(r"Plugin API\s+(\S+)", output)
    if result.returncode != 0 or not app_match:
        detail = (
            output.strip().splitlines()[-1] if output.strip() else f"退出码 {result.returncode}"
        )
        candidate.problem = f"宿主未返回版本信息：{detail}"
        return candidate

    candidate.version = app_match.group(1)
    candidate.api_version = api_match.group(1) if api_match else ""
    if candidate.kind == "source" and candidate.command:
        try:
            check = subprocess.run(
                [candidate.command[0], "-c", "import PySide6"],
                cwd=str(candidate.cwd),
                capture_output=True,
                text=True,
                timeout=timeout,
                creationflags=creationflags,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            candidate.problem = f"无法检查源码宿主的 Python 环境：{error}"
            return candidate
        if check.returncode != 0:
            candidate.problem = f"源码宿主的 Python 环境缺少 PySide6：{candidate.command[0]}"
    return candidate


def check_api_compatibility(
    plugin_requirement: str,
    host_api_version: str,
) -> tuple[bool, str]:
    requirement = (plugin_requirement or "").strip()
    if not requirement or requirement == "*":
        return True, ""
    if not host_api_version:
        return True, "宿主没有报告插件 API 版本，跳过兼容性检查"
    try:
        specifier = SpecifierSet(requirement)
        version = Version(host_api_version)
    except (InvalidSpecifier, InvalidVersion) as error:
        return (
            False,
            f"无法比较 API 版本（插件要求 {requirement!r}，宿主 {host_api_version!r}）：{error}",
        )
    if specifier.contains(version):
        return True, ""
    return (
        False,
        f"插件要求 API {requirement}，但宿主提供 API {host_api_version}",
    )


def _candidate_from_path(raw: Path, *, quiet: bool = False) -> HostCandidate | None:
    try:
        candidate = resolve_host_path(raw)
    except DevHostError as error:
        if quiet:
            return None
        raise
    return probe_host(candidate)


def _windows_installed_paths() -> list[Path]:
    if sys.platform != "win32":
        return []
    paths: list[Path] = []
    try:
        import winreg
    except ImportError:
        return paths

    roots = (
        (winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_LOCAL_MACHINE, r"Software\Microsoft\Windows\CurrentVersion\Uninstall"),
        (
            winreg.HKEY_LOCAL_MACHINE,
            r"Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall",
        ),
    )
    for hive, subkey in roots:
        try:
            key = winreg.OpenKey(hive, subkey)
        except OSError:
            continue
        with key:
            for index in range(winreg.QueryInfoKey(key)[0]):
                try:
                    child = winreg.OpenKey(key, winreg.EnumKey(key, index))
                except OSError:
                    continue
                with child:
                    display_name = _registry_value(winreg, child, "DisplayName")
                    if not display_name or "class widget" not in display_name.lower():
                        continue
                    install_location = _registry_value(winreg, child, "InstallLocation")
                    if install_location:
                        paths.append(Path(install_location))
                    display_icon = _registry_value(winreg, child, "DisplayIcon")
                    if display_icon:
                        icon_path = Path(display_icon.strip('"').split(",")[0])
                        if icon_path.suffix.lower() == ".exe":
                            paths.append(icon_path)
    return paths


def _registry_value(winreg_module: Any, key: Any, name: str) -> str:
    try:
        value, _ = winreg_module.QueryValueEx(key, name)
    except OSError:
        return ""
    return value if isinstance(value, str) else ""


def _auto_candidates(plugin_dir: Path) -> list[Path]:
    raw_paths: list[Path] = []

    source_roots: list[Path] = []
    search_roots = [plugin_dir.parent, plugin_dir.parent.parent, Path.cwd()]
    for root in search_roots:
        for name in ("Class-Widgets-2", "class-widgets-2"):
            candidate = root / name
            if candidate not in source_roots:
                source_roots.append(candidate)
            if candidate.is_dir():
                raw_paths.append(candidate)
                for dist_name in ("dist",):
                    dist_dir = candidate / dist_name
                    if dist_dir.is_dir():
                        raw_paths.extend(entry for entry in dist_dir.iterdir() if entry.is_dir())

    for command in ("ClassWidgets-2", "Class Widgets 2"):
        located = shutil.which(command)
        if located:
            raw_paths.append(Path(located))

    raw_paths.extend(_windows_installed_paths())

    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        raw_paths.append(Path(local_app_data) / "Programs" / "Class Widgets 2")
    for env_name in ("ProgramFiles", "ProgramFiles(x86)"):
        program_files = os.environ.get(env_name)
        if program_files:
            raw_paths.append(Path(program_files) / "Class Widgets 2")
    if sys.platform == "darwin":
        raw_paths.append(Path("/Applications/Class Widgets 2.app"))
        raw_paths.append(Path.home() / "Applications" / "Class Widgets 2.app")

    unique: list[Path] = []
    seen: set[str] = set()
    for path in raw_paths:
        try:
            key = str(path.expanduser().absolute()).lower()
        except OSError:
            continue
        if key not in seen:
            seen.add(key)
            unique.append(path)
    return unique


def environment_host_path() -> Path | None:
    for name in HOST_ENV_VARS:
        value = os.environ.get(name, "").strip()
        if value:
            return Path(value)
    return None


def saved_host_path() -> Path | None:
    try:
        config = load_user_config()
    except DevHostError:
        return None
    value = config.get("host_path")
    if isinstance(value, str) and value.strip():
        return Path(value)
    return None


def discover_auto_hosts(plugin_dir: Path) -> list[HostCandidate]:
    candidates: list[HostCandidate] = []
    seen: set[str] = set()
    for raw_path in _auto_candidates(plugin_dir):
        candidate = _candidate_from_path(raw_path, quiet=True)
        if candidate is None:
            continue
        key = str(candidate.path).lower()
        if key in seen:
            continue
        seen.add(key)
        candidates.append(candidate)
    return candidates


def select_host(
    plugin_dir: Path,
    *,
    app_path: Path | None = None,
    source_path: Path | None = None,
    project_config: ProjectConfig | None = None,
    interactive: bool = True,
    persist: bool = True,
) -> HostCandidate:
    if app_path is not None and source_path is not None:
        raise DevHostError("--app 和 --source 不能同时指定")

    explicit_path = app_path or source_path
    source = "命令行"
    if explicit_path is None:
        env_path = environment_host_path()
        if env_path is not None:
            explicit_path = env_path
            source = "环境变量"
    if (
        explicit_path is None
        and project_config is not None
        and project_config.host
        and project_config.host.lower() != "auto"
    ):
        raw = Path(project_config.host).expanduser()
        explicit_path = raw if raw.is_absolute() else plugin_dir / raw
        source = PROJECT_CONFIG_FILENAME

    if explicit_path is not None:
        candidate = probe_host(resolve_host_path(explicit_path))
        expected_kind = (
            "package" if app_path is not None else "source" if source_path is not None else None
        )
        if expected_kind is not None and candidate.kind != expected_kind:
            expected_flag = "--app" if expected_kind == "package" else "--source"
            raise DevHostError(
                f"{expected_flag} 指定的路径不是{('打包版' if expected_kind == 'package' else '源码宿主')}：{explicit_path}"
            )
        if not candidate.valid:
            raise DevHostError(f"{source} 指定的宿主不可用：{candidate.problem}")
        return candidate

    saved = saved_host_path()
    if saved is not None:
        try:
            candidate = probe_host(resolve_host_path(saved))
            if candidate.valid:
                return candidate
        except DevHostError:
            pass

    auto_candidates = discover_auto_hosts(plugin_dir)
    valid_candidates: list[HostCandidate] = []
    seen: set[str] = set()
    for candidate in auto_candidates:
        key = str(candidate.path).lower()
        if not candidate.valid or key in seen:
            continue
        seen.add(key)
        valid_candidates.append(candidate)

    if len(valid_candidates) == 1:
        selected = valid_candidates[0]
        if persist:
            _remember_host(selected)
        return selected

    if not valid_candidates:
        details = [
            f"  - {candidate.display()}: {candidate.problem or '不可用'}"
            for candidate in auto_candidates
        ]
        message = "未找到可用的 Class Widgets 2 宿主。"
        if details:
            message += "\n检测到但不可用：\n" + "\n".join(details)
        message += (
            "\n请使用 --app <exe> / --source <源码目录> 指定，或先运行 cw-plugin dev use <路径>。"
        )
        raise DevHostError(message)

    if not interactive or not sys.stdin.isatty():
        lines = [
            f"  {index + 1}) {candidate.display()}"
            for index, candidate in enumerate(valid_candidates)
        ]
        raise DevHostError("检测到多个可用宿主，请使用 --app/--source 指定：\n" + "\n".join(lines))

    click.echo("检测到多个 Class Widgets 2 宿主：")
    for index, candidate in enumerate(valid_candidates):
        click.echo(f"  {index + 1}) {candidate.display()}")
    choice = click.prompt(
        "请选择要使用的宿主（会记住选择）",
        type=click.IntRange(1, len(valid_candidates)),
        default=1,
    )
    selected = valid_candidates[choice - 1]
    if persist:
        _remember_host(selected)
    return selected


def _remember_host(candidate: HostCandidate) -> Path | None:
    try:
        config = load_user_config()
    except DevHostError:
        config = {}
    config["host_path"] = str(candidate.path)
    try:
        return save_user_config(config)
    except OSError as error:
        click.secho(f"警告：无法保存默认宿主：{error}", fg="yellow", err=True)
        return None


def remember_host_path(path: Path) -> tuple[HostCandidate, Path]:
    candidate = probe_host(resolve_host_path(path))
    if not candidate.valid:
        raise DevHostError(f"指定的宿主不可用：{candidate.problem}")
    saved = _remember_host(candidate)
    if saved is None:
        raise DevHostError("无法保存默认宿主配置")
    return candidate, saved
