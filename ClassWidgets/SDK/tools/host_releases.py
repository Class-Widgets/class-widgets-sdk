"""Resolve host runtime manifests from the latest two stable and two prerelease releases."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Optional
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from packaging.version import InvalidVersion, Version

from .host_runtime import (
    DEFAULT_HOST_RELEASES_REPO,
    HostRuntimeError,
    HostRuntimeManifest,
    current_host_asset_key,
    intersect_manifests,
)


GITHUB_API_ROOT = "https://api.github.com"
RELEASES_PER_PAGE = 100
MAX_RELEASE_PAGES = 5
REQUEST_TIMEOUT = 15


@dataclass(frozen=True)
class HostReleaseCandidate:
    tag: str
    version: Version
    published_at: str
    manifest_url: Optional[str]


def _parse_version(tag: str) -> Optional[Version]:
    raw = tag[1:] if tag[:1] in ("v", "V") else tag
    try:
        return Version(raw)
    except InvalidVersion:
        return None


def _manifest_url(release: Mapping[str, Any], platform_key: str) -> Optional[str]:
    asset_name = f"plugin-runtime-{platform_key}.json"
    for asset in release.get("assets") or []:
        if not isinstance(asset, Mapping) or asset.get("name") != asset_name:
            continue
        url = asset.get("browser_download_url") or asset.get("url")
        if isinstance(url, str) and url:
            return url
    return None


def select_host_release_candidates(
    releases: Iterable[Mapping[str, Any]],
    platform_key: str,
) -> tuple[tuple[HostReleaseCandidate, ...], tuple[str, ...]]:
    """Select the latest two stable and two prerelease releases by tag version."""

    stable: list[HostReleaseCandidate] = []
    prerelease: list[HostReleaseCandidate] = []

    for release in releases:
        if not isinstance(release, Mapping) or release.get("draft"):
            continue
        tag = release.get("tag_name")
        if not isinstance(tag, str):
            continue
        version = _parse_version(tag)
        if version is None:
            continue
        # Classify by tag: some old dev releases have prerelease=False on GitHub.
        channel = prerelease if version.is_prerelease or version.is_devrelease else stable
        channel.append(
            HostReleaseCandidate(
                tag=tag,
                version=version,
                published_at=str(release.get("published_at") or release.get("created_at") or ""),
                manifest_url=_manifest_url(release, platform_key),
            )
        )

    for channel in (stable, prerelease):
        channel.sort(key=lambda item: (item.published_at, item.version), reverse=True)
    stable = stable[:2]
    prerelease = prerelease[:2]

    if not stable:
        raise HostRuntimeError("未找到主程序的正式版 Release / no stable host release found")
    latest_stable = stable[0]
    if latest_stable.manifest_url is None:
        raise HostRuntimeError(
            f"最新正式版 {latest_stable.tag} 没有 {platform_key} 的插件依赖清单 / "
            f"latest stable release {latest_stable.tag} has no plugin-runtime manifest "
            f"for {platform_key}"
        )

    selected = [latest_stable]
    missing: list[str] = []
    for candidate in [*stable[1:], *prerelease]:
        if candidate.manifest_url is None:
            missing.append(candidate.tag)
        else:
            selected.append(candidate)
    return tuple(selected), tuple(missing)


def _github_headers(accept: str) -> dict[str, str]:
    headers = {
        "Accept": accept,
        "User-Agent": "class-widgets-sdk",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _read_url(url: str, accept: str) -> bytes:
    request = Request(url, headers=_github_headers(accept))
    try:
        with urlopen(request, timeout=REQUEST_TIMEOUT) as response:
            return response.read()
    except HTTPError as error:
        raise HostRuntimeError(
            f"GitHub 请求失败 / GitHub request failed: HTTP {error.code} ({url})"
        ) from error
    except (URLError, TimeoutError, OSError) as error:
        raise HostRuntimeError(
            f"GitHub 请求失败 / GitHub request failed: {error} ({url})"
        ) from error


def _fetch_release_payloads(repo: str) -> list[dict[str, Any]]:
    if repo.count("/") != 1 or not all(repo.split("/")):
        raise HostRuntimeError(f"无效的主程序仓库 / invalid host repository: {repo!r}")

    releases: list[dict[str, Any]] = []
    for page in range(1, MAX_RELEASE_PAGES + 1):
        url = f"{GITHUB_API_ROOT}/repos/{repo}/releases?per_page={RELEASES_PER_PAGE}&page={page}"
        payload = _read_url(url, "application/vnd.github+json")
        try:
            page_releases = json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise HostRuntimeError(f"无法解析 GitHub Releases 响应 / invalid GitHub releases response: {error}") from error
        if not isinstance(page_releases, list):
            raise HostRuntimeError("GitHub Releases 响应不是数组 / invalid GitHub releases response")

        releases.extend(item for item in page_releases if isinstance(item, dict))
        if len(page_releases) < RELEASES_PER_PAGE:
            break

        stable_count = 0
        prerelease_count = 0
        for release in releases:
            tag = release.get("tag_name")
            version = _parse_version(tag) if isinstance(tag, str) else None
            if version is None or release.get("draft"):
                continue
            if version.is_prerelease or version.is_devrelease:
                prerelease_count += 1
            else:
                stable_count += 1
        if stable_count >= 2 and prerelease_count >= 2:
            break

    return releases


def _download_manifest(release: HostReleaseCandidate, repo: str) -> HostRuntimeManifest:
    payload = _read_url(str(release.manifest_url), "application/octet-stream")
    try:
        raw = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise HostRuntimeError(
            f"{release.tag} 的依赖清单不是有效 JSON / invalid host manifest JSON: {error}"
        ) from error
    return HostRuntimeManifest.from_mapping(raw, source=f"{repo}@{release.tag}")


def fetch_host_runtime_policy(
    repo: str = DEFAULT_HOST_RELEASES_REPO,
    platform_key: Optional[str] = None,
) -> tuple[HostRuntimeManifest, tuple[str, ...]]:
    """Return the effective (same-name, same-version) intersection and warnings."""

    platform_key = platform_key or current_host_asset_key()
    releases = _fetch_release_payloads(repo)
    selected, missing = select_host_release_candidates(releases, platform_key)
    warnings = [f"{tag}: 缺少 {platform_key} 依赖清单，已忽略 / manifest missing; ignored" for tag in missing]

    manifests: list[HostRuntimeManifest] = []
    used_tags: list[str] = []
    for index, release in enumerate(selected):
        try:
            manifest = _download_manifest(release, repo)
            manifest.check_current_interpreter()
        except HostRuntimeError as error:
            if index == 0:
                raise
            warnings.append(f"{release.tag}: 依赖清单无效，已忽略 / invalid manifest; ignored: {error}")
            continue
        manifests.append(manifest)
        used_tags.append(release.tag)

    effective = intersect_manifests(
        manifests,
        source=f"{repo}: {', '.join(used_tags)}",
    )
    return effective, tuple(warnings)
