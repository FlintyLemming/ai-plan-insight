# ai_plan_insight/admin_api.py
"""/api/admin/* routes.

Two routers: `router` holds the two endpoints the login screen itself needs
(`/session`, `/login`); `protected` holds everything else behind
`require_admin`. web.py mounts both.
"""
from __future__ import annotations

import asyncio
import logging
import re
from contextlib import closing as _closing
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field

from . import (
    admin_auth,
    agent_releases,
    agent_scripts,
    config_store,
    provider_types,
    usage_store,
)
from .api_schemas import UsageEventCoverageResponse
from .instance_config import V2InstanceConfig, _INSTANCE_ID_RE, _validate_instance
from .provider_registry import build_fetch_provider, get_push_request_model

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/admin")
protected = APIRouter(
    prefix="/api/admin", dependencies=[Depends(admin_auth.require_admin)]
)


def closing_conn():
    """`with closing_conn() as conn:` — a fresh usage-DB connection."""
    return _closing(admin_auth.open_conn())


MASK = "••••"
_ROLLBACK_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def mask_secret(value: str) -> str:
    """`sk-1234ab12` -> `sk-••••ab12`; anything shorter than 8 is fully masked."""
    if not value:
        return ""
    if len(value) < 8:
        return MASK
    return f"{value[:3]}{MASK}{value[-4:]}"


def _secret_field_names(type_name: str) -> set[str]:
    t = provider_types.get_type(type_name)
    return {f.name for f in t.fields if f.secret} if t is not None else set()


def _instance_to_json(row: config_store.InstanceRow) -> dict:
    secret_names = _secret_field_names(row.type)
    return {
        "instance_id": row.instance_id,
        "type": row.type,
        "mode": row.mode,
        "label": row.label,
        "order": row.order,
        "enabled": row.enabled,
        "credentials": {
            name: (mask_secret(value) if name in secret_names else value)
            for name, value in row.credentials.items()
        },
    }


class LoginRequest(BaseModel):
    password: str


class PasswordChangeRequest(BaseModel):
    old: str
    new: str


class InstancePayload(BaseModel):
    type: str
    mode: str
    label: str
    order: int = 999
    enabled: bool = True
    # None means "keep the stored value", "" means "clear it".
    credentials: dict[str, str | None] = Field(default_factory=dict)


class InstanceCreateRequest(InstancePayload):
    instance_id: str


class AliasesRequest(BaseModel):
    # `model_aliases` collides with Pydantic's protected `model_` namespace.
    model_config = {"protected_namespaces": ()}

    model_aliases: dict[str, list[str]]


class ModelPricesRequest(BaseModel):
    # `model_prices` collides with Pydantic's protected `model_` namespace.
    model_config = {"protected_namespaces": ()}

    # Deliberately untyped values: config_store.validate_prices owns the
    # rules, so every rejection carries the same message the store would give.
    model_prices: dict[str, Any]


class HiddenPriceModelsRequest(BaseModel):
    # Deliberately untyped: config_store.validate_hidden_price_models owns
    # the rules and error messages.
    hidden_models: Any


class PushAuthRequest(BaseModel):
    push_auth_secret: str
    enforce_push_auth: bool


class DisplaySettingsRequest(BaseModel):
    push_card_ttl_hours: float


class UsageSourceLabelRequest(BaseModel):
    source_id: str
    label: str = Field(max_length=128)


class TestConnectionRequest(BaseModel):
    type: str
    mode: str
    instance_id: str = ""
    credentials: dict[str, str] = Field(default_factory=dict)


class AgentSettingsRequest(BaseModel):
    public_base_url: str = ""
    github_repo: str = config_store.AGENT_DEFAULT_GITHUB_REPO
    desired_agent_version: str = ""
    desired_tokscale_version: str = ""
    auto_update_enabled: bool = True


class EnrollTokenRequest(BaseModel):
    source_id: str | None = None
    source_label: str | None = None
    ttl_seconds: int = Field(default=600, ge=60, le=86400)
    max_uses: int = Field(default=1, ge=1, le=100)


# ── public ────────────────────────────────────────────────────

@router.get("/session")
async def get_session(request: Request):
    with closing_conn() as conn:
        configured = admin_auth.password_configured(conn)
        authenticated = configured and admin_auth.validate_session(
            conn, request.cookies.get(admin_auth.COOKIE_NAME)
        )
    return {"authenticated": authenticated, "password_configured": configured}


@router.post("/login")
async def login(req: LoginRequest, request: Request, response: Response):
    ip = request.client.host if request.client else "unknown"
    if admin_auth.rate_limiter.is_locked(ip):
        raise HTTPException(status_code=429, detail="尝试过于频繁，请稍后再试")
    with closing_conn() as conn:
        stored = config_store.get_setting(conn, "admin_password_hash")
        if not stored:
            raise HTTPException(status_code=503, detail="管理密码未设置")
        if not admin_auth.verify_password(req.password, stored):
            admin_auth.rate_limiter.record_failure(ip)
            raise HTTPException(status_code=401, detail="密码错误")
        admin_auth.rate_limiter.record_success(ip)
        token = admin_auth.create_session(conn)
    admin_auth.set_session_cookie(response, request, token)
    return {"ok": True}


# ── session management ────────────────────────────────────────

@protected.post("/logout")
async def logout(request: Request, response: Response):
    token = request.cookies.get(admin_auth.COOKIE_NAME)
    with closing_conn() as conn:
        if token:
            admin_auth.delete_session(conn, token)
    admin_auth.clear_session_cookie(response)
    return {"ok": True}


@protected.post("/logout-all")
async def logout_all(response: Response):
    with closing_conn() as conn:
        admin_auth.delete_all_sessions(conn)
    admin_auth.clear_session_cookie(response)
    return {"ok": True}


@protected.post("/password")
async def change_password(req: PasswordChangeRequest, request: Request, response: Response):
    if len(req.new) < admin_auth.MIN_PASSWORD_LENGTH:
        raise HTTPException(
            status_code=422,
            detail=f"新密码至少 {admin_auth.MIN_PASSWORD_LENGTH} 位",
        )
    with closing_conn() as conn:
        stored = config_store.get_setting(conn, "admin_password_hash")
        if not admin_auth.verify_password(req.old, stored):
            raise HTTPException(status_code=403, detail="原密码错误")
        config_store.set_setting(conn, "admin_password_hash", admin_auth.hash_password(req.new))
        # Every other session dies; this client gets a fresh one.
        admin_auth.delete_all_sessions(conn)
        token = admin_auth.create_session(conn)
    admin_auth.set_session_cookie(response, request, token)
    return {"ok": True}


# ── provider types ────────────────────────────────────────────

@protected.get("/provider-types")
async def get_provider_types():
    return provider_types.to_json()


# ── instances ─────────────────────────────────────────────────

@protected.get("/instances")
async def list_instances():
    with closing_conn() as conn:
        rows = config_store.list_instances(conn, include_disabled=True)
    errors: dict[str, str] = {}
    for row in rows:
        try:
            config_store.validate_row(row)
        except Exception as e:
            errors[row.instance_id] = str(e)
    return {"instances": [_instance_to_json(r) for r in rows], "errors": errors}


@protected.get("/instances/{instance_id}/secrets")
async def get_instance_secrets(instance_id: str):
    with closing_conn() as conn:
        row = config_store.get_instance(conn, instance_id)
    if row is None:
        raise HTTPException(status_code=404, detail=f"实例 {instance_id} 不存在")
    return {"credentials": row.credentials}


@protected.post("/instances", status_code=201)
async def create_instance(req: InstanceCreateRequest):
    if not _INSTANCE_ID_RE.fullmatch(req.instance_id):
        raise HTTPException(status_code=422, detail="实例 ID 需匹配 [A-Za-z0-9._-]+")
    credentials = {k: v for k, v in req.credentials.items() if v}
    row = config_store.InstanceRow(
        instance_id=req.instance_id, type=req.type, mode=req.mode,
        label=req.label, order=req.order, enabled=req.enabled,
        credentials=credentials,
    )
    with closing_conn() as conn:
        try:
            config_store.create_instance(conn, row)
        except ValueError as e:
            raise HTTPException(status_code=422, detail=str(e))
    return {"ok": True}


@protected.put("/instances/{instance_id}")
async def update_instance(instance_id: str, req: InstancePayload):
    with closing_conn() as conn:
        existing = config_store.get_instance(conn, instance_id)
        if existing is None:
            raise HTTPException(status_code=404, detail=f"实例 {instance_id} 不存在")

        credentials = dict(existing.credentials)
        for name, value in req.credentials.items():
            if value is None:
                continue  # keep whatever is stored
            if value == "":
                credentials.pop(name, None)
            else:
                credentials[name] = value
        # Switching type drops credentials the new type does not accept.
        allowed = provider_types.allowed_credential_fields().get(req.type, set())
        credentials = {k: v for k, v in credentials.items() if k in allowed}

        row = config_store.InstanceRow(
            instance_id=instance_id, type=req.type, mode=req.mode,
            label=req.label, order=req.order, enabled=req.enabled,
            credentials=credentials,
        )
        try:
            config_store.update_instance(conn, instance_id, row)
        except KeyError:
            raise HTTPException(status_code=404, detail=f"实例 {instance_id} 不存在")
        except ValueError as e:
            raise HTTPException(status_code=422, detail=str(e))
    return {"ok": True}


@protected.delete("/instances/{instance_id}")
async def delete_instance(instance_id: str):
    with closing_conn() as conn:
        try:
            config_store.delete_instance(conn, instance_id)
        except KeyError:
            raise HTTPException(status_code=404, detail=f"实例 {instance_id} 不存在")
    return {"ok": True}


# ── push sources (moved here from web.py; now behind login) ───

@protected.get("/sources")
async def get_sources():
    """Authentication status of every source that has reported.

    It exposes which push sources are authenticating successfully, so it
    belongs behind the login even though nothing in the dashboard calls it.
    """
    try:
        with closing_conn() as conn:
            return usage_store.get_source_auth_status(conn)
    except Exception as e:
        logger.error("admin sources failed: %s", e)
        raise HTTPException(status_code=500, detail=str(e))


# ── usage reporting machines ──────────────────────────────────

@protected.get("/usage-sources")
async def list_usage_sources():
    """Machines reporting model token usage via POST /api/usage/report."""
    try:
        with closing_conn() as conn:
            aliases = config_store.get_aliases(conn)
            alias_lookup = {
                raw_id: label
                for label, raw_ids in aliases.items()
                for raw_id in raw_ids
            }
            sources = usage_store.list_usage_sources(conn, alias_lookup=alias_lookup)
        return {
            "stale_threshold_hours": int(
                usage_store.STALE_THRESHOLD.total_seconds() // 3600
            ),
            "sources": sources,
        }
    except Exception as e:
        logger.error("admin usage sources failed: %s", e)
        raise HTTPException(status_code=500, detail=str(e))


@protected.put("/usage-sources/label")
async def set_usage_source_label(req: UsageSourceLabelRequest):
    with closing_conn() as conn:
        if not usage_store.set_source_label(conn, req.source_id, req.label):
            raise HTTPException(status_code=404, detail=f"上报来源 {req.source_id} 不存在")
        conn.commit()
    return {"ok": True}


@protected.post("/usage-sources/{source_id}/dismiss-stale")
async def dismiss_usage_source_stale(source_id: str):
    """Silence the stale alert for a usage-reporting machine until it reports again."""
    try:
        with closing_conn() as conn:
            found = usage_store.dismiss_stale_source(
                conn, source_id, datetime.now().astimezone().isoformat()
            )
            conn.commit()
    except Exception as e:
        logger.error("admin dismiss stale source failed: %s", e)
        raise HTTPException(status_code=500, detail=str(e))
    if not found:
        raise HTTPException(status_code=404, detail=f"上报来源 {source_id} 不存在")
    return {"ok": True}


@protected.post("/usage-sources/{source_id}/restore-stale")
async def restore_usage_source_stale(source_id: str):
    """Re-arm a previously silenced stale alert for a usage-reporting machine."""
    try:
        with closing_conn() as conn:
            found = usage_store.restore_stale_source(conn, source_id)
            conn.commit()
    except Exception as e:
        logger.error("admin restore stale source failed: %s", e)
        raise HTTPException(status_code=500, detail=str(e))
    if not found:
        raise HTTPException(status_code=404, detail=f"上报来源 {source_id} 不存在")
    return {"ok": True}


@protected.post("/usage-sources/{source_id}/hide")
async def hide_usage_source(source_id: str):
    """Hide a retired usage-reporting machine without affecting historical data."""
    try:
        with closing_conn() as conn:
            found = usage_store.hide_source(
                conn, source_id, datetime.now().astimezone().isoformat()
            )
            conn.commit()
    except Exception as e:
        logger.error("admin hide source failed: %s", e)
        raise HTTPException(status_code=500, detail=str(e))
    if not found:
        raise HTTPException(status_code=404, detail=f"上报来源 {source_id} 不存在")
    return {"ok": True}


@protected.post("/usage-sources/{source_id}/unhide")
async def unhide_usage_source(source_id: str):
    """Restore a previously hidden usage-reporting machine."""
    try:
        with closing_conn() as conn:
            found = usage_store.unhide_source(conn, source_id)
            conn.commit()
    except Exception as e:
        logger.error("admin unhide source failed: %s", e)
        raise HTTPException(status_code=500, detail=str(e))
    if not found:
        raise HTTPException(status_code=404, detail=f"上报来源 {source_id} 不存在")
    return {"ok": True}


class UsageEventsRollbackRequest(BaseModel):
    source_id: str
    dates: list[str] | None = None


@protected.post("/usage/events/rollback")
async def rollback_usage_events(req: UsageEventsRollbackRequest):
    """Undo event ingestion for one source (all dates when `dates` is null).

    Deletes matching `usage_event` rows, drops event-derived `usage_point`
    rows, and restores any archived legacy snapshot for each affected day.
    """
    if not (req.source_id or "").strip():
        raise HTTPException(status_code=400, detail="source_id is required")
    days: list[str] | None = None
    if req.dates is not None:
        days = []
        for raw in req.dates:
            if not isinstance(raw, str) or not _ROLLBACK_DATE_RE.fullmatch(raw):
                raise HTTPException(status_code=400, detail=f"invalid date: {raw!r}")
            try:
                days.append(datetime.strptime(raw, "%Y-%m-%d").date().isoformat())
            except ValueError:
                raise HTTPException(status_code=400, detail=f"invalid date: {raw!r}")
    try:
        with closing_conn() as conn:
            try:
                result = usage_store.rollback_events(conn, req.source_id, days)
            except KeyError:
                raise HTTPException(
                    status_code=404, detail=f"上报来源 {req.source_id} 不存在"
                )
            conn.commit()
    except HTTPException:
        raise
    except Exception as e:
        logger.error("admin rollback events failed: %s", e)
        raise HTTPException(status_code=500, detail=str(e))
    return result


@protected.get("/usage/events/coverage", response_model=UsageEventCoverageResponse)
async def get_usage_events_coverage(source_id: str | None = None):
    """Per-source legacy/event coverage, plus per-day detail for one source."""
    selected = source_id if (source_id and source_id.strip()) else None
    try:
        with closing_conn() as conn:
            payload = usage_store.get_event_coverage(conn, source_id=selected)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"上报来源 {selected} 不存在")
    except Exception as e:
        logger.error("admin event coverage failed: %s", e)
        raise HTTPException(status_code=500, detail=str(e))
    return UsageEventCoverageResponse(**payload)


# ── agent distribution & enrollment ───────────────────────────


def _get_agent_release_service() -> agent_releases.AgentReleaseService:
    from . import web  # lazy: web imports admin_api at import time

    return agent_releases.get_release_service(web.resolve_usage_db_path())


def _build_agent_settings_response(conn, settings: dict[str, Any]) -> dict[str, Any]:
    svc = _get_agent_release_service()
    status = svc.get_cached_status(settings)
    secret, _ = config_store.get_push_auth(conn)
    return {
        "public_base_url": settings["public_base_url"],
        "github_repo": settings["github_repo"],
        "desired_agent_version": settings["desired_agent_version"],
        "desired_tokscale_version": settings["desired_tokscale_version"],
        "auto_update_enabled": bool(settings["auto_update_enabled"]),
        "resolved_agent_version": status["resolved_agent_version"],
        "resolved_tokscale_version": status["resolved_tokscale_version"],
        "manifest_cached_at": status["manifest_cached_at"],
        "manifest_error": status["manifest_error"],
        "push_auth_configured": bool(secret),
    }


@protected.get("/agent/settings")
async def get_agent_settings():
    with closing_conn() as conn:
        settings = config_store.get_agent_settings(conn)
        return _build_agent_settings_response(conn, settings)


@protected.put("/agent/settings")
async def put_agent_settings(req: AgentSettingsRequest):
    with closing_conn() as conn:
        before = config_store.get_agent_settings(conn)
        try:
            updated = config_store.set_agent_settings(
                conn,
                public_base_url=req.public_base_url,
                github_repo=req.github_repo,
                desired_agent_version=req.desired_agent_version,
                desired_tokscale_version=req.desired_tokscale_version,
                auto_update_enabled=req.auto_update_enabled,
            )
        except ValueError as e:
            raise HTTPException(status_code=422, detail=str(e))

        upstream_changed = (
            before["github_repo"] != updated["github_repo"]
            or before["desired_agent_version"] != updated["desired_agent_version"]
            or before["desired_tokscale_version"] != updated["desired_tokscale_version"]
        )
        if upstream_changed:
            _get_agent_release_service().clear_cache()

        return _build_agent_settings_response(conn, updated)


@protected.post("/agent/refresh-manifest")
async def refresh_agent_manifest():
    with closing_conn() as conn:
        settings = config_store.get_agent_settings(conn)
    svc = _get_agent_release_service()
    await svc.refresh_metadata(settings, force=True)
    with closing_conn() as conn:
        return _build_agent_settings_response(conn, settings)


@protected.post("/agent/enroll-token")
async def create_agent_enroll_token(req: EnrollTokenRequest, request: Request):
    with closing_conn() as conn:
        try:
            minted = config_store.create_enroll_token(
                conn,
                source_id=req.source_id,
                source_label=req.source_label,
                ttl_seconds=req.ttl_seconds,
                max_uses=req.max_uses,
            )
        except ValueError as e:
            raise HTTPException(status_code=422, detail=str(e))
        settings = config_store.get_agent_settings(conn)

    base_url = agent_scripts.resolve_public_base_url(
        request, str(settings["public_base_url"])
    )
    return {
        "token": minted["token"],
        "expires_at": minted["expires_at"],
        "max_uses": minted["max_uses"],
        "source_id": minted["source_id"],
        "source_label": minted["source_label"],
        "commands": agent_scripts.build_install_commands(base_url, str(minted["token"])),
    }


# ── model aliases ─────────────────────────────────────────────

@protected.get("/aliases")
async def get_aliases():
    with closing_conn() as conn:
        return {"model_aliases": config_store.get_aliases(conn)}


@protected.put("/aliases")
async def put_aliases(req: AliasesRequest):
    with closing_conn() as conn:
        try:
            config_store.replace_aliases(conn, req.model_aliases)
        except ValueError as e:
            raise HTTPException(status_code=422, detail=str(e))
    return {"ok": True}


# ── model prices ──────────────────────────────────────────────

PRICE_WINDOW_DAYS = 90


def _price_rows(
    usage: list[tuple[str, int]],
    overrides: dict[str, dict],
    price_of,
    hidden: set[str] | list[str] = (),
) -> list[dict]:
    """Rows for the price panel: unpriced-in-window ∪ already-overridden ∪ hidden.

    Usage-derived rows keep their busiest-first order; overrides and hidden ids
    with no usage in the window are appended (id-sorted, zero tokens) so every
    override or hidden entry stays visible and reversible even after upstream
    learns the model or usage ages out.
    """
    hidden_set = {
        m.strip().lower() for m in hidden if isinstance(m, str) and m.strip()
    }
    rows: list[dict] = []
    seen: set[str] = set()
    for model_id, total in usage:
        key = model_id.strip().lower()
        if key in seen:
            continue
        if key not in overrides and key not in hidden_set and price_of(model_id) is not None:
            continue
        seen.add(key)
        price = overrides.get(key)
        rows.append({
            "model_id": model_id,
            "total_tokens": total,
            "price": price,
            "hidden": (key in hidden_set) and (price is None),
        })
    for key in sorted(overrides):
        if key not in seen:
            seen.add(key)
            rows.append({
                "model_id": key, "total_tokens": 0,
                "price": overrides[key], "hidden": False,
            })
    for key in sorted(hidden_set):
        if key not in seen:
            seen.add(key)
            rows.append({
                "model_id": key, "total_tokens": 0,
                "price": None, "hidden": True,
            })
    return rows


@protected.get("/model-prices")
async def get_model_prices():
    """Models that need a manual price, plus every price already entered.

    While the pricing data is not ready, "upstream has no price" is true for
    everything, so the list would be garbage — report `pricing_ready: false`
    and let the panel ask the user to refresh later.
    """
    from . import web  # lazy: web imports admin_api at import time

    service = web._pricing_service
    empty = {
        "window_days": PRICE_WINDOW_DAYS, "pricing_ready": False, "models": [],
    }
    if service is None:
        return empty
    await service.ensure_ready()  # bounded wait; never raises
    if not service.ready:
        return empty

    with closing_conn() as conn:
        overrides = config_store.get_prices(conn)
        hidden = config_store.get_hidden_price_models(conn)
        usage = usage_store.list_raw_model_usage(conn, PRICE_WINDOW_DAYS)
    return {
        "window_days": PRICE_WINDOW_DAYS,
        "pricing_ready": True,
        "models": _price_rows(usage, overrides, service.price_for, hidden),
    }


@protected.put("/model-prices")
async def put_model_prices(req: ModelPricesRequest):
    with closing_conn() as conn:
        try:
            config_store.replace_prices(conn, req.model_prices)
        except ValueError as e:
            raise HTTPException(status_code=422, detail=str(e))
    return {"ok": True}


@protected.put("/model-prices/hidden")
async def put_hidden_price_models(req: HiddenPriceModelsRequest):
    with closing_conn() as conn:
        try:
            normalized = config_store.replace_hidden_price_models(conn, req.hidden_models)
        except ValueError as e:
            raise HTTPException(status_code=422, detail=str(e))
    return {"ok": True, "hidden_models": normalized}


# ── push auth ─────────────────────────────────────────────────

@protected.get("/push-auth")
async def get_push_auth():
    with closing_conn() as conn:
        secret, enforce = config_store.get_push_auth(conn)
    return {"push_auth_secret": mask_secret(secret), "enforce_push_auth": enforce}


@protected.get("/push-auth/secret")
async def get_push_auth_secret():
    with closing_conn() as conn:
        secret, _ = config_store.get_push_auth(conn)
    return {"push_auth_secret": secret}


@protected.put("/push-auth")
async def put_push_auth(req: PushAuthRequest):
    with closing_conn() as conn:
        config_store.set_push_auth(conn, req.push_auth_secret, req.enforce_push_auth)
    return {"ok": True}


# ── display settings ──────────────────────────────────────────

@protected.get("/display-settings")
async def get_display_settings():
    with closing_conn() as conn:
        return {"push_card_ttl_hours": config_store.get_push_card_ttl(conn)}


@protected.put("/display-settings")
async def put_display_settings(req: DisplaySettingsRequest):
    with closing_conn() as conn:
        try:
            config_store.set_push_card_ttl(conn, req.push_card_ttl_hours)
        except ValueError as e:
            raise HTTPException(status_code=422, detail=str(e))
    return {"ok": True}


# ── export / import ───────────────────────────────────────────

@protected.get("/export")
async def export_config():
    """Full config as JSON, including plaintext credentials. The admin
    password hash is never part of it."""
    with closing_conn() as conn:
        return config_store.export_config(conn)


@protected.post("/import")
async def import_config(payload: dict):
    with closing_conn() as conn:
        try:
            config_store.import_config(conn, payload)
        except config_store.ImportValidationError as e:
            raise HTTPException(
                status_code=422,
                detail={"message": "导入配置校验失败，未写入任何内容", "errors": e.errors},
            )
        except ValueError as e:
            raise HTTPException(status_code=422, detail=str(e))
    return {"ok": True}


# ── connection test ───────────────────────────────────────────

TEST_TIMEOUT_SECONDS = 15


async def _run_fetch_test(cfg: V2InstanceConfig):
    """Build a throwaway provider and run one full fetch cycle.

    Nothing is written to the DB and nothing enters the runtime cache;
    monkeypatched wholesale in tests.
    """
    provider = build_fetch_provider("connection-test", cfg)
    provider.authenticate()
    raw = await provider.fetch_usage()
    return provider.parse_usage(raw)


@protected.post("/instances/test")
async def test_instance(req: TestConnectionRequest):
    t = provider_types.get_type(req.type)
    if t is None:
        raise HTTPException(status_code=422, detail=f"未知类型 {req.type}")
    if req.mode not in t.modes:
        raise HTTPException(
            status_code=422, detail=f"类型 {req.type} 不支持 {req.mode} 模式"
        )

    if req.mode == "push":
        with closing_conn() as conn:
            secret, _ = config_store.get_push_auth(conn)
        model = get_push_request_model(req.type)
        instance_id = req.instance_id or "{instance_id}"
        return {
            "ok": True,
            "push": {
                "url": f"/api/push/v2/{instance_id}",
                "push_auth_configured": bool(secret),
                "payload_schema": model.model_json_schema() if model else None,
            },
        }

    try:
        cfg = V2InstanceConfig(
            type=req.type, mode="fetch", label="连接测试", **req.credentials
        )
        _validate_instance("connection-test", cfg)
    except Exception as e:
        raise HTTPException(status_code=422, detail=str(e))

    try:
        parsed = await asyncio.wait_for(_run_fetch_test(cfg), timeout=TEST_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        return {"ok": False, "error": f"测试超时（{TEST_TIMEOUT_SECONDS} 秒）"}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}

    return {
        "ok": True,
        "summary": {
            "membership_level": parsed.membership_level,
            "limits": [
                f"{lim.duration} {lim.time_unit}：{lim.used}/{lim.limit}"
                for lim in parsed.limits
            ],
            "balances": dict(parsed.balances),
        },
    }
