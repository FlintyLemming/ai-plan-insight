import json
import logging
import re
import secrets
import sqlite3
from contextlib import asynccontextmanager, closing
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Annotated

import httpx
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse
from pydantic import BaseModel, Field

INDEX_HTML = (Path(__file__).parent / "index.html").read_text(encoding="utf-8")
ADMIN_HTML = (Path(__file__).parent / "admin.html").read_text(encoding="utf-8")

from . import (
    admin_auth,
    agent_releases,
    agent_scripts,
    config_migration,
    config_store,
    pricing,
    usage_store,
)
from .api_schemas import (
    UsageEventListResponse,
    UsageEventsRequest,
    UsageHourlyResponse,
    UsageReportRequest,
    UsageTimeseriesResponse,
    UsageTimeseriesSource,
)
from .config_service import ConfigService
from .instance_config import DEFAULT_CONFIG_PATH, load_v2_config

logger = logging.getLogger(__name__)

# Fixed palette for the usage chart, assigned in order of model rank (grand
# total desc). Models beyond the palette limit are rolled into "其他" (Other).
# Fixed categorical order — distinct hue families (blue, orange, teal, gold,
# purple, rose, olive, cocoa) validated for colour-vision-deficiency separation
# between stacked segments on both the light (#ffffff) and dark (#1c1b18)
# surfaces. Do not reorder.
USAGE_PALETTE = ["#1b58b0", "#c94b10", "#06756e", "#b58a00", "#8a5ad9", "#d25792", "#64871e", "#6e3927"]
USAGE_OTHER_COLOR = "#8a877c"
USAGE_OTHER_LABEL = "其他"
USAGE_PALETTE_LIMIT = 8

_config_path: str | None = None  # set by main() when --config is provided
_usage_db_path: Path | None = None  # set by main() (--usage-db) or resolved at startup

# v2 state
_config_service: ConfigService | None = None
_v2_manager = None  # type: V2RuntimeManager | None

# USD pricing (LiteLLM → OpenRouter → models.dev fallback chain); None until
# lifespan initializes it, and tests may monkeypatch it with a stub.
_pricing_service: pricing.PricingService | None = None

# Per-IP rate limiter for public POST /api/agent/enroll attempts.
enroll_rate_limiter = admin_auth.LoginRateLimiter()


def resolve_usage_db_path() -> Path:
    """Resolve the usage DB path per spec §4 precedence:

    1. explicit `--usage-db` flag (already set on `_usage_db_path`), else
    2. same directory as `--config`, else
    3. repo-root `/data/usage.db`.
    """
    global _usage_db_path
    if _usage_db_path is not None:
        return _usage_db_path
    if _config_path:
        _usage_db_path = Path(_config_path).resolve().parent / "usage.db"
    else:
        _usage_db_path = Path(__file__).resolve().parent.parent / "data" / "usage.db"
    _usage_db_path.parent.mkdir(parents=True, exist_ok=True)
    return _usage_db_path


def _migration_source_path() -> Path:
    """The legacy config.json to migrate from — `--config`, else the default."""
    return Path(_config_path) if _config_path else DEFAULT_CONFIG_PATH


def _usage_conn() -> sqlite3.Connection:
    if _usage_db_path is None:
        raise RuntimeError("usage DB path not initialized")
    return sqlite3.connect(_usage_db_path)


def _verify_push_token(request: Request, secret: str) -> tuple[bool, str | None]:
    """Verify push authentication against the configured global secret.

    Prefers `Authorization: Bearer <token>`, falling back to
    `X-Report-Key: <token>` when no `Authorization` header is sent.

    Returns (is_valid, reason). `reason` is one of "missing", "malformed",
    or "invalid" when `is_valid` is False, and None when it is True.
    """
    auth_header = (request.headers.get("Authorization") or "").strip()
    if auth_header:
        parts = auth_header.split(None, 1)
        if len(parts) != 2 or parts[0].lower() != "bearer":
            return False, "malformed"
        token = parts[1].strip()
    else:
        report_key = (request.headers.get("X-Report-Key") or "").strip()
        if not report_key:
            return False, "missing"
        token = report_key

    if not secret:
        return False, "invalid"

    if secrets.compare_digest(token, secret):
        return True, None
    return False, "invalid"


def _verify_push_auth(request: Request, source_id: str, cfg) -> tuple[bool, str | None]:
    """Check the push auth token against the configured global secret."""
    return _verify_push_token(request, cfg.push_auth_secret)


def _record_push_auth(conn: sqlite3.Connection, source_id: str, is_valid: bool) -> None:
    """Persist the auth outcome for a source; caller must commit."""
    now = datetime.now().astimezone().isoformat()
    usage_store.update_source_auth(conn, source_id, is_valid, now)


def _ensure_source_row(conn: sqlite3.Connection, source_id: str) -> None:
    """Create an empty source row if it does not already exist."""
    conn.execute(
        "INSERT INTO source (source_id) VALUES (?) "
        "ON CONFLICT(source_id) DO NOTHING",
        (source_id,),
    )


def _init_v2_manager() -> None:
    """Create the ConfigService and the v2 runtime manager from it."""
    global _v2_manager, _config_service
    from .provider_instances import V2RuntimeManager

    _config_service = ConfigService(resolve_usage_db_path())
    result = _config_service.get()

    if result.config_error is not None:
        logger.error("config unusable: %s", result.config_error)
        _v2_manager = V2RuntimeManager.disabled(
            result.config_error, resolve_usage_db_path()
        )
        _config_service.set_manager(_v2_manager)
        return

    _v2_manager = V2RuntimeManager(
        result.config, resolve_usage_db_path(),
        instance_errors=result.instance_errors,
    )
    _config_service.set_manager(_v2_manager)


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _pricing_service
    try:
        usage_store.init_db(resolve_usage_db_path())
    except Exception as e:
        logger.error("usage DB init failed: %s", e)
    try:
        config_store.init_config_db(resolve_usage_db_path())
    except Exception as e:
        logger.error("config DB init failed: %s", e)
    try:
        with closing(_usage_conn()) as conn:
            config_migration.run_migration(conn, _migration_source_path())
            admin_auth.init_admin_password(conn)
    except Exception as e:
        logger.error("config migration failed: %s", e)
    _init_v2_manager()
    if _v2_manager and _v2_manager.enabled:
        _v2_manager.start()
    try:
        _pricing_service = pricing.get_pricing_service(resolve_usage_db_path())
        _pricing_service.start_background()  # startup prefetch + hourly refresh
    except Exception as e:
        logger.error("pricing service init failed: %s", e)
        _pricing_service = None
    yield
    if _v2_manager:
        _v2_manager.stop()
    if _pricing_service is not None:
        _pricing_service.stop_background()


app = FastAPI(title="AI Plan Insight", lifespan=lifespan)


@app.middleware("http")
async def no_store_headers(request: Request, call_next):
    response = await call_next(request)
    if (
        request.url.path.startswith("/api/")
        or request.url.path.startswith("/agent/")
        or request.url.path in ("/", "/admin")
    ):
        response.headers.setdefault("Cache-Control", "no-store")
    return response


from .admin_api import protected as _admin_protected_router, router as _admin_public_router

app.include_router(_admin_public_router)
app.include_router(_admin_protected_router)


@app.get("/", response_class=HTMLResponse)
async def index():
    return HTMLResponse(
        content=INDEX_HTML,
        status_code=200,
    )


@app.get("/admin", response_class=HTMLResponse)
async def admin_page():
    """The admin shell. Unauthenticated on purpose — it has to render the
    login box, and it carries no configuration data: everything it shows
    comes from the protected /api/admin/* endpoints."""
    return HTMLResponse(content=ADMIN_HTML, status_code=200)


def _extract_client_ip(request: Request) -> str | None:
    """Best-effort reporting machine IP for display in the admin panel."""
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        first = forwarded.split(",", 1)[0].strip()
        if first:
            return first[:64]
    real_ip = (request.headers.get("x-real-ip") or "").strip()
    if real_ip:
        return real_ip[:64]
    if request.client and request.client.host:
        return request.client.host.strip()[:64] or None
    return None


@app.post("/api/usage/report")
async def report_usage(req: UsageReportRequest, request: Request):
    if not req.source_id:
        raise HTTPException(status_code=400, detail="source_id is required")

    cfg = _config_service.get().config if _config_service is not None else None
    if cfg is None:
        raise HTTPException(status_code=503, detail="config not available")
    is_valid, reason = _verify_push_auth(request, req.source_id, cfg)
    if not is_valid:
        logger.warning("push auth failed for %s: %s", req.source_id, reason)
    if cfg.enforce_push_auth and not is_valid:
        raise HTTPException(status_code=401, detail="Unauthorized")

    client_ip = _extract_client_ip(request)
    agent_version = (
        req.agent_version or request.headers.get("X-Agent-Version") or ""
    ).strip() or None
    tokscale_version = (
        req.tokscale_version or request.headers.get("X-Tokscale-Version") or ""
    ).strip() or None
    agent_platform = (
        req.agent_platform or request.headers.get("X-Agent-Platform") or ""
    ).strip() or None

    agent_settings: dict | None = None
    try:
        with closing(_usage_conn()) as conn:
            written, dropped = usage_store.upsert_points(
                conn,
                req.source_id,
                [p.model_dump() for p in req.points],
                reported_at=req.reported_at,
                last_ip=client_ip,
                agent_version=agent_version,
                tokscale_version=tokscale_version,
                agent_platform=agent_platform,
            )
            usage_store.update_source_auth(
                conn, req.source_id, is_valid, datetime.now().astimezone().isoformat()
            )
            conn.commit()
            try:
                agent_settings = config_store.get_agent_settings(conn)
            except sqlite3.Error:
                agent_settings = None
    except Exception as e:
        logger.error("usage report failed: %s", e)
        raise HTTPException(status_code=500, detail=str(e))
    if dropped:
        logger.info(
            "usage report from %s: dropped %d point(s) for frozen or event-backed days",
            req.source_id, dropped,
        )

    response_payload: dict = {"ok": True, "upserted": written, "dropped": dropped}
    if agent_settings and agent_settings.get("auto_update_enabled"):
        try:
            svc = agent_releases.get_release_service(resolve_usage_db_path())
            cached = svc.get_cached_status(agent_settings)
            target_agent = str(
                agent_settings.get("desired_agent_version")
                or cached.get("resolved_agent_version")
                or ""
            )
            target_tokscale = str(
                agent_settings.get("desired_tokscale_version")
                or cached.get("resolved_tokscale_version")
                or ""
            )
            if target_agent or target_tokscale:
                base_url = agent_scripts.resolve_public_base_url(
                    request, str(agent_settings.get("public_base_url") or "")
                )
                response_payload["update"] = {
                    "agent_version": target_agent,
                    "tokscale_version": target_tokscale,
                    "manifest_url": f"{base_url}/api/agent/manifest.json",
                }
        except Exception as e:
            logger.debug("skipping update hint on usage report: %s", e)
    return response_payload


_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _parse_date_param(value: str) -> str:
    """Validate a strict `YYYY-MM-DD` calendar date; 422 on anything else."""
    if not _DATE_RE.fullmatch(value or ""):
        raise HTTPException(status_code=422, detail="date must be YYYY-MM-DD")
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        raise HTTPException(status_code=422, detail="invalid calendar date")


def _build_update_hint(conn, request: Request) -> dict | None:
    """Agent auto-update hint, same shape as the legacy report response."""
    try:
        agent_settings = config_store.get_agent_settings(conn)
    except sqlite3.Error:
        return None
    if not (agent_settings and agent_settings.get("auto_update_enabled")):
        return None
    try:
        svc = agent_releases.get_release_service(resolve_usage_db_path())
        cached = svc.get_cached_status(agent_settings)
        target_agent = str(
            agent_settings.get("desired_agent_version")
            or cached.get("resolved_agent_version")
            or ""
        )
        target_tokscale = str(
            agent_settings.get("desired_tokscale_version")
            or cached.get("resolved_tokscale_version")
            or ""
        )
        if target_agent or target_tokscale:
            base_url = agent_scripts.resolve_public_base_url(
                request, str(agent_settings.get("public_base_url") or "")
            )
            return {
                "agent_version": target_agent,
                "tokscale_version": target_tokscale,
                "manifest_url": f"{base_url}/api/agent/manifest.json",
            }
    except Exception as e:
        logger.debug("skipping update hint on usage events: %s", e)
    return None


@app.post("/api/usage/events")
async def report_usage_events(req: UsageEventsRequest, request: Request):
    """Ingest per-message usage events; bypasses `frozen_before` by design."""
    if not req.source_id:
        raise HTTPException(status_code=400, detail="source_id is required")

    cfg = _config_service.get().config if _config_service is not None else None
    if cfg is None:
        raise HTTPException(status_code=503, detail="config not available")
    is_valid, reason = _verify_push_auth(request, req.source_id, cfg)
    if not is_valid:
        logger.warning("push auth failed for %s: %s", req.source_id, reason)
    if cfg.enforce_push_auth and not is_valid:
        raise HTTPException(status_code=401, detail="Unauthorized")

    # Validate event dates up-front so a bad ts_ms==0 date is a 400/422, not a 500.
    events = [ev.model_dump() for ev in req.events]
    for ev in events:
        if ev["ts_ms"] == 0 and ev.get("date"):
            ev["date"] = _parse_date_param(ev["date"])

    client_ip = _extract_client_ip(request)
    agent_version = (
        req.agent_version or request.headers.get("X-Agent-Version") or ""
    ).strip() or None
    tokscale_version = (
        req.tokscale_version or request.headers.get("X-Tokscale-Version") or ""
    ).strip() or None
    agent_platform = (
        req.agent_platform or request.headers.get("X-Agent-Platform") or ""
    ).strip() or None

    try:
        with closing(_usage_conn()) as conn:
            if req.dry_run:
                payload = usage_store.preview_events(conn, req.source_id, events)
            else:
                payload = usage_store.upsert_events(
                    conn,
                    req.source_id,
                    events,
                    batch_id=req.batch_id,
                    agent_version=agent_version,
                    tokscale_version=tokscale_version,
                    agent_platform=agent_platform,
                    last_ip=client_ip,
                )
                usage_store.update_source_auth(
                    conn,
                    req.source_id,
                    is_valid,
                    datetime.now().astimezone().isoformat(),
                )
                conn.commit()
                hint = _build_update_hint(conn, request)
                if hint is not None:
                    payload["update"] = hint
    except HTTPException:
        raise
    except Exception as e:
        logger.error("usage events report failed: %s", e)
        raise HTTPException(status_code=500, detail=str(e))
    return payload


# ── agent distribution & enrollment (public) ──────────────────

class AgentEnrollRequest(BaseModel):
    token: str = Field(min_length=1)
    hostname: str | None = None
    source_id: str | None = None
    platform: str | None = None


def _load_agent_settings() -> dict:
    with closing(_usage_conn()) as conn:
        return config_store.get_agent_settings(conn)


@app.post("/api/agent/enroll")
async def enroll_agent(req: AgentEnrollRequest, request: Request):
    """Exchange a short-lived enrollment token for agent configuration."""
    ip = _extract_client_ip(request) or "unknown"
    if enroll_rate_limiter.is_locked(ip):
        raise HTTPException(status_code=429, detail="尝试过于频繁，请稍后再试")

    with closing(_usage_conn()) as conn:
        status, source_id = config_store.consume_enroll_token(
            conn, req.token, hostname=req.hostname, requested_source_id=req.source_id
        )
        if status == "invalid":
            enroll_rate_limiter.record_failure(ip)
            raise HTTPException(status_code=401, detail="无效的安装凭证")
        if status in ("expired", "exhausted"):
            enroll_rate_limiter.record_failure(ip)
            detail = "安装凭证已过期" if status == "expired" else "安装凭证使用次数已耗尽"
            raise HTTPException(status_code=410, detail=detail)

        enroll_rate_limiter.record_success(ip)
        secret, _ = config_store.get_push_auth(conn)
        settings = config_store.get_agent_settings(conn)

    base_url = agent_scripts.resolve_public_base_url(
        request, str(settings["public_base_url"])
    )
    return {
        "insight_url": base_url,
        "auth_token": secret or None,
        "source_id": source_id,
        "manifest_url": f"{base_url}/api/agent/manifest.json",
        "auto_update": bool(settings["auto_update_enabled"]),
    }


@app.get("/api/agent/manifest.json")
async def get_agent_manifest_json(request: Request):
    settings = _load_agent_settings()
    base_url = agent_scripts.resolve_public_base_url(
        request, str(settings["public_base_url"])
    )
    svc = agent_releases.get_release_service(resolve_usage_db_path())
    manifest = await svc.get_manifest(base_url, settings)
    if not manifest["agent"]["version"] and not manifest["tokscale"]["version"]:
        cached = svc.get_cached_status(settings)
        raise HTTPException(
            status_code=503,
            detail=cached.get("manifest_error") or "暂无可用发布元数据",
        )
    return manifest


@app.get("/api/agent/manifest.env", response_class=PlainTextResponse)
async def get_agent_manifest_env(request: Request, platform: str | None = None):
    try:
        target = agent_releases.validate_platform(platform)
    except agent_releases.InvalidReleaseRequestError as e:
        raise HTTPException(status_code=400, detail=str(e))

    settings = _load_agent_settings()
    base_url = agent_scripts.resolve_public_base_url(
        request, str(settings["public_base_url"])
    )
    svc = agent_releases.get_release_service(resolve_usage_db_path())
    manifest = await svc.get_manifest(base_url, settings)

    agent_ver = manifest["agent"]["version"]
    agent_asset = manifest["agent"]["assets"].get(target)
    if not agent_ver or not agent_asset:
        raise HTTPException(
            status_code=503,
            detail=f"no agent release asset available for platform {target}",
        )

    tok_ver = manifest["tokscale"]["version"]
    tok_asset = manifest["tokscale"]["assets"].get(target) or {}

    def _clean(v: str | None) -> str:
        return (v or "").replace("\r", "").replace("\n", "")

    lines = [
        f"AGENT_VERSION={_clean(agent_ver)}",
        f"AGENT_FILENAME={_clean(agent_asset.get('filename'))}",
        f"AGENT_URL={_clean(agent_asset.get('url'))}",
        f"AGENT_SHA256={_clean(agent_asset.get('sha256'))}",
        f"TOKSCALE_VERSION={_clean(tok_ver if tok_asset else '')}",
        f"TOKSCALE_FILENAME={_clean(tok_asset.get('filename'))}",
        f"TOKSCALE_URL={_clean(tok_asset.get('url'))}",
        f"TOKSCALE_SHA256={_clean(tok_asset.get('sha256'))}",
        f"TOKSCALE_SHA512={_clean(tok_asset.get('sha512'))}",
    ]
    return PlainTextResponse(
        content="\n".join(lines) + "\n",
        headers={"Cache-Control": "no-store"},
    )


@app.get("/api/agent/download/{component}/{version}/{filename}")
async def download_agent_asset(component: str, version: str, filename: str):
    settings = _load_agent_settings()
    svc = agent_releases.get_release_service(resolve_usage_db_path())
    try:
        file_path = await svc.get_or_fetch_asset(component, version, filename, settings)
    except agent_releases.InvalidReleaseRequestError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except agent_releases.ReleaseNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except (agent_releases.ReleaseError, httpx.HTTPError) as e:
        logger.error("agent asset download proxy failed (%s/%s/%s): %s", component, version, filename, e)
        raise HTTPException(status_code=502, detail=str(e))
    return FileResponse(
        path=file_path,
        filename=filename,
        media_type="application/octet-stream",
        headers={"Cache-Control": "no-store"},
    )


@app.get("/agent/install.sh", response_class=PlainTextResponse)
async def get_install_sh(request: Request):
    settings = _load_agent_settings()
    base_url = agent_scripts.resolve_public_base_url(
        request, str(settings["public_base_url"])
    )
    return PlainTextResponse(
        content=agent_scripts.render_install_sh(base_url),
        media_type="text/plain; charset=utf-8",
        headers={"Cache-Control": "no-store"},
    )


@app.get("/agent/install.ps1", response_class=PlainTextResponse)
async def get_install_ps1(request: Request):
    settings = _load_agent_settings()
    base_url = agent_scripts.resolve_public_base_url(
        request, str(settings["public_base_url"])
    )
    return PlainTextResponse(
        content=agent_scripts.render_install_ps1(base_url),
        media_type="text/plain; charset=utf-8",
        headers={"Cache-Control": "no-store"},
    )


@app.get("/api/sources/stale")
async def get_stale_sources():
    """List reporting devices silent for over 24h (agent liveness alert)."""
    try:
        with closing(_usage_conn()) as conn:
            return usage_store.get_stale_sources(conn)
    except Exception as e:
        # The alert is best-effort; never let it break the usage page.
        logger.error("stale sources query failed: %s", e)
        return []


@app.post("/api/sources/{source_id}/dismiss-stale")
async def dismiss_stale_source(source_id: str):
    """Silence the stale alert for one device until it reports again."""
    try:
        with closing(_usage_conn()) as conn:
            found = usage_store.dismiss_stale_source(
                conn, source_id, datetime.now().astimezone().isoformat()
            )
            conn.commit()
    except Exception as e:
        logger.error("dismiss stale source failed: %s", e)
        raise HTTPException(status_code=500, detail=str(e))
    if not found:
        raise HTTPException(status_code=404, detail="unknown source")
    return {"ok": True}


@app.get("/api/notices")
async def get_notices():
    """Public, read-only banners for both the dashboard and the admin page.

    `migration` is the one-shot "we imported your config.json" summary;
    `config_file` is the standing warning that a config.json is still
    sitting there being ignored. Neither contains credentials, which is why
    this endpoint and its dismiss counterpart need no login — the dashboard
    has no login, and requiring one to close a banner would deadlock.
    """
    out: dict = {"migration": None, "config_file": None}
    try:
        with closing(_usage_conn()) as conn:
            if config_store.get_setting(conn, "migration_notice") == "pending":
                raw = config_store.get_setting(conn, "migration_summary_json", "{}") or "{}"
                try:
                    summary = json.loads(raw)
                except ValueError:
                    summary = {}
                out["migration"] = {"status": "pending", "summary": summary}
    except Exception as e:
        logger.error("notices query failed: %s", e)

    source = _migration_source_path()
    if source.exists():
        result = load_v2_config(str(source))
        if result.config_error is not None:
            out["config_file"] = {
                "kind": "parse_error", "path": str(source),
                "error": result.config_error,
            }
        else:
            out["config_file"] = {"kind": "ignored", "path": str(source), "error": None}
    return out


@app.post("/api/notices/migration/dismiss")
async def dismiss_migration_notice():
    try:
        with closing(_usage_conn()) as conn:
            config_store.set_setting(conn, "migration_notice", "dismissed")
    except Exception as e:
        logger.error("dismiss migration notice failed: %s", e)
        raise HTTPException(status_code=500, detail=str(e))
    return {"ok": True}


def build_timeseries_response(
    rows: list,
    range_days: int,
    price_of=None,
    *,
    end_date: date | None = None,
    event_counts: dict[str, int] | None = None,
) -> UsageTimeseriesResponse:
    """Turn alias-resolved store rows into the chart payload.

    `rows` are `usage_store.TimeseriesRow` (already aliased + cross-source
    summed). This layer assigns fixed colors by rank, rolls 9th+ models into
    "其他", and computes per-model grand totals + share %.

    `price_of`, when given, maps a raw model id to a `pricing.ModelPrice`;
    each raw id's OWN tokens are priced at its own rate and summed per
    canonical label (the alias display name itself has no price).

    `event_counts`, when given, maps date -> number of `usage_event` rows for
    the same window/source filter; days not in it (legacy-only, empty fill)
    report `has_events=False, event_count=0`.
    """
    event_counts = event_counts or {}
    grand: dict[str, int] = {}
    grand_in: dict[str, int] = {}
    grand_out: dict[str, int] = {}
    grand_cr: dict[str, int] = {}
    grand_cw: dict[str, int] = {}
    grand_rs: dict[str, int] = {}
    for r in rows:
        grand[r.label] = grand.get(r.label, 0) + r.total
        grand_in[r.label] = grand_in.get(r.label, 0) + r.input_tokens
        grand_out[r.label] = grand_out.get(r.label, 0) + r.output_tokens
        grand_cr[r.label] = grand_cr.get(r.label, 0) + r.cache_read_tokens
        grand_cw[r.label] = grand_cw.get(r.label, 0) + r.cache_write_tokens
        grand_rs[r.label] = grand_rs.get(r.label, 0) + r.reasoning_tokens

    # USD cost per canonical label, priced per raw model id then summed.
    label_cost: dict[str, float] = {}
    label_priced: dict[str, bool] = {}
    label_partial: dict[str, bool] = {}
    if price_of is not None:
        for r in rows:
            for raw_id, (ti, to, tcr, tcw, trs) in r.raw_breakdown.items():
                price = price_of(raw_id)
                if price is None:
                    if ti or to or tcr or tcw or trs:
                        label_partial[r.label] = True
                    continue
                label_cost[r.label] = label_cost.get(r.label, 0.0) + price.cost(
                    ti, to, tcr, tcw, trs
                )
                label_priced[r.label] = True

    def cost_fields(label: str) -> dict:
        return {
            "cost_usd": label_cost[label] if label_priced.get(label) else None,
            "cost_partial": bool(label_partial.get(label)),
        }

    ranked = sorted(grand.items(), key=lambda kv: kv[1], reverse=True)
    top_labels = [label for label, _ in ranked[:USAGE_PALETTE_LIMIT]]
    color_of = {label: USAGE_PALETTE[i] for i, label in enumerate(top_labels)}

    def resolve(label: str) -> tuple[str, str]:
        if label in color_of:
            return label, color_of[label]
        return USAGE_OTHER_LABEL, USAGE_OTHER_COLOR

    # days[] — group by date, collapse top/其他 within each day
    by_date: dict[str, list] = {}
    for r in rows:
        by_date.setdefault(r.date, []).append(r)

    # Emit every calendar day in the range, not just the ones that have rows,
    # so a zero-usage day keeps its slot on the x-axis instead of vanishing.
    # (A range with no data at all still returns [] so the UI can show its
    # "暂无用量数据" empty state rather than a flat chart.)
    dates_out: list[str] = []
    if by_date:
        start, _ = usage_store.timeseries_date_bounds(range_days, end_date)
        span = {(start + timedelta(days=i)).isoformat() for i in range(range_days)}
        dates_out = sorted(span | by_date.keys())

    days_out: list[dict] = []
    for d in dates_out:
        agg: dict[str, dict] = {}
        for r in by_date.get(d, []):
            resolved_label, _ = resolve(r.label)
            slot = agg.setdefault(resolved_label, {
                "input_tokens": 0, "output_tokens": 0, "total": 0, "raw_ids": set(),
                "cache_read_tokens": 0, "cache_write_tokens": 0, "reasoning_tokens": 0,
            })
            slot["input_tokens"] += r.input_tokens
            slot["output_tokens"] += r.output_tokens
            slot["cache_read_tokens"] += r.cache_read_tokens
            slot["cache_write_tokens"] += r.cache_write_tokens
            slot["reasoning_tokens"] += r.reasoning_tokens
            slot["total"] += r.total
            slot["raw_ids"].update(r.raw_ids)
        ev_count = int(event_counts.get(d, 0) or 0)
        days_out.append({
            "date": d,
            "has_events": ev_count > 0,
            "event_count": ev_count,
            "models": [
                {
                    "label": rl,
                    "raw_ids": sorted(s["raw_ids"]),
                    "input_tokens": s["input_tokens"],
                    "output_tokens": s["output_tokens"],
                    "cache_read_tokens": s["cache_read_tokens"],
                    "cache_write_tokens": s["cache_write_tokens"],
                    "reasoning_tokens": s["reasoning_tokens"],
                    "total": s["total"],
                }
                for rl, s in agg.items()
            ],
        })

    # models[] — grand totals + share %, merged for 其他
    grand_total_all = sum(grand.values()) or 1
    summary: dict[str, dict] = {}
    for label, total in ranked:
        resolved_label, color = resolve(label)
        slot = summary.setdefault(resolved_label, {
            "grand_total": 0, "color": color,
            "input_tokens": 0, "output_tokens": 0,
            "cache_read_tokens": 0, "cache_write_tokens": 0, "reasoning_tokens": 0,
            "cost_usd": None, "cost_partial": False,
        })
        slot["grand_total"] += total
        slot["input_tokens"] += grand_in.get(label, 0)
        slot["output_tokens"] += grand_out.get(label, 0)
        slot["cache_read_tokens"] += grand_cr.get(label, 0)
        slot["cache_write_tokens"] += grand_cw.get(label, 0)
        slot["reasoning_tokens"] += grand_rs.get(label, 0)
        cf = cost_fields(label)
        if cf["cost_usd"] is not None:
            slot["cost_usd"] = (slot["cost_usd"] or 0.0) + cf["cost_usd"]
        slot["cost_partial"] = slot["cost_partial"] or cf["cost_partial"]
    models_out = [
        {
            "label": rl,
            "color": s["color"],
            "input_tokens": s["input_tokens"],
            "output_tokens": s["output_tokens"],
            "cache_read_tokens": s["cache_read_tokens"],
            "cache_write_tokens": s["cache_write_tokens"],
            "reasoning_tokens": s["reasoning_tokens"],
            "grand_total": s["grand_total"],
            "share_pct": round(s["grand_total"] * 100 / grand_total_all, 1),
            "cost_usd": s["cost_usd"],
            "cost_partial": s["cost_partial"],
        }
        for rl, s in summary.items()
    ]
    models_out.sort(key=lambda m: m["grand_total"], reverse=True)

    # all_models[] — every model un-merged (no top-8 + 其他 rollup),
    # so the per-model table can show the full list with pagination.
    all_models_out = [
        {
            "label": label,
            "color": color_of.get(label, USAGE_OTHER_COLOR),
            "input_tokens": grand_in.get(label, 0),
            "output_tokens": grand_out.get(label, 0),
            "cache_read_tokens": grand_cr.get(label, 0),
            "cache_write_tokens": grand_cw.get(label, 0),
            "reasoning_tokens": grand_rs.get(label, 0),
            "grand_total": total,
            "share_pct": round(total * 100 / grand_total_all, 1),
            **cost_fields(label),
        }
        for label, total in ranked
    ]

    return UsageTimeseriesResponse(
        range_days=range_days,
        generated_at=datetime.now().astimezone().isoformat(),
        days=days_out,
        models=models_out,
        all_models=all_models_out,
    )


@app.get("/api/usage/timeseries", response_model=UsageTimeseriesResponse)
async def usage_timeseries(
    days: int = 90,
    exclude_source_id: Annotated[list[str] | None, Query()] = None,
    from_: Annotated[str | None, Query(alias="from")] = None,
    to: Annotated[str | None, Query()] = None,
):
    custom_range = from_ is not None or to is not None
    if custom_range:
        if from_ is None or to is None:
            raise HTTPException(
                status_code=422, detail="from and to must be provided together"
            )
        from_day = date.fromisoformat(_parse_date_param(from_))
        to_day = date.fromisoformat(_parse_date_param(to))
        if to_day < from_day:
            raise HTTPException(status_code=422, detail="to must be >= from")
        span = (to_day - from_day).days + 1
        if span > 366:
            raise HTTPException(status_code=422, detail="range must be <= 366 days")
        range_days = span
        end_date = to_day
    else:
        range_days = days if days in (7, 30, 90) else 90
        end_date = datetime.now(usage_store.UTC8).date()
    cfg = _config_service.get().config if _config_service is not None else None
    alias_lookup = cfg.alias_lookup if cfg is not None else {}
    try:
        with closing(_usage_conn()) as conn:
            conn.execute("BEGIN")
            # query_timeseries/list_timeseries_sources derive their inclusive
            # window as [end_date - (range_days - 1), end_date], so passing the
            # span with end_date=to yields exactly [from, to].
            rows = usage_store.query_timeseries(
                conn,
                range_days,
                alias_lookup,
                exclude_source_ids=exclude_source_id or (),
                end_date=end_date,
            )
            sources = usage_store.list_timeseries_sources(
                conn, range_days, end_date=end_date
            )
            event_counts = usage_store.count_events_by_date(
                conn,
                range_days,
                exclude_source_ids=exclude_source_id or (),
                end_date=end_date,
            )
    except Exception as e:
        logger.error("usage timeseries failed: %s", e)
        return UsageTimeseriesResponse(
            range_days=range_days,
            generated_at=datetime.now().astimezone().isoformat(),
            days=[],
            models=[],
            all_models=[],
        )
    price_of = None
    if _pricing_service is not None:
        await _pricing_service.ensure_ready()  # bounded wait; never raises
        # Manual overrides beat every upstream source; rebuilt per request so
        # an admin-page save takes effect on the next refresh.
        overrides = pricing.overrides_from_config(cfg.model_prices) if cfg else {}
        price_of = pricing.with_overrides(_pricing_service.price_for, overrides)
    response = build_timeseries_response(
        rows, range_days, price_of, end_date=end_date, event_counts=event_counts
    )
    response.sources = [
        UsageTimeseriesSource(source_id=source_id, label=label)
        for source_id, label in sources
    ]
    return response


@app.get("/api/usage/hourly", response_model=UsageHourlyResponse)
async def usage_hourly(
    date_: Annotated[str, Query(alias="date")],
    source_id: str | None = None,
    exclude_source_id: Annotated[list[str] | None, Query()] = None,
):
    day = _parse_date_param(date_)
    cfg = _config_service.get().config if _config_service is not None else None
    alias_lookup = cfg.alias_lookup if cfg is not None else {}
    try:
        with closing(_usage_conn()) as conn:
            payload = usage_store.query_hourly(
                conn,
                day,
                alias_lookup,
                source_id=source_id or None,
                exclude_source_ids=exclude_source_id or (),
            )
    except Exception as e:
        logger.error("usage hourly failed: %s", e)
        raise HTTPException(status_code=500, detail=str(e))
    return UsageHourlyResponse(**payload)


@app.get("/api/usage/events", response_model=UsageEventListResponse)
async def usage_events(
    date_: Annotated[str, Query(alias="date")],
    source_id: str | None = None,
    model_id: str | None = None,
    exclude_source_id: Annotated[list[str] | None, Query()] = None,
    hour: Annotated[int | None, Query(ge=0, le=23)] = None,
    limit: int = 200,
    offset: int = 0,
):
    day = _parse_date_param(date_)
    cfg = _config_service.get().config if _config_service is not None else None
    alias_lookup = cfg.alias_lookup if cfg is not None else {}
    try:
        with closing(_usage_conn()) as conn:
            payload = usage_store.query_event_list(
                conn,
                day,
                alias_lookup,
                source_id=source_id or None,
                model_id=model_id or None,
                exclude_source_ids=exclude_source_id or (),
                hour=hour,
                limit=limit,
                offset=offset,
            )
    except Exception as e:
        logger.error("usage events list failed: %s", e)
        raise HTTPException(status_code=500, detail=str(e))
    return UsageEventListResponse(**payload)


# ── v2 endpoints ──────────────────────────────────────────────

@app.get("/api/usage/v2")
async def get_usage_v2():
    if _config_service is not None:
        _config_service.get()  # config_version poll; may trigger manager.reload
    if _v2_manager is None or not _v2_manager.enabled:
        return []
    return _v2_manager.get_usage_v2()


@app.get("/api/status/v2")
async def get_status_v2():
    if _v2_manager is None:
        return {
            "enabled": False,
            "last_updated": None,
            "config_error": None,
            "instance_errors": {},
        }
    return _v2_manager.get_status()


@app.post("/api/push/v2/{instance_id}")
async def push_v2(instance_id: str, request: Request):
    if _config_service is None or _v2_manager is None or not _v2_manager.enabled:
        raise HTTPException(status_code=503, detail="v2 not available")

    cfg = _config_service.get().config  # hot reload poll
    if instance_id not in cfg.providers:
        raise HTTPException(status_code=404, detail=f"instance {instance_id!r} not registered")

    inst = cfg.providers[instance_id]
    if inst.mode != "push":
        raise HTTPException(
            status_code=422,
            detail=f"instance {instance_id!r} is a fetch instance",
        )

    # Auth check
    is_valid, reason = _verify_push_auth_v2(request, cfg)
    if not is_valid:
        logger.warning("v2 push auth failed for %s: %s", instance_id, reason)
    if cfg.enforce_push_auth and not is_valid:
        raise HTTPException(status_code=401, detail="Unauthorized")

    # Persist the auth outcome so push sources show up in /api/admin/sources
    # (mirrors the old v1 _handle_push_auth behavior).
    with closing(_usage_conn()) as conn:
        _ensure_source_row(conn, instance_id)
        _record_push_auth(conn, instance_id, is_valid)
        conn.commit()

    # Get the request model for this type and parse the body
    from .provider_registry import get_push_request_model
    req_model = get_push_request_model(inst.type)
    if req_model is None:
        raise HTTPException(status_code=422, detail=f"no push schema for type {inst.type!r}")

    try:
        body = await request.json()
        payload = req_model.model_validate(body)
    except Exception as e:
        raise HTTPException(status_code=422, detail=str(e))

    try:
        result = await _v2_manager.handle_push(instance_id, payload)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))

    return result


def _verify_push_auth_v2(request: Request, v2_config) -> tuple[bool, str | None]:
    """Check the push auth token against v2 config's push_auth_secret."""
    return _verify_push_token(request, v2_config.push_auth_secret)
