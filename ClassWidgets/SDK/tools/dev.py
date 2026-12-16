"""Developer commands for running a plugin against a real Class Widgets 2 host."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import click

from ClassWidgets.SDK import __plugin_api_version__
from ClassWidgets.SDK import __version__ as sdk_version
from ClassWidgets.SDK.tools.dev_host import (
    PROJECT_CONFIG_FILENAME,
    DevHostError,
    HostCandidate,
    ProjectConfig,
    check_api_compatibility,
    discover_auto_hosts,
    load_project_config,
    load_user_config,
    project_default_work_dir,
    remember_host_path,
    save_user_config,
    select_host,
    user_config_path,
)
from ClassWidgets.SDK.tools.manifest import PluginManifestModel

_IGNORED_WATCH_PARTS = {
    ".git",
    "__pycache__",
    ".venv",
    "venv",
    ".cwdev",
    "libs",
    "dist",
    "build",
    ".idea",
    ".vscode",
    ".pytest_cache",
}


def _load_plugin(plugin_dir: Path) -> tuple[Path, PluginManifestModel]:
    plugin_root = plugin_dir.expanduser().resolve()
    manifest_path = plugin_root / "cwplugin.json"
    if not manifest_path.is_file():
        raise DevHostError(f"未找到插件清单：{manifest_path}")
    try:
        manifest = PluginManifestModel.load(manifest_path)
    except Exception as error:
        raise DevHostError(f"插件清单无效：{error}") from error
    entry = plugin_root / manifest.entry
    if not entry.is_file():
        raise DevHostError(f"插件入口文件不存在：{entry}")
    return plugin_root, manifest


def _resolve_work_dir(
    plugin_dir: Path,
    project: ProjectConfig,
    cli_work_dir: Path | None,
    cli_shared_data: bool | None,
) -> Path | None:
    if cli_work_dir is not None:
        candidate = cli_work_dir.expanduser()
        return candidate if candidate.is_absolute() else (Path.cwd() / candidate)
    shared_data = project.shared_data if cli_shared_data is None else cli_shared_data
    if shared_data:
        return None
    if project.work_dir is not None:
        return project.work_dir
    return project_default_work_dir(plugin_dir)


def _resolve_watch(
    plugin_dir: Path, project: ProjectConfig, watch_flag: bool | None
) -> tuple[bool, list[Path]]:
    if watch_flag is not None:
        enabled = watch_flag
    elif isinstance(project.watch, bool):
        enabled = project.watch
    else:
        enabled = bool(project.watch)

    if isinstance(project.watch, list) and project.watch:
        paths = [path.expanduser().absolute() for path in project.watch]
    else:
        paths = [plugin_dir]
    return enabled, paths


def _build_command(
    candidate: HostCandidate,
    plugin_dir: Path,
    work_dir: Path | None,
    pass_args: list[str],
) -> list[str]:
    command = [
        *candidate.command,
        "--plugin-dir",
        str(plugin_dir),
        "--dev-console",
    ]
    if work_dir is not None:
        command.extend(["--work-dir", str(work_dir)])
    command.extend(pass_args)
    return command


def _snapshot_file(path: Path, snapshot: dict[str, tuple[int, int]]) -> None:
    if path.name.endswith((".pyc", ".pyo")):
        return
    try:
        stat = path.stat()
    except OSError:
        return
    snapshot[str(path)] = (stat.st_mtime_ns, stat.st_size)


def _snapshot_directory(root: Path, snapshot: dict[str, tuple[int, int]]) -> None:
    for current, directories, files in os.walk(root):
        directories[:] = [name for name in directories if name not in _IGNORED_WATCH_PARTS]
        for name in files:
            _snapshot_file(Path(current) / name, snapshot)


def _has_glob_magic(pattern: str) -> bool:
    return any(char in pattern for char in "*?[")


def _split_glob_pattern(pattern: Path) -> tuple[Path, str]:
    text = str(pattern)
    magic_index = min(
        (text.find(char) for char in "*?[" if char in text),
        default=len(text),
    )
    prefix = text[:magic_index]
    base_text = prefix if prefix.endswith(("/", "\\")) else str(Path(prefix).parent)
    base = Path(base_text) if base_text else Path()
    relative_pattern = text[len(base_text) :].lstrip("/\\")
    return base, relative_pattern


def _snapshot_watch_paths(paths: list[Path]) -> dict[str, tuple[int, int]]:
    snapshot: dict[str, tuple[int, int]] = {}
    for root in paths:
        pattern = str(root)
        if _has_glob_magic(pattern):
            base, relative_pattern = _split_glob_pattern(root)
            for path in base.glob(relative_pattern):
                try:
                    relative = path.relative_to(base)
                except ValueError:
                    relative = path
                if any(part in _IGNORED_WATCH_PARTS for part in relative.parts):
                    continue
                if path.is_file():
                    _snapshot_file(path, snapshot)
                elif path.is_dir():
                    _snapshot_directory(path, snapshot)
            continue

        if root.is_file():
            _snapshot_file(root, snapshot)
            continue
        if not root.is_dir():
            continue
        _snapshot_directory(root, snapshot)
    return snapshot


def _stop_process(process: subprocess.Popen[bytes]) -> None:
    if process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)


def _clear_console() -> None:
    if sys.stdout is None or not sys.stdout.isatty():
        return
    if sys.platform == "win32":
        # 确保 Windows 控制台开启 ANSI 转义解析（ConPTY / 经典控制台通用）
        os.system("")
    # \x1b[3J 清滚动历史，\x1b[2J 清当前屏，\x1b[H 光标归位
    sys.stdout.write("\x1b[3J\x1b[2J\x1b[H")
    sys.stdout.flush()

def _run_once(
    command: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    watch: bool,
    watch_paths: list[Path],
    header_lines: list[str],
) -> int:
    click.secho("启动宿主：", fg="cyan", bold=True)
    click.echo("  " + subprocess.list2cmdline(command))
    click.echo(f"  工作目录：{cwd}")
    click.echo("")

    process = subprocess.Popen(command, cwd=str(cwd), env=env)
    try:
        if not watch:
            return process.wait()

        snapshot = _snapshot_watch_paths(watch_paths)
        while True:
            return_code = process.poll()
            if return_code is not None:
                return return_code
            time.sleep(0.5)
            current = _snapshot_watch_paths(watch_paths)
            if current == snapshot:
                continue
            _stop_process(process)
            _clear_console()
            for line in header_lines:
                click.echo(line)
            click.secho("检测到插件文件变化，正在重启宿主…", fg="yellow")
            click.echo("")
            snapshot = current
            process = subprocess.Popen(command, cwd=str(cwd), env=env)
    except KeyboardInterrupt:
        click.echo("")
        click.secho("正在停止宿主…", fg="yellow")
        _stop_process(process)
        return 130


def _print_host_line(candidate: HostCandidate) -> None:
    click.echo(f"宿主：{candidate.display()}")


@click.group()
def dev() -> None:
    """开发插件：查找宿主、运行插件并实时查看日志。"""


@dev.command("run")
@click.argument(
    "plugin_dir",
    type=click.Path(exists=True, file_okay=False, path_type=Path),
    default=Path(),
)
@click.option("--app", "app_path", type=click.Path(path_type=Path), help="打包版 exe 或安装目录")
@click.option(
    "--source", "source_path", type=click.Path(path_type=Path), help="源码仓库目录或 src/app.py"
)
@click.option("--work-dir", type=click.Path(path_type=Path), help="开发数据目录（不污染正式配置）")
@click.option("--shared-data/--isolated", default=None, help="共用正式数据目录（关闭默认隔离）")
@click.option("--watch/--no-watch", default=None, help="插件文件变化时自动重启宿主")
@click.option("--pass-arg", "cli_pass_args", multiple=True, help="额外传给主程序的参数")
@click.option(
    "--ignore-api-compatibility",
    is_flag=True,
    help="即使 API 版本不匹配也继续启动",
)
def dev_run(
    plugin_dir: Path,
    *,
    app_path: Path | None,
    source_path: Path | None,
    work_dir: Path | None,
    shared_data: bool | None,
    watch: bool | None,
    cli_pass_args: tuple[str, ...],
    ignore_api_compatibility: bool,
) -> None:
    """启动 Class Widgets 2 并加载当前开发目录中的插件。"""
    try:
        plugin_root, manifest = _load_plugin(plugin_dir)
        project = load_project_config(plugin_root)
        if work_dir is not None and shared_data is True:
            raise DevHostError("--work-dir 和 --shared-data 不能同时使用")
        candidate = select_host(
            plugin_root,
            app_path=app_path,
            source_path=source_path,
            project_config=project,
        )
        compatible, compatibility_message = check_api_compatibility(
            manifest.api_version, candidate.api_version
        )
        if not compatible and not ignore_api_compatibility:
            raise DevHostError(
                compatibility_message
                + "\n可更新插件清单中的 api_version，或使用 --ignore-api-compatibility 强制运行。"
            )
        if compatibility_message and compatible:
            click.secho(f"提示：{compatibility_message}", fg="yellow")

        resolved_work_dir = _resolve_work_dir(plugin_root, project, work_dir, shared_data)
        watch_enabled, watch_paths = _resolve_watch(plugin_root, project, watch)
        pass_args = [*project.pass_args, *cli_pass_args]
        command = _build_command(
            candidate,
            plugin_root,
            resolved_work_dir,
            pass_args,
        )
        env = os.environ.copy()
        env.update(project.env)
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"

        header_lines = [
            f"宿主：{candidate.display()}",
            f"插件：{manifest.name} ({manifest.id}) v{manifest.version}",
            (
                f"API：插件 {manifest.api_version} | 宿主 {candidate.api_version}"
                f" | SDK {sdk_version} (Plugin API {__plugin_api_version__})"
            ),
            f"源码目录：{plugin_root}",
            (
                "开发数据：共用正式数据目录"
                if resolved_work_dir is None
                else f"开发数据：{resolved_work_dir}"
            ),
        ]
        if watch_enabled:
            header_lines.append("监听：开启")
        for line in header_lines:
            click.echo(line)
        click.echo("")
        exit_code = _run_once(
            command,
            cwd=candidate.cwd,
            env=env,
            watch=watch_enabled,
            watch_paths=watch_paths,
            header_lines=header_lines,
        )
    except DevHostError as error:
        raise click.ClickException(str(error)) from error

    if exit_code != 0:
        raise click.exceptions.Exit(exit_code)


@dev.command("use")
@click.argument("host", required=False)
@click.option("--list", "list_only", is_flag=True, help="列出自动探测到的可用宿主")
@click.option("--reset", is_flag=True, help="清除已保存的默认宿主")
def dev_use(host: str | None, list_only: bool, reset: bool) -> None:
    """切换默认宿主，可传路径或 doctor 扫描结果里的编号。"""
    if reset:
        try:
            config = load_user_config()
        except DevHostError as error:
            raise click.ClickException(str(error)) from error
        config.pop("host_path", None)
        path = save_user_config(config)
        click.secho(f"已清除默认宿主（{path}）", fg="green")
        return

    if list_only or host is None or host.isdigit():
        click.echo("正在探测可用宿主…")
        candidates = [item for item in discover_auto_hosts(Path.cwd()) if item.valid]
        if not candidates:
            raise click.ClickException(
                "未探测到可用宿主，请使用 cw-plugin dev use <路径> 手动指定。"
            )
        for index, candidate in enumerate(candidates, start=1):
            click.echo(f"  {index}) {candidate.display()}")
        try:
            saved = load_user_config().get("host_path")
        except DevHostError:
            saved = None
        if saved:
            click.echo(f"当前默认宿主：{saved}")
        if list_only:
            return
        if host is None:
            if not sys.stdin.isatty():
                raise click.ClickException(
                    "非交互环境请使用 cw-plugin dev use <路径|编号> 指定宿主。"
                )
            selection = click.prompt(
                "选择宿主编号",
                type=click.IntRange(1, len(candidates)),
                default=1,
            )
        else:
            selection = int(host)
            if not 1 <= selection <= len(candidates):
                raise click.ClickException(
                    f"宿主编号超出范围：{selection}（可用 1-{len(candidates)}）"
                )
        host = str(candidates[selection - 1].path)

    try:
        candidate, config_path = remember_host_path(Path(host).expanduser())
    except DevHostError as error:
        raise click.ClickException(str(error)) from error
    click.secho(f"已保存默认宿主：{candidate.display()}", fg="green")
    click.echo(f"配置文件：{config_path}")


dev.add_command(dev_use, name="switch")


@dev.command("doctor")
@click.argument(
    "plugin_dir",
    type=click.Path(exists=True, file_okay=False, path_type=Path),
    default=Path(),
)
def dev_doctor(plugin_dir: Path) -> None:
    """检查插件清单、配置、宿主探测和 API 兼容性。"""
    try:
        plugin_root = plugin_dir.expanduser().absolute()
        manifest: PluginManifestModel | None = None
        try:
            _, manifest = _load_plugin(plugin_root)
            click.secho(
                f"[OK] 插件清单：{manifest.name} ({manifest.id}) v{manifest.version}", fg="green"
            )
            click.echo(f"[INFO] SDK {sdk_version} | Plugin API {__plugin_api_version__}")
        except DevHostError as error:
            click.secho(f"[FAIL] {error}", fg="red")

        try:
            project = load_project_config(plugin_root)
            if project.source_path:
                click.secho(f"[OK] 项目配置：{project.source_path}", fg="green")
            else:
                click.echo(f"[INFO] 未找到 {PROJECT_CONFIG_FILENAME}，使用默认配置")
        except DevHostError as error:
            project = ProjectConfig()
            click.secho(f"[FAIL] {error}", fg="red")

        click.echo(f"[INFO] 用户配置：{user_config_path()}")
        try:
            saved = load_user_config().get("host_path")
        except DevHostError as error:
            saved = None
            click.secho(f"[FAIL] {error}", fg="red")
        if saved:
            click.echo(f"[INFO] 已保存宿主：{saved}")

        click.echo("正在探测宿主…")
        candidates = discover_auto_hosts(plugin_root)
        if not candidates:
            click.secho("[INFO] 自动探测未发现宿主候选", fg="yellow")
        valid_index = 0
        for candidate in candidates:
            if candidate.valid:
                valid_index += 1
                click.secho(f"[OK] {valid_index}) {candidate.display()}", fg="green")
                if manifest is not None:
                    compatible, message = check_api_compatibility(
                        manifest.api_version, candidate.api_version
                    )
                    if compatible:
                        click.secho("     API 兼容性：通过", fg="green")
                    else:
                        click.secho(f"     API 兼容性：失败 - {message}", fg="red")
            else:
                click.secho(f"[FAIL] {candidate.display()}: {candidate.problem}", fg="red")
        if valid_index > 1:
            click.echo("使用 cw-plugin dev use <编号> 或 cw-plugin dev switch <编号> 切换默认宿主")

        try:
            selected = select_host(
                plugin_root, project_config=project, interactive=False, persist=False
            )
            _print_host_line(selected)
        except DevHostError as error:
            click.secho(f"[INFO] 当前无法自动选定宿主：{error}", fg="yellow")
    except DevHostError as error:
        raise click.ClickException(str(error)) from error


@click.group()
def cli() -> None:
    """Class Widgets 2 plugin developer tools."""


cli.add_command(dev)


if __name__ == "__main__":
    _arguments = sys.argv[1:]
    if _arguments[:2] != ["dev", "run"]:
        _arguments = ["dev", "run", *_arguments]
    cli(_arguments)
    # while True:
    #     cli(input("> ").split())
