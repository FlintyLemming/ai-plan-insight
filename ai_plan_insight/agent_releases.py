"""Agent & tokscale release metadata resolution, download proxy, and on-disk LRU cache.

Stores cached archives and metadata under `<data_dir>/agent-releases/` (beside
`usage.db`, matching `pricing-cache.json`). Supports:
- Upstream GitHub Releases for `ai-usage-reporter` (with optional `GITHUB_TOKEN`)
- Upstream npm registry for `tokscale` + `@tokscale/cli-*` platform packages
- Air-gapped / pre-seeded local archives under `agent-releases/{component}/{version}/`
- Streaming download proxy with mandatory SHA-256 / SHA-512 verification and
  automatic `.sha256` sidecar creation
- Per-component LRU pruning keeping the latest 3 version directories
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

logger = logging.getLogger(__name__)

CANONICAL_TARGETS: tuple[str, ...] = (
    "darwin-arm64",
    "darwin-amd64",
    "linux-amd64",
    "linux-arm64",
    "windows-amd64",
    "windows-arm64",
)

TOKSCALE_PKG_MAP: dict[str, str] = {
    "darwin-arm64": "cli-darwin-arm64",
    "darwin-amd64": "cli-darwin-x64",
    "linux-amd64": "cli-linux-x64-musl",
    "linux-arm64": "cli-linux-arm64-musl",
    "windows-amd64": "cli-win32-x64-msvc",
    "windows-arm64": "cli-win32-arm64-msvc",
}

METADATA_TTL_SECONDS = 15 * 60  # 15 minutes
META_FETCH_TIMEOUT = 15.0
DOWNLOAD_TIMEOUT = 180.0
MAX_CACHED_VERSIONS = 3

_SAFE_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$")
_SAFE_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_HEX128_RE = re.compile(r"^[0-9a-fA-F]{128}$")


class ReleaseError(RuntimeError):
    """Raised when an upstream fetch or verification fails."""


class ReleaseNotFoundError(FileNotFoundError):
    """Raised when a requested release asset does not exist."""


class InvalidReleaseRequestError(ValueError):
    """Raised when a component, version, platform, or filename is invalid."""


def agent_asset_filename(version: str, target: str) -> str:
    ext = "zip" if target.startswith("windows-") else "tar.gz"
    return f"ai-usage-reporter_{version}_{target}.{ext}"


def tokscale_asset_filename(version: str, target: str) -> str:
    return f"tokscale_{version}_{target}.tgz"


def validate_component(component: str) -> str:
    if component not in ("agent", "tokscale"):
        raise InvalidReleaseRequestError(f"unsupported component: {component!r}")
    return component


def validate_platform(platform: str | None) -> str:
    val = (platform or "").strip()
    if val not in CANONICAL_TARGETS:
        raise InvalidReleaseRequestError(
            f"unsupported platform {val!r}; expected one of {', '.join(CANONICAL_TARGETS)}"
        )
    return val


def validate_version(version: str) -> str:
    if not version or ".." in version or not _SAFE_VERSION_RE.fullmatch(version):
        raise InvalidReleaseRequestError(f"invalid version: {version!r}")
    return version


def validate_filename(filename: str) -> str:
    if (
        not filename
        or ".." in filename
        or "/" in filename
        or "\\" in filename
        or not _SAFE_FILENAME_RE.fullmatch(filename)
    ):
        raise InvalidReleaseRequestError(f"invalid filename: {filename!r}")
    return filename


def parse_checksums_txt(text: str) -> dict[str, str]:
    """Parse standard sha256sum/shasum `checksums.txt` into {filename: sha256_hex}."""
    out: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            continue
        digest, fname = parts[0].strip(), parts[1].strip()
        if fname.startswith("*"):
            fname = fname[1:]
        if fname.startswith("./"):
            fname = fname[2:]
        fname = fname.rsplit("/", 1)[-1]
        if _HEX64_RE.fullmatch(digest) and fname:
            out[fname] = digest.lower()
    return out


def parse_npm_integrity(integrity: str | None) -> tuple[str, str]:
    """Parse npm `dist.integrity` into (sha256_hex, sha512_hex)."""
    sha256_hex = ""
    sha512_hex = ""
    if not integrity or not isinstance(integrity, str):
        return sha256_hex, sha512_hex
    for token in integrity.split():
        if token.startswith("sha512-") and not sha512_hex:
            try:
                raw = base64.b64decode(token[7:], validate=True)
                if len(raw) == 64:
                    sha512_hex = raw.hex()
            except Exception:
                continue
        elif token.startswith("sha256-") and not sha256_hex:
            try:
                raw = base64.b64decode(token[7:], validate=True)
                if len(raw) == 32:
                    sha256_hex = raw.hex()
            except Exception:
                continue
    return sha256_hex, sha512_hex


def _version_sort_key(ver: str) -> tuple[tuple[int, ...], int, str]:
    """Best-effort semver ordering (numeric segments desc, stable > prerelease)."""
    main, _, pre = ver.partition("-")
    nums: list[int] = []
    for part in main.split("."):
        try:
            nums.append(int(part))
        except ValueError:
            nums.append(0)
    is_stable = 1 if not pre else 0
    return (tuple(nums), is_stable, ver)


def _read_sidecar_hash(path: Path, pattern: re.Pattern[str]) -> str:
    try:
        raw = path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    if not raw:
        return ""
    token = raw.split()[0].strip()
    return token.lower() if pattern.fullmatch(token) else ""


def _compute_file_hashes(path: Path) -> tuple[str, str]:
    h256 = hashlib.sha256()
    h512 = hashlib.sha512()
    with path.open("rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h256.update(chunk)
            h512.update(chunk)
    return h256.hexdigest(), h512.hexdigest()


def _write_text_atomic(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{secrets.token_hex(6)}")
    tmp.write_text(content, encoding="utf-8")
    tmp.replace(path)


async def _fetch_json(
    client: httpx.AsyncClient, url: str, headers: dict[str, str] | None = None
) -> Any:
    """Module-level JSON fetcher (easy to monkeypatch in tests)."""
    resp = await client.get(url, headers=headers)
    resp.raise_for_status()
    return resp.json()


async def _fetch_text(
    client: httpx.AsyncClient, url: str, headers: dict[str, str] | None = None
) -> str:
    """Module-level text fetcher (easy to monkeypatch in tests)."""
    resp = await client.get(url, headers=headers)
    resp.raise_for_status()
    return resp.text


async def _stream_to_file(
    url: str,
    dest_tmp: Path,
    headers: dict[str, str] | None = None,
) -> tuple[str, str]:
    """Stream `url` to `dest_tmp`, returning `(sha256_hex, sha512_hex)`.

    Module-level so tests can monkeypatch download streaming cleanly.
    """
    h256 = hashlib.sha256()
    h512 = hashlib.sha512()
    async with httpx.AsyncClient(
        follow_redirects=True,
        timeout=httpx.Timeout(DOWNLOAD_TIMEOUT, connect=15.0),
    ) as client:
        async with client.stream("GET", url, headers=headers) as resp:
            resp.raise_for_status()
            with dest_tmp.open("wb") as out:
                async for chunk in resp.aiter_bytes(65536):
                    if not chunk:
                        continue
                    out.write(chunk)
                    h256.update(chunk)
                    h512.update(chunk)
    return h256.hexdigest(), h512.hexdigest()


def _github_headers() -> dict[str, str]:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "ai-plan-insight",
    }
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


class AgentReleaseService:
    """Manages agent + tokscale upstream metadata, local air-gapped files, and archive cache."""

    def __init__(self, releases_dir: Path):
        self.releases_dir = Path(releases_dir)
        self._meta_path = self.releases_dir / "metadata-cache.json"
        self._meta_lock = asyncio.Lock()
        self._download_locks: dict[tuple[str, str, str], asyncio.Lock] = {}
        self._cache: dict[str, Any] = self._load_metadata_cache()

    def _load_metadata_cache(self) -> dict[str, Any]:
        try:
            raw = json.loads(self._meta_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return raw
        except (OSError, ValueError):
            pass
        return {}

    def _save_metadata_cache(self) -> None:
        self.releases_dir.mkdir(parents=True, exist_ok=True)
        _write_text_atomic(self._meta_path, json.dumps(self._cache, indent=2, ensure_ascii=False))

    def clear_cache(self) -> None:
        """Invalidate cached upstream metadata (keeps downloaded archive files)."""
        self._cache = {}
        try:
            if self._meta_path.exists():
                self._meta_path.unlink()
        except OSError:
            pass

    def _asset_path(self, component: str, version: str, filename: str) -> Path:
        validate_component(component)
        validate_version(version)
        validate_filename(filename)
        base = (self.releases_dir / component).resolve()
        candidate = (base / version / filename).resolve()
        try:
            candidate.relative_to(base)
        except ValueError as e:
            raise InvalidReleaseRequestError("path escapes release cache directory") from e
        return candidate

    def _scan_local_version(self, component: str, version: str) -> dict[str, dict[str, str]]:
        """Inspect `<releases_dir>/<component>/<version>/` for valid canonical target files."""
        ver_dir = self.releases_dir / component / version
        if not ver_dir.is_dir():
            return {}
        assets: dict[str, dict[str, str]] = {}
        for target in CANONICAL_TARGETS:
            fname = (
                agent_asset_filename(version, target)
                if component == "agent"
                else tokscale_asset_filename(version, target)
            )
            fpath = ver_dir / fname
            if not fpath.is_file():
                continue
            sha256 = _read_sidecar_hash(fpath.with_name(fname + ".sha256"), _HEX64_RE)
            sha512 = _read_sidecar_hash(fpath.with_name(fname + ".sha512"), _HEX128_RE)
            if not sha256:
                sha256, computed_512 = _compute_file_hashes(fpath)
                if not sha512:
                    sha512 = computed_512
                try:
                    _write_text_atomic(fpath.with_name(fname + ".sha256"), f"{sha256}  {fname}\n")
                except OSError:
                    pass
            entry: dict[str, str] = {
                "filename": fname,
                "upstream_url": "",
                "sha256": sha256,
                "sha512": sha512,
            }
            assets[target] = entry
        return assets

    def _scan_local_component(
        self, component: str, desired_version: str = ""
    ) -> dict[str, Any] | None:
        """Return `{version, assets}` from local disk if present."""
        if desired_version:
            assets = self._scan_local_version(component, desired_version)
            if assets:
                return {"version": desired_version, "assets": assets}
            return None

        comp_dir = self.releases_dir / component
        if not comp_dir.is_dir():
            return None
        candidates: list[str] = []
        for child in comp_dir.iterdir():
            if child.is_dir() and _SAFE_VERSION_RE.fullmatch(child.name):
                candidates.append(child.name)
        for ver in sorted(candidates, key=_version_sort_key, reverse=True):
            assets = self._scan_local_version(component, ver)
            if assets:
                return {"version": ver, "assets": assets}
        return None

    def _cache_matches_settings(self, settings: dict[str, Any]) -> bool:
        if not self._cache:
            return False
        return (
            self._cache.get("github_repo") == settings.get("github_repo")
            and self._cache.get("desired_agent_version", "")
            == settings.get("desired_agent_version", "")
            and self._cache.get("desired_tokscale_version", "")
            == settings.get("desired_tokscale_version", "")
        )

    def get_cached_status(self, settings: dict[str, Any]) -> dict[str, Any]:
        """Return cached/local resolved versions without making any network calls."""
        agent_ver = None
        tokscale_ver = None
        cached_at_iso = None
        manifest_error = None

        if self._cache_matches_settings(settings):
            agent_ver = (self._cache.get("agent") or {}).get("version") or None
            tokscale_ver = (self._cache.get("tokscale") or {}).get("version") or None
            cached_at_iso = self._cache.get("cached_at_iso")
            manifest_error = self._cache.get("error")

        if not agent_ver:
            local_agent = self._scan_local_component(
                "agent", str(settings.get("desired_agent_version") or "")
            )
            if local_agent:
                agent_ver = local_agent["version"]
        if not tokscale_ver:
            local_tok = self._scan_local_component(
                "tokscale", str(settings.get("desired_tokscale_version") or "")
            )
            if local_tok:
                tokscale_ver = local_tok["version"]

        return {
            "resolved_agent_version": agent_ver,
            "resolved_tokscale_version": tokscale_ver,
            "manifest_cached_at": cached_at_iso,
            "manifest_error": manifest_error,
        }

    async def _fetch_agent_upstream(
        self, client: httpx.AsyncClient, repo: str, desired_version: str
    ) -> dict[str, Any]:
        headers = _github_headers()
        if desired_version:
            url = f"https://api.github.com/repos/{repo}/releases/tags/v{desired_version}"
            try:
                release = await _fetch_json(client, url, headers=headers)
            except httpx.HTTPStatusError as e:
                if e.response is not None and e.response.status_code == 404:
                    alt_url = f"https://api.github.com/repos/{repo}/releases/tags/{desired_version}"
                    release = await _fetch_json(client, alt_url, headers=headers)
                else:
                    raise
        else:
            url = f"https://api.github.com/repos/{repo}/releases/latest"
            release = await _fetch_json(client, url, headers=headers)

        tag_name = str(release.get("tag_name") or "").strip()
        if not tag_name:
            raise ReleaseError("GitHub release missing tag_name")
        version = tag_name[1:] if tag_name.startswith(("v", "V")) and len(tag_name) > 1 and tag_name[1].isdigit() else tag_name
        validate_version(version)

        gh_assets = release.get("assets") or []
        by_name: dict[str, dict[str, Any]] = {}
        checksums_url = ""
        for item in gh_assets:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            if not name:
                continue
            by_name[name] = item
            if name == "checksums.txt":
                checksums_url = str(item.get("browser_download_url") or "").strip()

        checksums: dict[str, str] = {}
        if checksums_url:
            text = await _fetch_text(client, checksums_url, headers=headers)
            checksums = parse_checksums_txt(text)

        assets: dict[str, dict[str, str]] = {}
        for target in CANONICAL_TARGETS:
            fname = agent_asset_filename(version, target)
            gh_asset = by_name.get(fname)
            if not gh_asset:
                continue
            dl_url = str(gh_asset.get("browser_download_url") or "").strip()
            if not dl_url:
                continue
            sha256 = checksums.get(fname, "")
            if not sha256:
                raw_digest = str(gh_asset.get("digest") or "").strip()
                if raw_digest.startswith("sha256:") and _HEX64_RE.fullmatch(raw_digest[7:]):
                    sha256 = raw_digest[7:].lower()
            assets[target] = {
                "filename": fname,
                "upstream_url": dl_url,
                "sha256": sha256,
                "sha512": "",
            }

        if not assets:
            raise ReleaseError(f"GitHub release {tag_name} has no matching platform assets")

        return {"version": version, "assets": assets}

    async def _fetch_tokscale_upstream(
        self, client: httpx.AsyncClient, desired_version: str
    ) -> dict[str, Any]:
        headers = {"Accept": "application/json", "User-Agent": "ai-plan-insight"}
        if desired_version:
            version = desired_version
        else:
            latest = await _fetch_json(
                client, "https://registry.npmjs.org/tokscale/latest", headers=headers
            )
            version = str(latest.get("version") or "").strip()
            if not version:
                raise ReleaseError("npm tokscale/latest missing version")
        validate_version(version)

        async def _fetch_one(target: str, pkg: str) -> tuple[str, dict[str, str] | None]:
            url = f"https://registry.npmjs.org/@tokscale/{pkg}/{version}"
            try:
                meta = await _fetch_json(client, url, headers=headers)
            except Exception as e:
                logger.warning("tokscale npm fetch failed for %s (%s): %s", target, pkg, e)
                return target, None
            dist = meta.get("dist") if isinstance(meta, dict) else None
            if not isinstance(dist, dict):
                return target, None
            tarball = str(dist.get("tarball") or "").strip()
            if not tarball:
                return target, None
            sha256, sha512 = parse_npm_integrity(dist.get("integrity"))
            return target, {
                "filename": tokscale_asset_filename(version, target),
                "upstream_url": tarball,
                "sha256": sha256,
                "sha512": sha512,
            }

        results = await asyncio.gather(
            *(_fetch_one(target, pkg) for target, pkg in TOKSCALE_PKG_MAP.items())
        )
        assets = {t: info for t, info in results if info is not None}
        if not assets:
            raise ReleaseError(f"npm @tokscale packages for version {version} not found")
        return {"version": version, "assets": assets}

    def _merge_with_local(
        self, component: str, upstream: dict[str, Any] | None, desired_version: str
    ) -> dict[str, Any] | None:
        if upstream is None:
            return self._scan_local_component(component, desired_version)
        version = str(upstream.get("version") or "")
        local_assets = self._scan_local_version(component, version) if version else {}
        merged: dict[str, dict[str, str]] = {}
        for target, info in (upstream.get("assets") or {}).items():
            entry = dict(info)
            local = local_assets.get(target)
            if local:
                if local.get("sha256") and not entry.get("sha256"):
                    entry["sha256"] = local["sha256"]
                if local.get("sha512") and not entry.get("sha512"):
                    entry["sha512"] = local["sha512"]
            merged[target] = entry
        for target, local in local_assets.items():
            if target not in merged:
                merged[target] = dict(local)
        return {"version": version, "assets": merged}

    async def refresh_metadata(
        self, settings: dict[str, Any], *, force: bool = False
    ) -> dict[str, Any]:
        """Refresh upstream metadata if expired or forced; falls back to stale/local on error."""
        async with self._meta_lock:
            same_settings = self._cache_matches_settings(settings)
            cached_at = float(self._cache.get("cached_at", 0.0)) if same_settings else 0.0
            has_any = bool(
                same_settings
                and (
                    (self._cache.get("agent") or {}).get("version")
                    or (self._cache.get("tokscale") or {}).get("version")
                )
            )
            if not force and has_any and (time.time() - cached_at < METADATA_TTL_SECONDS):
                return self._cache

            repo = str(settings.get("github_repo") or "FlintyLemming/ai-usage-agent")
            desired_agent = str(settings.get("desired_agent_version") or "")
            desired_tokscale = str(settings.get("desired_tokscale_version") or "")

            prev_agent = self._cache.get("agent") if same_settings else None
            prev_tokscale = self._cache.get("tokscale") if same_settings else None

            errors: list[str] = []
            agent_data: dict[str, Any] | None = None
            tokscale_data: dict[str, Any] | None = None

            async with httpx.AsyncClient(
                follow_redirects=True,
                timeout=httpx.Timeout(META_FETCH_TIMEOUT, connect=10.0),
            ) as client:
                agent_res, tok_res = await asyncio.gather(
                    self._fetch_agent_upstream(client, repo, desired_agent),
                    self._fetch_tokscale_upstream(client, desired_tokscale),
                    return_exceptions=True,
                )

            if isinstance(agent_res, BaseException):
                local_agent = self._scan_local_component("agent", desired_agent)
                if local_agent is not None:
                    agent_data = local_agent
                else:
                    errors.append(f"agent: {agent_res}")
                    agent_data = prev_agent
            else:
                agent_data = self._merge_with_local("agent", agent_res, desired_agent)

            if isinstance(tok_res, BaseException):
                local_tok = self._scan_local_component("tokscale", desired_tokscale)
                if local_tok is not None:
                    tokscale_data = local_tok
                else:
                    errors.append(f"tokscale: {tok_res}")
                    tokscale_data = prev_tokscale
            else:
                tokscale_data = self._merge_with_local("tokscale", tok_res, desired_tokscale)

            now_ts = time.time()
            now_iso = datetime.now(timezone.utc).isoformat()
            self._cache = {
                "cached_at": now_ts if (agent_data or tokscale_data) else 0.0,
                "cached_at_iso": now_iso if (agent_data or tokscale_data) else self._cache.get("cached_at_iso"),
                "github_repo": repo,
                "desired_agent_version": desired_agent,
                "desired_tokscale_version": desired_tokscale,
                "agent": agent_data,
                "tokscale": tokscale_data,
                "error": "; ".join(errors) if errors else None,
            }
            try:
                self._save_metadata_cache()
            except OSError as e:
                logger.warning("failed to persist agent metadata cache: %s", e)
            return self._cache

    def _enrich_local_sha256(
        self, component: str, version: str, filename: str, sha256: str
    ) -> str:
        if sha256:
            return sha256
        try:
            fpath = self._asset_path(component, version, filename)
        except InvalidReleaseRequestError:
            return ""
        if not fpath.is_file():
            return ""
        sidecar = _read_sidecar_hash(fpath.with_name(filename + ".sha256"), _HEX64_RE)
        if sidecar:
            return sidecar
        computed, _ = _compute_file_hashes(fpath)
        try:
            _write_text_atomic(fpath.with_name(filename + ".sha256"), f"{computed}  {filename}\n")
        except OSError:
            pass
        return computed

    def build_public_manifest(
        self, base_url: str, cache_data: dict[str, Any]
    ) -> dict[str, Any]:
        """Build the public `/api/agent/manifest.json` payload with platform-proxied URLs."""
        clean_base = base_url.rstrip("/")

        def _component_block(component: str) -> dict[str, Any]:
            raw = cache_data.get(component) or {}
            version = str(raw.get("version") or "")
            assets_out: dict[str, dict[str, str]] = {}
            if version:
                for target, info in (raw.get("assets") or {}).items():
                    if target not in CANONICAL_TARGETS:
                        continue
                    fname = str(info.get("filename") or "")
                    if not fname:
                        continue
                    sha256 = self._enrich_local_sha256(
                        component, version, fname, str(info.get("sha256") or "")
                    )
                    sha512 = str(info.get("sha512") or "")
                    entry: dict[str, str] = {
                        "filename": fname,
                        "url": f"{clean_base}/api/agent/download/{component}/{version}/{fname}",
                    }
                    if sha256:
                        entry["sha256"] = sha256
                    if sha512:
                        entry["sha512"] = sha512
                    assets_out[target] = entry
            return {"version": version, "assets": assets_out}

        return {
            "schema_version": 1,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "agent": _component_block("agent"),
            "tokscale": _component_block("tokscale"),
        }

    async def get_manifest(
        self, base_url: str, settings: dict[str, Any], *, force: bool = False
    ) -> dict[str, Any]:
        cache_data = await self.refresh_metadata(settings, force=force)
        return self.build_public_manifest(base_url, cache_data)

    def _find_manifest_asset(
        self, component: str, version: str, filename: str
    ) -> dict[str, str] | None:
        comp = self._cache.get(component) or {}
        if str(comp.get("version") or "") != version:
            return None
        for info in (comp.get("assets") or {}).values():
            if info.get("filename") == filename:
                return info
        return None

    def prune_old_versions(self, component: str, *, keep_versions: set[str] | None = None) -> list[str]:
        """Keep at most MAX_CACHED_VERSIONS version dirs per component (LRU by mtime)."""
        validate_component(component)
        comp_dir = self.releases_dir / component
        if not comp_dir.is_dir():
            return []
        protected = set(keep_versions or ())
        dirs: list[tuple[float, Path]] = []
        for child in comp_dir.iterdir():
            if not child.is_dir():
                continue
            mtimes = [child.stat().st_mtime]
            for f in child.iterdir():
                try:
                    mtimes.append(f.stat().st_mtime)
                except OSError:
                    pass
            dirs.append((max(mtimes), child))

        dirs.sort(key=lambda pair: pair[0], reverse=True)
        removed: list[str] = []
        kept = 0
        for _, d in dirs:
            if d.name in protected:
                kept += 1
                continue
            if kept < MAX_CACHED_VERSIONS:
                kept += 1
                continue
            try:
                shutil.rmtree(d)
                removed.append(d.name)
            except OSError as e:
                logger.warning("failed to prune %s: %s", d, e)
        return removed

    async def get_or_fetch_asset(
        self,
        component: str,
        version: str,
        filename: str,
        settings: dict[str, Any],
    ) -> Path:
        """Return local path to cached archive, streaming + verifying from upstream if absent."""
        validate_component(component)
        validate_version(version)
        validate_filename(filename)

        target_path = self._asset_path(component, version, filename)
        if target_path.is_file():
            try:
                os.utime(target_path, None)
            except OSError:
                pass
            return target_path

        # Ensure metadata is populated for current settings
        if not self._cache_matches_settings(settings) or not self._find_manifest_asset(
            component, version, filename
        ):
            await self.refresh_metadata(settings, force=False)

        asset = self._find_manifest_asset(component, version, filename)
        if asset is None or not asset.get("upstream_url"):
            raise ReleaseNotFoundError(f"asset not found: {component}/{version}/{filename}")

        lock_key = (component, version, filename)
        lock = self._download_locks.setdefault(lock_key, asyncio.Lock())
        async with lock:
            if target_path.is_file():
                try:
                    os.utime(target_path, None)
                except OSError:
                    pass
                return target_path

            expected_sha256 = (asset.get("sha256") or "").strip().lower()
            expected_sha512 = (asset.get("sha512") or "").strip().lower()
            if component == "agent" and not expected_sha256:
                raise ReleaseError(f"refusing to cache {filename}: missing expected sha256")
            if component == "tokscale" and not (expected_sha512 or expected_sha256):
                raise ReleaseError(
                    f"refusing to cache {filename}: missing expected sha512/sha256"
                )

            target_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = target_path.with_name(f".{filename}.tmp.{secrets.token_hex(6)}")
            headers = _github_headers() if component == "agent" else {"User-Agent": "ai-plan-insight"}
            try:
                got_sha256, got_sha512 = await _stream_to_file(
                    asset["upstream_url"], tmp_path, headers=headers
                )
                if expected_sha256 and got_sha256 != expected_sha256:
                    raise ReleaseError(
                        f"sha256 mismatch for {filename}: expected {expected_sha256}, got {got_sha256}"
                    )
                if expected_sha512 and got_sha512 != expected_sha512:
                    raise ReleaseError(
                        f"sha512 mismatch for {filename}: expected {expected_sha512}, got {got_sha512}"
                    )
                _write_text_atomic(
                    target_path.with_name(filename + ".sha256"),
                    f"{got_sha256}  {filename}\n",
                )
                if got_sha512:
                    _write_text_atomic(
                        target_path.with_name(filename + ".sha512"),
                        f"{got_sha512}  {filename}\n",
                    )
                tmp_path.replace(target_path)
            except BaseException:
                try:
                    if tmp_path.exists():
                        tmp_path.unlink()
                except OSError:
                    pass
                raise

            # Update in-memory sha256 so subsequent manifest calls include it
            asset["sha256"] = got_sha256
            if got_sha512 and not asset.get("sha512"):
                asset["sha512"] = got_sha512
            try:
                self._save_metadata_cache()
            except OSError:
                pass

            active_ver = str((self._cache.get(component) or {}).get("version") or "")
            keep = {version}
            if active_ver:
                keep.add(active_ver)
            self.prune_old_versions(component, keep_versions=keep)
            return target_path


_services: dict[Path, AgentReleaseService] = {}


def get_release_service(usage_db_path: Path) -> AgentReleaseService:
    """Return the AgentReleaseService rooted beside `usage_db_path`."""
    releases_dir = (Path(usage_db_path).resolve().parent / "agent-releases")
    svc = _services.get(releases_dir)
    if svc is None:
        svc = AgentReleaseService(releases_dir)
        _services[releases_dir] = svc
    return svc


def reset_release_services() -> None:
    """Clear the cached service map (useful in tests)."""
    _services.clear()
