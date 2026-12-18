"""Read, validate and intersect host runtime manifests."""

from __future__ import annotations

import json
import os
import platform
import sys
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version


MANIFEST_KIND = "class-widgets-2-plugin-runtime"
MANIFEST_SCHEMA = 1
HOST_MANIFEST_ENV = "CW_HOST_MANIFEST"
HOST_RELEASES_REPO_ENV = "CW_HOST_RELEASES_REPO"
DEFAULT_HOST_RELEASES_REPO = "RinLit-233-shiroko/Class-Widgets-2"


class HostRuntimeError(RuntimeError):
    """Raised when a host runtime manifest is unavailable or invalid."""


def _normalize_machine(value: str) -> str:
    normalized = value.strip().lower()
    return {
        "amd64": "x86_64",
        "x64": "x86_64",
        "i386": "x86",
        "i686": "x86",
        "aarch64": "arm64",
    }.get(normalized, normalized)


def current_host_asset_key() -> str:
    """Return the OS-architecture suffix used for release manifest assets."""

    if sys.platform == "win32":
        os_name = "Windows"
    elif sys.platform == "darwin":
        os_name = "macOS"
    elif sys.platform.startswith("linux"):
        os_name = "Linux"
    else:
        raise HostRuntimeError(f"Unsupported host platform for runtime manifest: {sys.platform}")

    machine = platform.machine().lower()
    arch = {
        "amd64": "X64",
        "x86_64": "X64",
        "x64": "X64",
        "arm64": "ARM64",
        "aarch64": "ARM64",
        "x86": "X86",
        "i386": "X86",
        "i686": "X86",
    }.get(machine, machine.upper())
    return f"{os_name}-{arch}"


@dataclass(frozen=True)
class HostRuntimeManifest:
    """Host-provided distributions, either from one release or an intersection."""

    path: Path
    host_version: str
    plugin_api_version: str
    python: Mapping[str, str]
    provides: Mapping[str, str]
    source: Optional[str] = None

    @classmethod
    def load(cls, path: Path) -> "HostRuntimeManifest":
        manifest_path = Path(path).expanduser().resolve()
        try:
            raw = json.loads(manifest_path.read_text(encoding="utf-8"))
        except OSError as error:
            raise HostRuntimeError(
                f"无法读取宿主运行时清单 / cannot read host manifest: {error}"
            ) from error
        except json.JSONDecodeError as error:
            raise HostRuntimeError(
                f"宿主运行时清单不是有效 JSON / invalid host manifest JSON: "
                f"{manifest_path} ({error})"
            ) from error
        return cls.from_mapping(raw, path=manifest_path, source=str(manifest_path))

    @classmethod
    def from_mapping(
        cls,
        raw: Any,
        *,
        source: str,
        path: Optional[Path] = None,
    ) -> "HostRuntimeManifest":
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
            path=path or Path(source),
            host_version=host_version,
            plugin_api_version=plugin_api_version,
            python={key: str(python[key]) for key in required_python_fields},
            provides=provides,
            source=source,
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
                f"({self.source or self.path}): " + "; ".join(mismatches) + ". "
                "Packaging will fall back to bundling the full dependency closure."
            )

    def constraint_lines(self) -> list[str]:
        """Return exact pip constraints for every host-provided distribution."""

        return [f"{name}=={version}" for name, version in sorted(self.provides.items())]


def intersect_manifests(
    manifests: Sequence[HostRuntimeManifest],
    *,
    source: Optional[str] = None,
) -> HostRuntimeManifest:
    """Keep only distributions with the same name and version in every manifest."""

    if not manifests:
        raise HostRuntimeError("No host runtime manifests to intersect")

    base = manifests[0]
    common: dict[str, str] = {}
    for name, version in base.provides.items():
        expected = Version(version)
        if all(
            (other_version := other.provides.get(name)) is not None
            and Version(other_version) == expected
            for other in manifests[1:]
        ):
            common[name] = version
    return replace(base, provides=common, source=source or base.source)


def resolve_explicit_manifest_path(explicit: Optional[Path] = None) -> Optional[Path]:
    """Return an explicit/env manifest path, or None when release lookup should run."""

    requested = explicit
    if requested is None:
        env_value = os.environ.get(HOST_MANIFEST_ENV, "").strip()
        if env_value:
            requested = Path(env_value)
    if requested is None:
        return None

    manifest_path = Path(requested).expanduser().resolve()
    if not manifest_path.is_file():
        raise HostRuntimeError(
            f"指定的宿主运行时清单不存在 / host runtime manifest not found: {manifest_path}"
        )
    return manifest_path
