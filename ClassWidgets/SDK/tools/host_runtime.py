"""Read and validate the host application's plugin-runtime manifest."""

from __future__ import annotations

import json
import os
import platform
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Optional

from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version


MANIFEST_FILENAME = "plugin-runtime.json"
MANIFEST_KIND = "class-widgets-2-plugin-runtime"
MANIFEST_SCHEMA = 1
HOST_MANIFEST_ENV = "CW_HOST_MANIFEST"


class HostRuntimeError(RuntimeError):
    """Raised when a host runtime manifest is invalid or cannot be used."""


def _normalize_machine(value: str) -> str:
    normalized = value.strip().lower()
    return {
        "amd64": "x86_64",
        "x64": "x86_64",
        "i386": "x86",
        "i686": "x86",
        "aarch64": "arm64",
    }.get(normalized, normalized)


@dataclass(frozen=True)
class HostRuntimeManifest:
    """The host-owned runtime distributions and their versions."""

    path: Path
    host_version: str
    plugin_api_version: str
    python: Mapping[str, str]
    provides: Mapping[str, str]

    @classmethod
    def load(cls, path: Path) -> "HostRuntimeManifest":
        manifest_path = Path(path).expanduser().resolve()
        try:
            raw = json.loads(manifest_path.read_text(encoding="utf-8"))
        except OSError as error:
            raise HostRuntimeError(f"无法读取宿主运行时清单 / cannot read host manifest: {error}") from error
        except json.JSONDecodeError as error:
            raise HostRuntimeError(
                f"宿主运行时清单不是有效 JSON / invalid host manifest JSON: {manifest_path} ({error})"
            ) from error

        if not isinstance(raw, dict):
            raise HostRuntimeError("宿主运行时清单顶层必须是对象 / host manifest must be an object")
        if raw.get("schema") != MANIFEST_SCHEMA:
            raise HostRuntimeError(
                f"不支持的宿主运行时清单版本 / unsupported host manifest schema: {raw.get('schema')!r}"
            )
        if raw.get("kind") != MANIFEST_KIND:
            raise HostRuntimeError(
                f"宿主运行时清单 kind 不匹配 / unexpected host manifest kind: {raw.get('kind')!r}"
            )

        host_version = raw.get("host_version")
        plugin_api_version = raw.get("plugin_api_version")
        if not isinstance(host_version, str) or not host_version.strip():
            raise HostRuntimeError("宿主运行时清单缺少 host_version / missing host_version")
        if not isinstance(plugin_api_version, str) or not plugin_api_version.strip():
            raise HostRuntimeError(
                "宿主运行时清单缺少 plugin_api_version / missing plugin_api_version"
            )

        python = raw.get("python")
        required_python_fields = ("implementation", "version", "platform", "machine")
        if not isinstance(python, dict) or any(
            not isinstance(python.get(field), str) or not python[field].strip()
            for field in required_python_fields
        ):
            raise HostRuntimeError(
                "宿主运行时清单的 python 字段不完整 / host manifest python metadata is incomplete"
            )

        raw_provides = raw.get("provides")
        if not isinstance(raw_provides, dict):
            raise HostRuntimeError("宿主运行时清单缺少 provides / missing provides mapping")

        provides: dict[str, str] = {}
        for raw_name, entry in raw_provides.items():
            if not isinstance(raw_name, str) or not isinstance(entry, dict):
                raise HostRuntimeError("宿主运行时清单 provides 条目格式错误 / invalid provides entry")
            version = entry.get("version")
            if not isinstance(version, str) or not version.strip():
                raise HostRuntimeError(
                    f"宿主运行时清单缺少版本 / missing version for {raw_name}"
                )
            try:
                Version(version)
            except InvalidVersion as error:
                raise HostRuntimeError(
                    f"宿主运行时清单版本无效 / invalid version for {raw_name}: {version!r}"
                ) from error
            name = canonicalize_name(raw_name)
            if name in provides:
                raise HostRuntimeError(
                    f"宿主运行时清单包含重复发行版 / duplicate distribution in host manifest: {name}"
                )
            provides[name] = version

        return cls(
            path=manifest_path,
            host_version=host_version,
            plugin_api_version=plugin_api_version,
            python={key: str(python[key]) for key in required_python_fields},
            provides=provides,
        )

    def check_current_interpreter(self) -> None:
        """Raise if this interpreter cannot build wheels for the manifest's runtime."""

        current = {
            "implementation": sys.implementation.name,
            "version": f"{sys.version_info.major}.{sys.version_info.minor}",
            "platform": sys.platform,
            "machine": _normalize_machine(platform.machine()),
        }
        expected = {
            **self.python,
            "machine": _normalize_machine(self.python["machine"]),
        }

        mismatches = [
            f"{field}: host={expected[field]!r}, packager={current[field]!r}"
            for field in ("implementation", "version", "platform", "machine")
            if expected[field] != current[field]
        ]
        if mismatches:
            raise HostRuntimeError(
                "打包器 Python 环境与宿主运行时清单不一致 / "
                "packager interpreter does not match the host runtime manifest "
                f"({self.path}): " + "; ".join(mismatches) + ". "
                "Use a Python environment matching the host to enable host dependency "
                "deduplication; packaging will fall back to bundling the full dependency closure."
            )

    def constraint_lines(self) -> list[str]:
        """Return exact pip constraints for every host-provided distribution."""

        return [f"{name}=={version}" for name, version in sorted(self.provides.items())]


def _manifest_beside_path(path: Path) -> Optional[Path]:
    candidate = path.expanduser()
    locations: list[Path] = []
    if candidate.is_file():
        locations.append(candidate.parent / MANIFEST_FILENAME)
    elif candidate.is_dir():
        locations.append(candidate / MANIFEST_FILENAME)
        locations.append(candidate.parent / MANIFEST_FILENAME)
        # macOS app bundle.
        locations.append(candidate / "Contents" / "Resources" / MANIFEST_FILENAME)
        locations.append(candidate / "Contents" / "MacOS" / MANIFEST_FILENAME)

    for location in locations:
        try:
            if location.is_file():
                return location.resolve()
        except OSError:
            continue
    return None


def discover_host_runtime_manifest(plugin_dir: Path) -> Optional[Path]:
    """Find a manifest next to a locally installed or source host, if present."""

    # Lazy import to keep the packager's import path small.
    from .dev_host import _auto_candidates

    for raw_path in _auto_candidates(Path(plugin_dir)):
        location = _manifest_beside_path(raw_path)
        if location is not None:
            return location
    return None


def locate_host_runtime_manifest(
    plugin_dir: Path, explicit: Optional[Path] = None
) -> Optional[Path]:
    """Use an explicit/env manifest if given, otherwise discover one beside a local host."""

    requested = explicit
    if requested is None:
        env_value = os.environ.get(HOST_MANIFEST_ENV, "").strip()
        if env_value:
            requested = Path(env_value)
    if requested is not None:
        manifest_path = Path(requested).expanduser().resolve()
        if not manifest_path.is_file():
            raise HostRuntimeError(
                f"指定的宿主运行时清单不存在 / host runtime manifest not found: {manifest_path}"
            )
        return manifest_path
    return discover_host_runtime_manifest(plugin_dir)
