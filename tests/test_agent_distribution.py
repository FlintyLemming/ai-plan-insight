"""Comprehensive tests for formalized agent distribution, release proxy, enrollment & version tracking."""
from __future__ import annotations

import base64
import hashlib
import http.server
import io
import os
import platform as py_platform
import shutil
import sqlite3
import subprocess
import tarfile
import threading
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from config_fixtures import login, seed_admin_password, seed_config

from ai_plan_insight import (
    admin_auth,
    agent_releases,
    agent_scripts,
    config_store,
    usage_store,
    web,
)

TODAY = datetime.now(usage_store.UTC8).date().isoformat()


@pytest.fixture(autouse=True)
def reset_state(monkeypatch):
    monkeypatch.delenv("ADMIN_PASSWORD", raising=False)
    monkeypatch.delenv("ADMIN_PASSWORD_RESET", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    admin_auth.rate_limiter.record_success("testclient")
    web.enroll_rate_limiter._failures.clear()
    web.enroll_rate_limiter._locked_until.clear()
    agent_releases.reset_release_services()
    yield
    agent_releases.reset_release_services()


@pytest.fixture
def db(tmp_path):
    path = seed_config(
        tmp_path / "usage.db",
        push_auth_secret="s3cret-push-token",
        enforce_push_auth=True,
    )
    seed_admin_password(path)
    web._config_path = str(tmp_path / "config.json")
    web._usage_db_path = path
    web._v2_manager = None
    web._config_service = None
    yield path
    web._v2_manager = None
    web._config_service = None


@pytest.fixture
def client(db):
    with TestClient(web.app) as c:
        yield c


@pytest.fixture
def admin(client):
    login(client)
    return client


def _make_fake_upstream(
    *,
    agent_version: str = "1.2.3",
    tokscale_version: str = "2.4.5",
    agent_bytes: bytes = b"fake-agent-archive-bytes",
    tokscale_bytes: bytes = b"fake-tokscale-tgz-bytes",
):
    agent_sha256 = hashlib.sha256(agent_bytes).hexdigest()
    tok_sha512_raw = hashlib.sha512(tokscale_bytes).digest()
    tok_sha512_hex = tok_sha512_raw.hex()
    tok_integrity = "sha512-" + base64.b64encode(tok_sha512_raw).decode("ascii")

    checksum_lines = []
    gh_assets = []
    for target in agent_releases.CANONICAL_TARGETS:
        fname = agent_releases.agent_asset_filename(agent_version, target)
        checksum_lines.append(f"{agent_sha256}  {fname}")
        gh_assets.append({
            "name": fname,
            "browser_download_url": f"https://github.example.test/releases/{agent_version}/{fname}",
        })
    gh_assets.append({
        "name": "checksums.txt",
        "browser_download_url": f"https://github.example.test/releases/{agent_version}/checksums.txt",
    })
    checksums_text = "\n".join(checksum_lines) + "\n"

    calls = {"json": [], "text": [], "stream": []}

    async def fake_fetch_json(client, url, headers=None):
        calls["json"].append((url, dict(headers or {})))
        if "api.github.com/repos/" in url:
            return {"tag_name": f"v{agent_version}", "assets": gh_assets}
        if url.endswith("/tokscale/latest"):
            return {"version": tokscale_version}
        if "registry.npmjs.org/@tokscale/" in url:
            pkg = url.split("/@tokscale/")[1].split("/")[0]
            return {
                "version": tokscale_version,
                "dist": {
                    "tarball": f"https://npm.example.test/{pkg}-{tokscale_version}.tgz",
                    "integrity": tok_integrity,
                },
            }
        raise AssertionError(f"unexpected JSON URL: {url}")

    async def fake_fetch_text(client, url, headers=None):
        calls["text"].append((url, dict(headers or {})))
        if url.endswith("checksums.txt"):
            return checksums_text
        raise AssertionError(f"unexpected text URL: {url}")

    async def fake_stream_to_file(url, dest_tmp: Path, headers=None):
        calls["stream"].append((url, dict(headers or {})))
        payload = agent_bytes if "github.example.test" in url else tokscale_bytes
        dest_tmp.write_bytes(payload)
        return hashlib.sha256(payload).hexdigest(), hashlib.sha512(payload).hexdigest()

    return {
        "agent_version": agent_version,
        "tokscale_version": tokscale_version,
        "agent_sha256": agent_sha256,
        "tok_sha512_hex": tok_sha512_hex,
        "agent_bytes": agent_bytes,
        "tokscale_bytes": tokscale_bytes,
        "fetch_json": fake_fetch_json,
        "fetch_text": fake_fetch_text,
        "stream_to_file": fake_stream_to_file,
        "calls": calls,
    }


# ── 1. DB Schema Migrations & Store Semantics ─────────────────

class TestSchemaAndStore:
    def test_legacy_source_table_migrates_idempotently(self, tmp_path):
        db_path = tmp_path / "legacy.db"
        conn = sqlite3.connect(db_path)
        conn.execute(
            "CREATE TABLE source (source_id TEXT PRIMARY KEY, label TEXT, last_seen TEXT)"
        )
        conn.execute(
            "INSERT INTO source (source_id, label, last_seen) VALUES ('old-mac', 'Old', '2026-01-01T00:00:00+08:00')"
        )
        conn.commit()

        usage_store.init_schema(conn)
        usage_store.init_schema(conn)  # idempotent second call

        cols = {row[1] for row in conn.execute("PRAGMA table_info(source)")}
        assert {"agent_version", "tokscale_version", "agent_platform"} <= cols

        rows = usage_store.list_usage_sources(conn)
        assert len(rows) == 1
        assert rows[0]["agent_version"] is None
        assert rows[0]["tokscale_version"] is None
        assert rows[0]["agent_platform"] is None
        conn.close()

    def test_upsert_points_coalesce_preserves_versions_from_older_reports(self, tmp_path):
        db_path = tmp_path / "usage.db"
        usage_store.init_db(db_path)
        with closing(sqlite3.connect(db_path)) as conn:
            usage_store.upsert_points(
                conn,
                "dev-1",
                [],
                agent_version="0.5.0",
                tokscale_version="1.8.0",
                agent_platform="darwin-arm64",
            )
            # Subsequent legacy report omits version metadata -> must NOT overwrite with NULL
            usage_store.upsert_points(conn, "dev-1", [])
            conn.commit()

            sources = usage_store.list_usage_sources(conn)
            assert len(sources) == 1
            assert sources[0]["agent_version"] == "0.5.0"
            assert sources[0]["tokscale_version"] == "1.8.0"
            assert sources[0]["agent_platform"] == "darwin-arm64"

            # Newer report updates versions cleanly
            usage_store.upsert_points(
                conn,
                "dev-1",
                [],
                agent_version="0.6.0",
                tokscale_version="1.9.0",
                agent_platform="darwin-arm64",
            )
            conn.commit()
            sources = usage_store.list_usage_sources(conn)
            assert sources[0]["agent_version"] == "0.6.0"
            assert sources[0]["tokscale_version"] == "1.9.0"

    def test_enroll_token_table_and_default_settings(self, tmp_path):
        db_path = tmp_path / "cfg.db"
        config_store.init_config_db(db_path)
        with closing(sqlite3.connect(db_path)) as conn:
            tables = {
                r[0]
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            assert "agent_enroll_token" in tables
            settings = config_store.get_agent_settings(conn)
            assert settings == {
                "public_base_url": "",
                "github_repo": "FlintyLemming/ai-usage-agent",
                "desired_agent_version": "",
                "desired_tokscale_version": "",
                "auto_update_enabled": True,
            }


# ── 2. Admin Agent Settings & Auth Gate ───────────────────────

class TestAdminAgentSettings:
    @pytest.mark.parametrize(
        "method,path",
        [
            ("get", "/api/admin/agent/settings"),
            ("put", "/api/admin/agent/settings"),
            ("post", "/api/admin/agent/refresh-manifest"),
            ("post", "/api/admin/agent/enroll-token"),
        ],
    )
    def test_admin_agent_endpoints_require_login(self, client, method, path):
        kwargs = {"json": {}} if method in ("post", "put") else {}
        resp = getattr(client, method)(path, **kwargs)
        assert resp.status_code == 401

    def test_get_and_put_settings_and_cache_invalidation(self, admin, monkeypatch):
        up = _make_fake_upstream(agent_version="1.0.0", tokscale_version="2.0.0")
        monkeypatch.setattr(agent_releases, "_fetch_json", up["fetch_json"])
        monkeypatch.setattr(agent_releases, "_fetch_text", up["fetch_text"])

        r = admin.get("/api/admin/agent/settings")
        assert r.status_code == 200
        body = r.json()
        assert body["github_repo"] == "FlintyLemming/ai-usage-agent"
        assert body["auto_update_enabled"] is True
        assert body["push_auth_configured"] is True
        assert body["resolved_agent_version"] is None

        refreshed = admin.post("/api/admin/agent/refresh-manifest")
        assert refreshed.status_code == 200
        rdata = refreshed.json()
        assert rdata["resolved_agent_version"] == "1.0.0"
        assert rdata["resolved_tokscale_version"] == "2.0.0"
        assert rdata["manifest_cached_at"] is not None
        assert rdata["manifest_error"] is None

        # Updating repo/desired version clears cached resolved versions
        updated = admin.put(
            "/api/admin/agent/settings",
            json={
                "public_base_url": "https://insight.example.com/",
                "github_repo": "other-org/custom-agent",
                "desired_agent_version": "v1.5.0",
                "desired_tokscale_version": "2.1.0",
                "auto_update_enabled": False,
            },
        )
        assert updated.status_code == 200
        udata = updated.json()
        assert udata["public_base_url"] == "https://insight.example.com"
        assert udata["github_repo"] == "other-org/custom-agent"
        assert udata["desired_agent_version"] == "1.5.0"
        assert udata["desired_tokscale_version"] == "2.1.0"
        assert udata["auto_update_enabled"] is False
        assert udata["resolved_agent_version"] is None

    @pytest.mark.parametrize(
        "payload",
        [
            {"github_repo": "invalid-repo-without-slash"},
            {"public_base_url": "javascript:alert(1)"},
            {"public_base_url": "https://evil.com/$(whoami)"},
            {"desired_agent_version": "../etc/passwd"},
            {"desired_tokscale_version": "1.0.0;rm -rf /"},
        ],
    )
    def test_put_settings_rejects_invalid_inputs(self, admin, payload):
        resp = admin.put("/api/admin/agent/settings", json=payload)
        assert resp.status_code == 422


# ── 3. Enrollment Token Lifecycle & Rate Limiting ─────────────

class TestEnrollmentTokens:
    def test_mint_and_exchange_single_use_token(self, admin, client, db):
        resp = admin.post(
            "/api/admin/agent/enroll-token",
            json={
                "source_id": "mac-studio",
                "source_label": "Mac Studio",
                "ttl_seconds": 600,
                "max_uses": 1,
            },
            headers={
                "X-Forwarded-Proto": "https",
                "X-Forwarded-Host": "insight.corp.internal:8443",
            },
        )
        assert resp.status_code == 200
        data = resp.json()
        token = data["token"]
        assert len(token) >= 40
        assert data["max_uses"] == 1
        assert data["source_id"] == "mac-studio"
        assert data["source_label"] == "Mac Studio"
        assert (
            data["commands"]["unix"]
            == f"curl -fsSL https://insight.corp.internal:8443/agent/install.sh | bash -s -- --enroll {token}"
        )
        assert (
            data["commands"]["windows"]
            == f"& ([scriptblock]::Create((irm 'https://insight.corp.internal:8443/agent/install.ps1'))) -Enroll '{token}'"
        )

        # Raw token must never appear in SQLite; only SHA-256 hash is stored
        with closing(sqlite3.connect(db)) as conn:
            hashes = [r[0] for r in conn.execute("SELECT token_hash FROM agent_enroll_token")]
        assert token not in hashes
        assert hashlib.sha256(token.encode("utf-8")).hexdigest() in hashes

        # Exchange succeeds once
        ex1 = client.post(
            "/api/agent/enroll",
            json={"token": token, "hostname": "ignored-host", "platform": "darwin-arm64"},
            headers={
                "X-Forwarded-Proto": "https",
                "X-Forwarded-Host": "insight.corp.internal:8443",
            },
        )
        assert ex1.status_code == 200
        e1 = ex1.json()
        assert e1 == {
            "insight_url": "https://insight.corp.internal:8443",
            "auth_token": "s3cret-push-token",
            "source_id": "mac-studio",
            "manifest_url": "https://insight.corp.internal:8443/api/agent/manifest.json",
            "auto_update": True,
        }
        assert admin.get("/api/admin/sources").json() == []
        report = client.post(
            "/api/usage/report",
            json={"source_id": e1["source_id"], "points": []},
            headers={"Authorization": f"Bearer {e1['auth_token']}"},
        )
        assert report.status_code == 200
        sources = admin.get("/api/admin/usage-sources").json()["sources"]
        assert [(s["source_id"], s["label"]) for s in sources] == [("mac-studio", "Mac Studio")]

        # Second exchange is exhausted -> 410
        ex2 = client.post("/api/agent/enroll", json={"token": token, "hostname": "other"})
        assert ex2.status_code == 410

    def test_multi_use_token_and_hostname_sanitization(self, admin, client):
        resp = admin.post(
            "/api/admin/agent/enroll-token",
            json={"ttl_seconds": 3600, "max_uses": 3},
        )
        token = resp.json()["token"]
        for i in range(3):
            r = client.post(
                "/api/agent/enroll",
                json={"token": token, "hostname": f"My Dev Box #{i}!.local"},
            )
            assert r.status_code == 200
            assert r.json()["source_id"] == f"my-dev-box-{i}-.local"
            assert "source_label" not in r.json()

        assert client.post("/api/agent/enroll", json={"token": token}).status_code == 410

    def test_reenrollment_preserves_name_for_overridden_source_id(self, admin, client, db):
        for preset in ("工作站", "另一个名称"):
            token = admin.post(
                "/api/admin/agent/enroll-token",
                json={"source_id": "preset-id", "source_label": preset},
            ).json()["token"]
            resp = client.post(
                "/api/agent/enroll",
                json={"token": token, "hostname": "default-host", "source_id": "custom-id"},
            )
            assert resp.status_code == 200
            assert resp.json()["source_id"] == "custom-id"
        with closing(sqlite3.connect(db)) as conn:
            assert conn.execute("SELECT source_id, label FROM source").fetchall() == [
                ("custom-id", "工作站"),
            ]

    def test_expired_token_returns_410(self, db, client):
        past = datetime.now(timezone.utc) - timedelta(seconds=120)
        with closing(sqlite3.connect(db)) as conn:
            minted = config_store.create_enroll_token(conn, ttl_seconds=60, now=past)
        resp = client.post("/api/agent/enroll", json={"token": minted["token"]})
        assert resp.status_code == 410

    def test_invalid_token_returns_401_and_rate_limits_after_5_failures(self, client):
        for _ in range(5):
            r = client.post("/api/agent/enroll", json={"token": "bad-token"})
            assert r.status_code == 401
        locked = client.post("/api/agent/enroll", json={"token": "bad-token"})
        assert locked.status_code == 429

    def test_enroll_token_validation_bounds(self, admin):
        assert (
            admin.post("/api/admin/agent/enroll-token", json={"ttl_seconds": 30}).status_code
            == 422
        )
        assert (
            admin.post("/api/admin/agent/enroll-token", json={"ttl_seconds": 999999}).status_code
            == 422
        )
        assert (
            admin.post("/api/admin/agent/enroll-token", json={"max_uses": 0}).status_code == 422
        )
        assert (
            admin.post("/api/admin/agent/enroll-token", json={"max_uses": 101}).status_code == 422
        )


# ── 4. Manifest, Release Proxy, Verification & LRU Pruning ────

class TestManifestAndReleaseProxy:
    def test_manifest_json_and_manifest_env_and_caching(self, client, monkeypatch):
        up = _make_fake_upstream(agent_version="1.2.3", tokscale_version="2.4.5")
        monkeypatch.setattr(agent_releases, "_fetch_json", up["fetch_json"])
        monkeypatch.setattr(agent_releases, "_fetch_text", up["fetch_text"])

        r_json = client.get("/api/agent/manifest.json")
        assert r_json.status_code == 200
        assert r_json.headers.get("cache-control") == "no-store"
        m = r_json.json()
        assert m["schema_version"] == 1
        assert m["agent"]["version"] == "1.2.3"
        assert m["tokscale"]["version"] == "2.4.5"
        assert set(m["agent"]["assets"].keys()) == set(agent_releases.CANONICAL_TARGETS)
        assert set(m["tokscale"]["assets"].keys()) == set(agent_releases.CANONICAL_TARGETS)

        arm_agent = m["agent"]["assets"]["darwin-arm64"]
        assert arm_agent["filename"] == "ai-usage-reporter_1.2.3_darwin-arm64.tar.gz"
        assert arm_agent["sha256"] == up["agent_sha256"]
        assert arm_agent["url"].endswith(
            "/api/agent/download/agent/1.2.3/ai-usage-reporter_1.2.3_darwin-arm64.tar.gz"
        )

        arm_tok = m["tokscale"]["assets"]["darwin-arm64"]
        assert arm_tok["filename"] == "tokscale_2.4.5_darwin-arm64.tgz"
        assert arm_tok["sha512"] == up["tok_sha512_hex"]
        assert "sha256" not in arm_tok  # not cached on disk yet

        calls_after_first = len(up["calls"]["json"])

        # manifest.env uses warm cache without hitting upstream again
        r_env = client.get("/api/agent/manifest.env?platform=darwin-arm64")
        assert r_env.status_code == 200
        assert r_env.headers.get("cache-control") == "no-store"
        assert len(up["calls"]["json"]) == calls_after_first
        kv = dict(line.split("=", 1) for line in r_env.text.strip().splitlines())
        assert kv["AGENT_VERSION"] == "1.2.3"
        assert kv["AGENT_FILENAME"] == "ai-usage-reporter_1.2.3_darwin-arm64.tar.gz"
        assert kv["AGENT_SHA256"] == up["agent_sha256"]
        assert kv["TOKSCALE_VERSION"] == "2.4.5"
        assert kv["TOKSCALE_FILENAME"] == "tokscale_2.4.5_darwin-arm64.tgz"
        assert kv["TOKSCALE_SHA512"] == up["tok_sha512_hex"]

        # Invalid or missing platform -> 400
        assert client.get("/api/agent/manifest.env").status_code == 400
        assert client.get("/api/agent/manifest.env?platform=freebsd-amd64").status_code == 400

    def test_download_proxy_caches_verifies_and_populates_sha256(self, client, db, monkeypatch):
        up = _make_fake_upstream(agent_version="1.2.3", tokscale_version="2.4.5")
        monkeypatch.setattr(agent_releases, "_fetch_json", up["fetch_json"])
        monkeypatch.setattr(agent_releases, "_fetch_text", up["fetch_text"])
        monkeypatch.setattr(agent_releases, "_stream_to_file", up["stream_to_file"])

        agent_url = "/api/agent/download/agent/1.2.3/ai-usage-reporter_1.2.3_linux-amd64.tar.gz"
        r1 = client.get(agent_url)
        assert r1.status_code == 200
        assert r1.content == up["agent_bytes"]
        assert r1.headers.get("cache-control") == "no-store"
        assert len(up["calls"]["stream"]) == 1

        # Second download is served from disk cache (no upstream stream call)
        r2 = client.get(agent_url)
        assert r2.status_code == 200
        assert r2.content == up["agent_bytes"]
        assert len(up["calls"]["stream"]) == 1

        sidecar = (
            db.parent
            / "agent-releases"
            / "agent"
            / "1.2.3"
            / "ai-usage-reporter_1.2.3_linux-amd64.tar.gz.sha256"
        )
        assert sidecar.is_file()
        assert up["agent_sha256"] in sidecar.read_text(encoding="utf-8")

        # Download tokscale archive -> verifies sha512 and populates sha256 in manifest
        tok_url = "/api/agent/download/tokscale/2.4.5/tokscale_2.4.5_linux-amd64.tgz"
        rt = client.get(tok_url)
        assert rt.status_code == 200
        assert rt.content == up["tokscale_bytes"]

        m_after = client.get("/api/agent/manifest.json").json()
        tok_asset = m_after["tokscale"]["assets"]["linux-amd64"]
        assert tok_asset["sha256"] == hashlib.sha256(up["tokscale_bytes"]).hexdigest()
        assert tok_asset["sha512"] == up["tok_sha512_hex"]

    def test_download_proxy_rejects_hash_mismatch_and_leaves_no_file(self, client, db, monkeypatch):
        up = _make_fake_upstream(agent_version="1.2.3", tokscale_version="2.4.5")
        monkeypatch.setattr(agent_releases, "_fetch_json", up["fetch_json"])
        monkeypatch.setattr(agent_releases, "_fetch_text", up["fetch_text"])

        async def corrupted_stream(url, dest_tmp: Path, headers=None):
            bad = b"corrupted-tampered-bytes"
            dest_tmp.write_bytes(bad)
            return hashlib.sha256(bad).hexdigest(), hashlib.sha512(bad).hexdigest()

        monkeypatch.setattr(agent_releases, "_stream_to_file", corrupted_stream)

        r = client.get("/api/agent/download/agent/1.2.3/ai-usage-reporter_1.2.3_linux-amd64.tar.gz")
        assert r.status_code == 502
        cached = (
            db.parent / "agent-releases" / "agent" / "1.2.3" / "ai-usage-reporter_1.2.3_linux-amd64.tar.gz"
        )
        assert not cached.exists()

        rt = client.get("/api/agent/download/tokscale/2.4.5/tokscale_2.4.5_linux-amd64.tgz")
        assert rt.status_code == 502
        tok_cached = db.parent / "agent-releases" / "tokscale" / "2.4.5" / "tokscale_2.4.5_linux-amd64.tgz"
        assert not tok_cached.exists()

    def test_download_proxy_rejects_path_traversal_and_invalid_inputs(self, client, db, monkeypatch):
        up = _make_fake_upstream()
        monkeypatch.setattr(agent_releases, "_fetch_json", up["fetch_json"])
        monkeypatch.setattr(agent_releases, "_fetch_text", up["fetch_text"])

        assert client.get("/api/agent/download/other/1.2.3/file.tar.gz").status_code == 400
        assert client.get("/api/agent/download/agent/1..2/file.tar.gz").status_code == 400
        assert client.get("/api/agent/download/agent/1.2.3/foo..bar.tar.gz").status_code == 400
        assert client.get("/api/agent/download/agent/1.2.3/..%2Fsecret.txt").status_code in (400, 404)
        assert client.get("/api/agent/download/agent/1.2.3/not-in-manifest.tar.gz").status_code == 404

        svc = agent_releases.get_release_service(db)
        with pytest.raises(agent_releases.InvalidReleaseRequestError):
            svc._asset_path("agent", "1.2.3", "../secret.txt")
        with pytest.raises(agent_releases.InvalidReleaseRequestError):
            svc._asset_path("agent", "../etc", "passwd")

    def test_stale_while_error_fallback_and_github_token_header(self, admin, client, monkeypatch):
        monkeypatch.setenv("GITHUB_TOKEN", "ghp_testtoken123")
        up = _make_fake_upstream(agent_version="1.2.3", tokscale_version="2.4.5")
        monkeypatch.setattr(agent_releases, "_fetch_json", up["fetch_json"])
        monkeypatch.setattr(agent_releases, "_fetch_text", up["fetch_text"])

        r1 = admin.post("/api/admin/agent/refresh-manifest")
        assert r1.status_code == 200
        assert r1.json()["resolved_agent_version"] == "1.2.3"
        gh_calls = [hdrs for url, hdrs in up["calls"]["json"] if "api.github.com" in url]
        assert gh_calls and gh_calls[0].get("Authorization") == "Bearer ghp_testtoken123"

        # Now upstream fails -> force refresh retains stale versions and reports manifest_error
        async def fail_upstream(*args, **kwargs):
            raise httpx.ConnectError("upstream down")

        monkeypatch.setattr(agent_releases, "_fetch_json", fail_upstream)
        r2 = admin.post("/api/admin/agent/refresh-manifest")
        assert r2.status_code == 200
        data = r2.json()
        assert data["resolved_agent_version"] == "1.2.3"
        assert data["resolved_tokscale_version"] == "2.4.5"
        assert data["manifest_error"] is not None

        # Public manifest still serves stale versions cleanly
        m = client.get("/api/agent/manifest.json")
        assert m.status_code == 200
        assert m.json()["agent"]["version"] == "1.2.3"

    def test_lru_pruning_keeps_latest_three_versions(self, tmp_path):
        svc = agent_releases.AgentReleaseService(tmp_path / "agent-releases")
        base_time = time.time() - 100
        for idx, ver in enumerate(["0.1.0", "0.2.0", "0.3.0", "0.4.0"]):
            d = svc.releases_dir / "agent" / ver
            d.mkdir(parents=True, exist_ok=True)
            f = d / agent_releases.agent_asset_filename(ver, "linux-amd64")
            f.write_bytes(b"data-" + ver.encode())
            t = base_time + idx * 10
            os.utime(f, (t, t))
            os.utime(d, (t, t))

        removed = svc.prune_old_versions("agent", keep_versions={"0.4.0"})
        assert removed == ["0.1.0"]
        remaining = sorted(p.name for p in (svc.releases_dir / "agent").iterdir())
        assert remaining == ["0.2.0", "0.3.0", "0.4.0"]

    def test_airgapped_local_files_served_without_upstream(self, client, db, monkeypatch):
        async def fail_upstream(*args, **kwargs):
            raise httpx.ConnectError("offline air-gapped network")

        monkeypatch.setattr(agent_releases, "_fetch_json", fail_upstream)
        monkeypatch.setattr(agent_releases, "_fetch_text", fail_upstream)

        releases_dir = db.parent / "agent-releases"
        agent_dir = releases_dir / "agent" / "0.9.0"
        agent_dir.mkdir(parents=True)
        agent_payload = b"offline-agent-tarball"
        agent_fname = "ai-usage-reporter_0.9.0_linux-amd64.tar.gz"
        (agent_dir / agent_fname).write_bytes(agent_payload)

        tok_dir = releases_dir / "tokscale" / "3.1.0"
        tok_dir.mkdir(parents=True)
        tok_payload = b"offline-tokscale-tarball"
        tok_fname = "tokscale_3.1.0_linux-amd64.tgz"
        (tok_dir / tok_fname).write_bytes(tok_payload)

        m = client.get("/api/agent/manifest.json")
        assert m.status_code == 200
        body = m.json()
        assert body["agent"]["version"] == "0.9.0"
        assert body["agent"]["assets"]["linux-amd64"]["sha256"] == hashlib.sha256(agent_payload).hexdigest()
        assert body["tokscale"]["version"] == "3.1.0"
        assert body["tokscale"]["assets"]["linux-amd64"]["sha256"] == hashlib.sha256(tok_payload).hexdigest()

        dl = client.get(f"/api/agent/download/agent/0.9.0/{agent_fname}")
        assert dl.status_code == 200
        assert dl.content == agent_payload


# ── 5. Dynamic Install Scripts ────────────────────────────────

class TestInstallScripts:
    def test_install_sh_syntax_and_contract(self, client):
        resp = client.get(
            "/agent/install.sh",
            headers={
                "X-Forwarded-Proto": "https",
                "X-Forwarded-Host": "insight.example.com",
            },
        )
        assert resp.status_code == 200
        assert resp.headers.get("cache-control") == "no-store"
        script = resp.text
        assert "BASE_URL='https://insight.example.com'" in script
        assert "/api/agent/manifest.env?platform=" in script
        assert "package/bin" in script
        assert "--version" in script
        assert "install --enroll" in script
        assert "INSTALL_ARGS+=(--source-label" not in script
        assert "jq " not in script
        assert "python " not in script
        assert "python3 " not in script

        # Verify valid bash syntax via `bash -n`.
        # Feed bytes on purpose: text=True wraps stdin in a TextIOWrapper that
        # rewrites "\n" to os.linesep (CRLF on Windows), so bash would see
        # `usage() {\r` and fail on `$'{\r'`. The script itself is pure LF.
        proc = subprocess.run(
            ["bash", "-n"],
            input=script.encode("utf-8"),
            capture_output=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")

    def test_install_ps1_contract_and_configured_base_url(self, admin, client):
        admin.put(
            "/api/admin/agent/settings",
            json={"public_base_url": "https://metrics.internal.local"},
        )
        resp = client.get("/agent/install.ps1")
        assert resp.status_code == 200
        assert resp.headers.get("cache-control") == "no-store"
        script = resp.text
        assert "$BaseUrl = 'https://metrics.internal.local'" in script
        assert "/api/agent/manifest.json" in script
        assert "Expand-Archive" in script
        assert "tar.exe -xzf" in script
        assert "Get-FileHash" in script
        assert "current.txt" in script
        assert "tokscale-current.txt" in script
        assert "UTF8Encoding($false)" in script
        assert "-Enroll" in script or "[string]$Enroll" in script
        assert '"--source-label"' not in script

    @pytest.mark.parametrize("shell", ["bash", "pwsh"])
    def test_install_stops_with_existing_config(self, tmp_path, shell):
        if shell == "bash" and py_platform.system() == "Windows":
            pytest.skip("bash installer targets macOS and Linux")
        if not shutil.which(shell):
            pytest.skip(f"{shell} is unavailable")

        config_root = tmp_path / "custom config"
        config_path = config_root / "ai-usage-reporter" / "config.json"
        config_path.parent.mkdir(parents=True)
        config_contents = b'{"source_id":"existing-device","insight_url":"https://insight.example.com"}\n'
        config_path.write_bytes(config_contents)
        env = {**os.environ, "XDG_CONFIG_HOME": str(config_root)}
        base_url = "http://127.0.0.1:1"
        if shell == "bash":
            script = tmp_path / "install.sh"
            script.write_bytes(agent_scripts.render_install_sh(base_url).encode("utf-8"))
            command = [shell, str(script), "--enroll", "test-token"]
        else:
            script = tmp_path / "install.ps1"
            script.write_bytes(agent_scripts.render_install_ps1(base_url).encode("utf-8"))
            command = [shell, "-NoProfile", "-NonInteractive", "-File", str(script), "-Enroll", "test-token"]

        proc = subprocess.run(command, env=env, capture_output=True, timeout=10, check=False)
        assert proc.returncode != 0
        assert b"agent config already exists" in proc.stderr.lower(), proc.stderr
        assert b"Fetching release manifest" not in proc.stdout
        assert config_path.read_bytes() == config_contents

    def test_install_sh_end_to_end_execution_in_temp_home(self, tmp_path):
        # This E2E runs install.sh through bash, and install.sh only supports
        # Darwin/Linux: its detect_platform() rejects every other `uname -s`
        # (Git Bash reports MINGW64_NT-*). CANONICAL_TARGETS ships Windows
        # releases too, so the target check below cannot catch that — and on
        # Windows a bare "bash" may resolve to WSL, whose 127.0.0.1 is not the
        # mock server's loopback. Skip with the real reason instead of failing.
        host_os = py_platform.system()
        if host_os not in ("Darwin", "Linux"):
            pytest.skip(
                f"install.sh supports only Darwin/Linux; host platform is {host_os}"
            )

        # Determine host Linux/macOS canonical platform
        sys_name = host_os.lower()
        mach = py_platform.machine().lower()
        arch = "arm64" if mach in ("arm64", "aarch64") else "amd64"
        target = f"{sys_name}-{arch}"
        if target not in agent_releases.CANONICAL_TARGETS:
            pytest.skip(f"unsupported host platform for bash E2E test: {target}")

        # Build stub agent tar.gz
        agent_buf = io.BytesIO()
        agent_script = (
            "#!/usr/bin/env bash\n"
            "if [[ \"${1:-}\" == \"--version\" ]]; then\n"
            "  echo 'ai-usage-reporter 1.2.3'\n"
            "  exit 0\n"
            "fi\n"
            "printf '%s\\n' \"$@\" > \"${HOME}/invoked_args.txt\"\n"
        ).encode("utf-8")
        with tarfile.open(fileobj=agent_buf, mode="w:gz") as tf:
            ti = tarfile.TarInfo("ai-usage-reporter")
            ti.size = len(agent_script)
            ti.mode = 0o755
            tf.addfile(ti, io.BytesIO(agent_script))
        agent_bytes = agent_buf.getvalue()
        agent_sha256 = hashlib.sha256(agent_bytes).hexdigest()

        # Build stub tokscale tgz with package/bin/tokscale + sibling sidecar
        tok_buf = io.BytesIO()
        tok_script = b"#!/usr/bin/env bash\necho 'tokscale 2.4.5'\n"
        dylib_bytes = b"fake-dylib-sidecar"
        with tarfile.open(fileobj=tok_buf, mode="w:gz") as tf:
            ti1 = tarfile.TarInfo("package/bin/tokscale")
            ti1.size = len(tok_script)
            ti1.mode = 0o755
            tf.addfile(ti1, io.BytesIO(tok_script))
            ti2 = tarfile.TarInfo("package/bin/libFoundationModels.dylib")
            ti2.size = len(dylib_bytes)
            ti2.mode = 0o644
            tf.addfile(ti2, io.BytesIO(dylib_bytes))
        tok_bytes = tok_buf.getvalue()
        tok_sha512 = hashlib.sha512(tok_bytes).hexdigest()

        agent_fname = f"ai-usage-reporter_1.2.3_{target}.tar.gz"
        tok_fname = f"tokscale_2.4.5_{target}.tgz"

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def do_GET(self):
                base = f"http://127.0.0.1:{self.server.server_port}"
                if self.path == f"/api/agent/manifest.env?platform={target}":
                    body = (
                        f"AGENT_VERSION=1.2.3\n"
                        f"AGENT_FILENAME={agent_fname}\n"
                        f"AGENT_URL={base}/dl/{agent_fname}\n"
                        f"AGENT_SHA256={agent_sha256}\n"
                        f"TOKSCALE_VERSION=2.4.5\n"
                        f"TOKSCALE_FILENAME={tok_fname}\n"
                        f"TOKSCALE_URL={base}/dl/{tok_fname}\n"
                        f"TOKSCALE_SHA256=\n"
                        f"TOKSCALE_SHA512={tok_sha512}\n"
                    ).encode("utf-8")
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(body)
                elif self.path == f"/dl/{agent_fname}":
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(agent_bytes)
                elif self.path == f"/dl/{tok_fname}":
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(tok_bytes)
                else:
                    self.send_response(404)
                    self.end_headers()

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base_url = f"http://127.0.0.1:{server.server_port}"
            script = agent_scripts.render_install_sh(base_url)
            fake_home = tmp_path / "home"
            fake_home.mkdir()
            env = {
                **os.environ,
                "HOME": str(fake_home),
                "XDG_DATA_HOME": str(fake_home / ".local" / "share"),
            }
            # Bytes in, bytes out: see the note on the `bash -n` call above —
            # text=True would turn every "\n" into CRLF before bash reads it.
            proc = subprocess.run(
                [
                    "bash",
                    "-s",
                    "--",
                    "--enroll",
                    "tok_abc123",
                    "--source-id",
                    "my-host",
                    "--source-label",
                    "My Host",
                    "--no-activate",
                    "--no-auto-update",
                ],
                input=script.encode("utf-8"),
                capture_output=True,
                env=env,
                check=False,
            )
            assert proc.returncode == 0, (
                f"stdout:\n{proc.stdout.decode('utf-8', 'replace')}\n"
                f"stderr:\n{proc.stderr.decode('utf-8', 'replace')}"
            )

            data_dir = fake_home / ".local" / "share" / "ai-usage-reporter"
            assert (data_dir / "current").is_symlink()
            assert os.readlink(data_dir / "current") == "versions/agent-1.2.3"
            assert (data_dir / "tokscale-current").is_symlink()
            assert os.readlink(data_dir / "tokscale-current") == "versions/tokscale-2.4.5"
            assert (data_dir / "tokscale-current" / "bin" / "tokscale").is_file()
            assert (data_dir / "tokscale-current" / "bin" / "libFoundationModels.dylib").read_bytes() == dylib_bytes
            assert (fake_home / ".local" / "bin" / "ai-usage-reporter").is_symlink()

            invoked = (fake_home / "invoked_args.txt").read_text(encoding="utf-8").splitlines()
            assert invoked == [
                "install",
                "--enroll",
                "tok_abc123",
                "--server-url",
                base_url,
                "--source-id",
                "my-host",
                "--no-auto-update",
            ]
        finally:
            server.shutdown()
            server.server_close()


# ── 6. Usage Report Version Tracking & Update Hint ────────────

class TestUsageReportVersionAndUpdateHint:
    def test_report_tracks_versions_from_body_and_headers_and_exposes_in_admin(
        self, admin, client
    ):
        headers = {"Authorization": "Bearer s3cret-push-token"}

        # Body fields take precedence
        r1 = client.post(
            "/api/usage/report",
            headers=headers,
            json={
                "source_id": "macbook-pro",
                "agent_version": "0.8.0",
                "tokscale_version": "2.1.0",
                "agent_platform": "darwin-arm64",
                "points": [
                    {"date": TODAY, "model_id": "claude-sonnet-4-5", "input_tokens": 100, "output_tokens": 50}
                ],
            },
        )
        assert r1.status_code == 200
        # No desired or cached version -> no "update" key
        assert r1.json() == {"ok": True, "upserted": 1, "dropped": 0}

        # Header fallback when body fields omitted
        r2 = client.post(
            "/api/usage/report",
            headers={
                **headers,
                "X-Agent-Version": "0.8.1",
                "X-Tokscale-Version": "2.1.1",
                "X-Agent-Platform": "linux-amd64",
            },
            json={
                "source_id": "linux-box",
                "points": [],
            },
        )
        assert r2.status_code == 200

        sources = {
            s["source_id"]: s for s in admin.get("/api/admin/usage-sources").json()["sources"]
        }
        assert sources["macbook-pro"]["agent_version"] == "0.8.0"
        assert sources["macbook-pro"]["tokscale_version"] == "2.1.0"
        assert sources["macbook-pro"]["agent_platform"] == "darwin-arm64"
        assert sources["linux-box"]["agent_version"] == "0.8.1"
        assert sources["linux-box"]["tokscale_version"] == "2.1.1"
        assert sources["linux-box"]["agent_platform"] == "linux-amd64"

    def test_report_returns_update_hint_from_cache_without_network_calls(
        self, admin, client, monkeypatch
    ):
        # Ensure report endpoint NEVER invokes outbound network fetch
        async def forbid_network(*args, **kwargs):
            raise AssertionError("POST /api/usage/report must never make outbound network calls")

        monkeypatch.setattr(agent_releases, "_fetch_json", forbid_network)
        monkeypatch.setattr(agent_releases, "_fetch_text", forbid_network)

        admin.put(
            "/api/admin/agent/settings",
            json={
                "public_base_url": "https://insight.example.com",
                "desired_agent_version": "1.5.0",
                "desired_tokscale_version": "2.6.0",
                "auto_update_enabled": True,
            },
        )

        r = client.post(
            "/api/usage/report",
            headers={"Authorization": "Bearer s3cret-push-token"},
            json={"source_id": "dev-1", "agent_version": "1.0.0", "points": []},
        )
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is True
        assert body["update"] == {
            "agent_version": "1.5.0",
            "tokscale_version": "2.6.0",
            "manifest_url": "https://insight.example.com/api/agent/manifest.json",
        }

        # Disabling auto_update_enabled suppresses the update hint
        admin.put(
            "/api/admin/agent/settings",
            json={
                "public_base_url": "https://insight.example.com",
                "desired_agent_version": "1.5.0",
                "desired_tokscale_version": "2.6.0",
                "auto_update_enabled": False,
            },
        )
        r_disabled = client.post(
            "/api/usage/report",
            headers={"Authorization": "Bearer s3cret-push-token"},
            json={"source_id": "dev-1", "agent_version": "1.0.0", "points": []},
        )
        assert r_disabled.status_code == 200
        assert "update" not in r_disabled.json()
