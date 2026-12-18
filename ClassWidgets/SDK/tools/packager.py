"""
Plugin Packager Tool
Class Widgets SDK 插件打包工具
"""
import sys
import shutil
import zipfile
import subprocess
import tempfile
import json
from pathlib import Path
from typing import List, Optional, Dict, Any
import click
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

from ClassWidgets.SDK import __plugin_api_version__, __version__ as sdk_version
from ClassWidgets.SDK.tools.host_releases import fetch_host_runtime_policy
from ClassWidgets.SDK.tools.host_runtime import (
    DEFAULT_HOST_RELEASES_REPO,
    HOST_MANIFEST_ENV,
    HOST_RELEASES_REPO_ENV,
    HostRuntimeError,
    HostRuntimeManifest,
    resolve_explicit_manifest_path,
)


def tr(en: str, cn: str) -> str:
    """Return bilingual text string."""
    return f"{en} ({cn})"

def print_step(msg: str):
    """Prints a step with a styled bullet point."""
    click.echo(click.style("  ➜ ", fg="green", bold=True) + msg)

def print_info(key: str, value: str):
    """Prints a key-value pair nicely."""
    click.echo(f"    {click.style(key, fg='cyan', dim=True):<20} {value}")


class _PipCommandError(RuntimeError):
    """A pip invocation that exited non-zero, with its captured diagnostics."""

    def __init__(self, message: str, details: str = ""):
        super().__init__(message)
        self.details = details


class PluginPackager:
    """
    Handles the build and packaging process of a plugin.
    """

    # 默认忽略的文件模式
    DEFAULT_IGNORE_PATTERNS = {
        '__pycache__', '*.pyc', '*.pyo', '*.pyd',
        '.DS_Store', 'Thumbs.db', 'desktop.ini',
        '.git', '.gitignore', '.gitattributes',
        '.venv', 'venv', 'env', '.idea', '.vscode',
        '*.cwplugin', '*.zip',  # 防止递归打包
        'dist', 'build', '*.egg-info',
        'cwplugin.local.json'   # 本地开发配置
    }

    def __init__(
        self,
        source_dir: Path,
        host_manifest: Optional[Path] = None,
        use_host_dedup: bool = True,
        host_releases_repo: str = DEFAULT_HOST_RELEASES_REPO,
    ):
        self.source_dir = source_dir.resolve()
        self.build_dir: Optional[Path] = None # 临时构建目录
        self.manifest_data: Dict[str, Any] = {}
        self.host_manifest_path = Path(host_manifest) if host_manifest is not None else None
        self.use_host_dedup = use_host_dedup
        self.host_releases_repo = host_releases_repo
        self.host_runtime: Optional[HostRuntimeManifest] = None

    def pack(self, output_path: Optional[Path] = None, file_format: str = 'cwplugin') -> Path:
        """Execute the packaging pipeline."""

        # 1. Validation / 验证
        print_step(tr("Validating plugin...", "验证插件..."))
        self._validate_source()

        plugin_id = self.manifest_data.get('id', 'unknown_plugin')
        # version = self.manifest_data.get('version', '1.0.0')

        # 确定输出路径和后缀
        if not output_path:
            # 根据格式设置后缀
            suffix = f".{file_format.lower().lstrip('.')}"
            # output_name = f"{plugin_id}_{version}{suffix}"
            output_name = f"{plugin_id}{suffix}"
            output_path = self.source_dir / output_name

        output_path = Path(output_path).resolve()

        # 2. Build Environment Setup / 构建环境设置
        with tempfile.TemporaryDirectory(prefix=f"cw_build_{plugin_id}_") as temp_dir_str:
            self.build_dir = Path(temp_dir_str)

            # 3. Copy Source / 复制源码
            self._copy_source_to_build()

            # 4. Install Dependencies / 安装依赖
            self._install_dependencies()

            # 5. Create Archive / 创建压缩包
            print_step(tr(f"Archiving to {output_path.name}...", "正在打包..."))
            self._create_zip(output_path)

        return output_path

    def _validate_source(self):
        """Check if the source directory is a valid plugin."""
        manifest_path = self.source_dir / "cwplugin.json"
        if not manifest_path.exists():
            raise FileNotFoundError(tr("cwplugin.json not found", "未找到 cwplugin.json"))

        try:
            with open(manifest_path, 'r', encoding='utf-8') as f:
                self.manifest_data = json.load(f)
        except json.JSONDecodeError:
            raise ValueError(tr("Invalid JSON in cwplugin.json", "cwplugin.json 格式错误"))

        # 检查关键字段
        required_fields = ['id', 'name', 'version', 'entry']
        for field in required_fields:
            if field not in self.manifest_data:
                raise ValueError(tr(f"Missing '{field}' in manifest", f"清单缺少 '{field}'"))

        # 检查入口文件
        entry_file = self.source_dir / self.manifest_data['entry']
        if not entry_file.exists():
            raise FileNotFoundError(tr(f"Entry file '{entry_file.name}' missing", f"入口文件 '{entry_file.name}' 不存在"))

        # 检查 Icon (可选但推荐)
        icon_file = self.manifest_data.get('icon')
        if icon_file and not (self.source_dir / icon_file).exists():
             click.secho(f"    ⚠️  {tr('Icon not found', '未找到图标')}: {icon_file}", fg='yellow')

    def _copy_source_to_build(self):
        """Copy files to temp build dir, respecting ignore patterns."""
        print_step(tr("Copying source files...", "复制源文件..."))

        def _ignore_filter(src, names):
            # 简单的 glob 匹配
            ignored = set()
            for name in names:
                for pattern in self.DEFAULT_IGNORE_PATTERNS:
                    # 使用 fnmatch 风格匹配
                    import fnmatch
                    if fnmatch.fnmatch(name, pattern):
                        ignored.add(name)
                        break
            return ignored

        shutil.copytree(
            self.source_dir,
            self.build_dir,
            ignore=_ignore_filter,
            dirs_exist_ok=True
        )

    def _resolve_dependencies(self) -> List[str]:
        """Extract dependencies from pyproject.toml or requirements.txt."""
        deps = []

        # 1. Try pyproject.toml (Standard)
        toml_path = self.source_dir / "pyproject.toml"
        if toml_path.exists():
            try:
                if sys.version_info >= (3, 11):
                    import tomllib
                    with open(toml_path, 'rb') as f:
                        data = tomllib.load(f)
                else:
                    try:
                        import tomli
                        with open(toml_path, 'rb') as f:
                            data = tomli.load(f)
                    except ImportError:
                        click.secho("    ⚠️  Python < 3.11 needs 'tomli' to parse pyproject.toml", fg='yellow')
                        data = {}

                deps = data.get('project', {}).get('dependencies', [])
                if deps:
                    print_info(tr("Source", "来源"), "pyproject.toml")
            except Exception as e:
                click.secho(f"    ⚠️  Failed to parse pyproject.toml: {e}", fg='yellow')

        # 2. Try requirements.txt (Legacy/Fallback)
        if not deps:
            req_path = self.source_dir / "requirements.txt"
            if req_path.exists():
                with open(req_path, 'r', encoding='utf-8') as f:
                    deps = [line.strip() for line in f if line.strip() and not line.startswith('#')]
                if deps:
                    print_info(tr("Source", "来源"), "requirements.txt")

        return deps

    def _install_dependencies(self):
        """Install dependencies into build_dir/libs, deduplicating against the host."""
        deps = self._resolve_dependencies()
        if not deps:
            print_step(tr("No dependencies to install.", "无须安装依赖。"))
            return

        print_step(tr(f"Installing {len(deps)} dep(s)...", f"正在安装 {len(deps)} 个依赖..."))

        # 目标目录名 libs
        lib_dir = self.build_dir / "libs"
        lib_dir.mkdir(exist_ok=True)

        host_runtime = self._resolve_host_runtime()
        applied = False

        try:
            if host_runtime is not None:
                print_info(
                    tr("Host runtime", "宿主运行时"),
                    f"{host_runtime.host_version} ({host_runtime.source or host_runtime.path})",
                )
                applied = self._install_against_host_runtime(deps, lib_dir, host_runtime)
                if not applied:
                    click.secho(
                        "    ↪  "
                        + tr(
                            "Continuing with normal full dependency bundling; packaging will not be interrupted.",
                            "将按普通方式完整打包依赖，打包不会中断。",
                        ),
                        fg="yellow",
                    )
            if host_runtime is None or not applied:
                # No usable host manifest: bundle the complete closure.
                self._install_full_dependencies(deps, lib_dir)

            self._clean_libs_dir(lib_dir)

            installed_pkgs = len(list(lib_dir.glob("*.dist-info")))
            print_info(tr("Bundled", "已打入包内"), f"{installed_pkgs} packages")

        except Exception as e:
            raise RuntimeError(f"Dependency install error: {e}")

    @staticmethod
    def _warn_host_fallback(reason: Optional[str] = None) -> None:
        """Log why host deduplication is being skipped."""

        click.secho(
            "    ⚠️  "
            + tr(
                "Host dependency deduplication skipped; continuing with full dependency bundling.",
                "已跳过宿主依赖去重，将继续完整打包所有依赖。",
            ),
            fg="yellow",
        )
        if reason:
            click.secho(f"       {tr('Reason', '原因')}: {reason}", fg="yellow")

    def _resolve_host_runtime(self) -> Optional[HostRuntimeManifest]:
        """Build the host policy from four releases, or warn and return None."""

        if not self.use_host_dedup:
            return None
        if self.host_runtime is not None:
            return self.host_runtime

        try:
            explicit_path = resolve_explicit_manifest_path(self.host_manifest_path)
            if explicit_path is not None:
                manifest = HostRuntimeManifest.load(explicit_path)
                manifest.check_current_interpreter()
            else:
                manifest, warnings = fetch_host_runtime_policy(self.host_releases_repo)
                for warning in warnings:
                    click.secho("    ⚠️  " + warning, fg="yellow")
        except (HostRuntimeError, OSError) as error:
            self._warn_host_fallback(str(error))
            return None

        self.host_runtime = manifest
        return manifest

    def _run_pip(
        self,
        command: List[str],
        failure_title: str,
        *,
        report_failure: bool = True,
    ) -> subprocess.CompletedProcess:
        """Run pip and surface its diagnostics on failure."""

        try:
            result = subprocess.run(
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                errors="replace",
                check=False,
            )
        except OSError as error:
            raise RuntimeError(f"Could not start pip: {error}") from error

        if result.returncode != 0:
            details = (result.stderr or result.stdout or "").strip()
            if report_failure:
                click.secho(f"\n❌ {failure_title}", fg="red")
                click.echo(details)
            raise _PipCommandError(failure_title, details)
        return result

    def _install_full_dependencies(self, deps: List[str], lib_dir: Path) -> None:
        """Bundle the complete dependency closure."""

        cmd = [
            sys.executable, "-m", "pip", "install",
            *deps,
            "--target", str(lib_dir),
            "--no-python-version-warning",
            "--disable-pip-version-check",
            "--upgrade",
        ]
        self._run_pip(cmd, "Dependency installation failed")

    def _install_against_host_runtime(
        self,
        deps: List[str],
        lib_dir: Path,
        host_runtime: HostRuntimeManifest,
    ) -> bool:
        """Resolve/filter using the host manifest; return False on fallback."""

        with tempfile.TemporaryDirectory(prefix="cw_resolve_") as resolve_dir_str:
            resolve_dir = Path(resolve_dir_str)
            constraints_path = resolve_dir / "host-constraints.txt"
            report_path = resolve_dir / "resolved.json"
            constraints_path.write_text(
                "\n".join(host_runtime.constraint_lines()) + "\n",
                encoding="utf-8",
            )

            resolve_cmd = [
                sys.executable, "-m", "pip", "install",
                *deps,
                "--dry-run",
                "--ignore-installed",
                "--target", str(lib_dir),
                "--constraint", str(constraints_path),
                "--report", str(report_path),
                "--no-python-version-warning",
                "--disable-pip-version-check",
            ]
            print_step(
                tr(
                    "Resolving dependency closure against the host runtime...",
                    "正在按宿主运行时解析完整依赖闭包...",
                )
            )
            try:
                self._run_pip(
                    resolve_cmd,
                    f"Dependency resolution against host runtime {host_runtime.host_version} failed",
                    report_failure=False,
                )
                report = json.loads(report_path.read_text(encoding="utf-8"))
                pins, skipped = self._filter_resolved_packages(report, host_runtime)
            except (HostRuntimeError, RuntimeError, OSError, json.JSONDecodeError) as error:
                reason = str(error)
                if isinstance(error, _PipCommandError):
                    error_lines = [
                        line.strip()
                        for line in error.details.splitlines()
                        if line.strip().startswith("ERROR:")
                    ]
                    if error_lines:
                        reason = f"{reason}: {' | '.join(error_lines[:3])}"
                self._warn_host_fallback(reason)
                return False

            if skipped:
                print_info(
                    tr("Provided by host", "宿主已提供"),
                    f"{len(skipped)} skipped",
                )
                click.echo("      " + ", ".join(skipped))

            if not pins:
                print_step(
                    tr(
                        "All dependencies are provided by the host; nothing to bundle.",
                        "所有依赖均由宿主提供，无须打入插件包。",
                    )
                )
                return True

            print_step(
                tr(
                    f"Installing {len(pins)} host-unique package(s)...",
                    f"正在安装宿主未提供的 {len(pins)} 个依赖...",
                )
            )
            install_cmd = [
                sys.executable, "-m", "pip", "install",
                *pins,
                "--target", str(lib_dir),
                # Install the already-resolved pins without resolving again.
                "--no-deps",
                "--no-python-version-warning",
                "--disable-pip-version-check",
                "--upgrade",
            ]
            self._run_pip(install_cmd, "Dependency installation failed")
            return True

    @staticmethod
    def _filter_resolved_packages(
        report: Dict[str, Any],
        host_runtime: HostRuntimeManifest,
    ) -> tuple[List[str], List[str]]:
        """Split a pip resolution report into pins to bundle and host packages."""

        install = report.get("install")
        if not isinstance(install, list):
            raise RuntimeError("pip resolution report is missing the install list")

        pins: List[str] = []
        skipped: set[str] = set()
        for item in install:
            if not isinstance(item, dict):
                raise RuntimeError("pip resolution report contains an invalid entry")
            metadata = item.get("metadata")
            if not isinstance(metadata, dict):
                raise RuntimeError("pip resolution report entry is missing metadata")
            raw_name = metadata.get("name")
            raw_version = metadata.get("version")
            if not isinstance(raw_name, str) or not isinstance(raw_version, str):
                raise RuntimeError("pip resolution report entry is missing name/version")

            name = canonicalize_name(raw_name)
            try:
                version = Version(raw_version)
            except InvalidVersion as error:
                raise RuntimeError(f"Invalid resolved version for {raw_name}: {raw_version!r}") from error

            host_version = host_runtime.provides.get(name)
            if host_version is not None:
                if version != Version(host_version):
                    raise HostRuntimeError(
                        f"依赖解析版本与宿主运行时清单不一致 / resolved version does not match "
                        f"host runtime: {raw_name}: resolved={version}, host={host_version}"
                    )
                skipped.add(name)
                continue

            pins.append(f"{name}=={version}")

        return pins, sorted(skipped)

    def _clean_libs_dir(self, lib_dir: Path):
        """Remove unnecessary files from installed libs to save space."""
        for item in lib_dir.rglob('*'):
            if item.suffix in ['.pyc', '.pyo']:
                item.unlink()

    def _create_zip(self, output_path: Path):
        """Zip the build directory."""
        all_files = list(self.build_dir.rglob('*'))
        files_to_zip = [f for f in all_files if f.is_file()]

        with zipfile.ZipFile(output_path, 'w', zipfile.ZIP_DEFLATED) as zipf:
            with click.progressbar(files_to_zip, label="    Compressing") as bar:
                for file_path in bar:
                    arcname = file_path.relative_to(self.build_dir)
                    zipf.write(file_path, arcname)


# --- CLI ---

@click.command()
@click.argument('plugin_dir', required=False)
@click.option('-o', '--output', help='Output file path / 输出路径')
@click.option('-f', '--format', 'file_format', type=click.Choice(['cwplugin', 'zip'], case_sensitive=False), default='cwplugin', help=tr('Output format (cwplugin or zip)', '输出格式 (cwplugin 或 zip)'))
@click.option(
    '--host-manifest',
    type=click.Path(dir_okay=False, path_type=Path),
    envvar=HOST_MANIFEST_ENV,
    default=None,
    help=tr(
        'Single manual manifest (overrides automatic release intersection)',
        '手动指定单份依赖清单（覆盖自动版本交集）',
    ),
)
@click.option(
    '--host-releases-repo',
    envvar=HOST_RELEASES_REPO_ENV,
    default=DEFAULT_HOST_RELEASES_REPO,
    show_default=True,
    help=tr('Host GitHub repository used to fetch release manifests', '用于获取宿主发布清单的 GitHub 仓库'),
)
@click.option(
    '--no-host-dedup',
    is_flag=True,
    default=False,
    help=tr(
        'Disable automatic host dependency filtering',
        '禁用宿主依赖自动去重，完整打包所有依赖',
    ),
)
def pack_plugin(
    plugin_dir: Optional[str],
    output: Optional[str],
    file_format: str,
    host_manifest: Optional[Path],
    host_releases_repo: str,
    no_host_dedup: bool,
):
    """
    Package a plugin for distribution.
    打包插件以供分发。
    """
    click.clear()
    click.secho("Class Widgets Plugin Packager", fg='green', bold=True)
    click.secho(f"SDK {sdk_version} | Plugin API {__plugin_api_version__}", fg='cyan')
    click.secho("-" * 30, dim=True)

    # 1. Determine Source
    if not plugin_dir:
        plugin_dir = "."

    source_path = Path(plugin_dir).resolve()
    click.echo(tr("Source Directory", "源目录") + f": {click.style(str(source_path), fg='cyan')}")
    print_info(tr("Output Format", "输出格式"), file_format) # 显示选择的格式

    # 2. Confirm
    if not (source_path / "cwplugin.json").exists():
        click.secho(f"\n❌ {tr('cwplugin.json not found!', '未找到 cwplugin.json！')}", fg='red')
        click.echo(tr("Run this command in a plugin directory.", "请在插件目录下运行此命令。"))
        sys.exit(1)

    # 3. Execute
    try:
        packager = PluginPackager(
            source_path,
            host_manifest=host_manifest,
            use_host_dedup=not no_host_dedup,
            host_releases_repo=host_releases_repo,
        )
        # 传入 format 参数
        output_path = packager.pack(output_path=output, file_format=file_format)

        # 4. Success
        size_mb = output_path.stat().st_size / (1024 * 1024)
        click.echo("")
        click.secho(tr("Done!", "打包完成！"), fg='green', bold=True)
        print_info(tr("File", "文件"), str(output_path))
        print_info(tr("Size", "大小"), f"{size_mb:.2f} MB")

    except Exception as e:
        click.secho(f"\n❌ {tr('Packaging Failed', '打包失败')}: {e}", fg='red')
        sys.exit(1)

if __name__ == "__main__":
    pack_plugin()
