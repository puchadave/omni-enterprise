"""Direct LLM provider management (ChatGPT / OpenAI & Google Gemini),
live connection testing, OmniRoute upstream/combo sync, and direct fallback resolution.
"""
from __future__ import annotations

import logging
import os
import time
from typing import Any

import httpx

from database import get_setting, is_masked_secret, mask_secret, set_setting

logger = logging.getLogger(__name__)

PROVIDER_SPECS: dict[str, dict[str, str]] = {
    "openai": {
        "label": "ChatGPT (OpenAI)",
        "env_prefix": "OPENAI",
        "default_base_url": "https://api.openai.com/v1",
        "default_model_default": "gpt-4o",
        "default_model_fast": "gpt-4o-mini",
        "omniroute_provider": "openai",
        "omniroute_name": "OMNI-CORE OpenAI",
    },
    "gemini": {
        "label": "Google Gemini",
        "env_prefix": "GEMINI",
        "default_base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
        "default_model_default": "gemini-2.5-pro",
        "default_model_fast": "gemini-2.5-flash",
        "omniroute_provider": "gemini",
        "omniroute_name": "OMNI-CORE Gemini",
    },
}


def _coerce_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "y", "on"}


def _validate_provider(provider: str) -> str:
    norm = str(provider or "").strip().lower()
    if norm not in PROVIDER_SPECS:
        raise ValueError(f"Unbekannter Provider: {provider}")
    return norm


def _setting_keys(provider: str) -> dict[str, str]:
    p = _validate_provider(provider)
    return {
        "enabled": f"{p}_enabled",
        "api_key": f"{p}_api_key",
        "base_url": f"{p}_base_url",
        "model_default": f"{p}_model_default",
        "model_fast": f"{p}_model_fast",
        "test_status": f"{p}_test_status",
        "last_error": f"{p}_last_error",
        "last_latency_ms": f"{p}_last_latency_ms",
        "models_count": f"{p}_models_count",
    }


async def _read_setting_or_env(setting_key: str, env_key: str, default: str = "") -> str:
    val = await get_setting(setting_key)
    if val is not None and str(val).strip() != "":
        return str(val).strip()
    env_val = os.getenv(env_key)
    if env_val is not None and str(env_val).strip() != "":
        return str(env_val).strip()
    return default


async def get_provider_config(provider: str, *, reveal_secret: bool = False) -> dict[str, Any]:
    """Load effective provider configuration with masked API key by default."""
    p = _validate_provider(provider)
    spec = PROVIDER_SPECS[p]
    keys = _setting_keys(p)
    env_prefix = spec["env_prefix"]

    enabled_raw = await _read_setting_or_env(keys["enabled"], f"{env_prefix}_ENABLED", "false")
    enabled = _coerce_bool(enabled_raw, default=False)
    base_url = (await _read_setting_or_env(keys["base_url"], f"{env_prefix}_BASE_URL", spec["default_base_url"])).rstrip("/")
    model_default = await _read_setting_or_env(keys["model_default"], f"{env_prefix}_MODEL_DEFAULT", spec["default_model_default"])
    model_fast = await _read_setting_or_env(keys["model_fast"], f"{env_prefix}_MODEL_FAST", spec["default_model_fast"])
    api_key = await _read_setting_or_env(keys["api_key"], f"{env_prefix}_API_KEY", "")

    test_status = (await get_setting(keys["test_status"]) or "").strip()
    last_error = (await get_setting(keys["last_error"]) or "").strip()
    latency_raw = (await get_setting(keys["last_latency_ms"]) or "").strip()
    models_raw = (await get_setting(keys["models_count"]) or "").strip()

    has_api_key = bool(api_key)
    if test_status in {"connected", "error", "not_configured"}:
        effective_status = test_status if (has_api_key or test_status == "error") else "not_configured"
    else:
        effective_status = "configured" if (enabled and has_api_key) else "not_configured"

    cfg: dict[str, Any] = {
        "provider": p,
        "label": spec["label"],
        "enabled": enabled,
        "base_url": base_url,
        "model_default": model_default,
        "model_fast": model_fast,
        "has_api_key": has_api_key,
        "api_key_masked": mask_secret(api_key),
        "status": effective_status,
        "last_error": last_error,
        "last_latency_ms": int(latency_raw) if latency_raw.isdigit() else None,
        "models_count": int(models_raw) if models_raw.isdigit() else None,
    }
    if reveal_secret:
        cfg["api_key"] = api_key
    return cfg


async def get_all_providers_status() -> dict[str, dict[str, Any]]:
    """Return masked configuration & status for all direct LLM providers."""
    return {p: await get_provider_config(p, reveal_secret=False) for p in PROVIDER_SPECS}


async def save_provider_config(provider: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Persist provider configuration, keeping existing API keys if incoming field is empty/masked."""
    p = _validate_provider(provider)
    spec = PROVIDER_SPECS[p]
    keys = _setting_keys(p)

    if "enabled" in payload:
        enabled_val = "true" if _coerce_bool(payload.get("enabled"), default=False) else "false"
        await set_setting(keys["enabled"], enabled_val, is_secret=False)

    if "base_url" in payload and payload.get("base_url") is not None:
        base_url = str(payload.get("base_url") or "").strip().rstrip("/") or spec["default_base_url"]
        await set_setting(keys["base_url"], base_url, is_secret=False)

    if "model_default" in payload and payload.get("model_default") is not None:
        model_default = str(payload.get("model_default") or "").strip() or spec["default_model_default"]
        await set_setting(keys["model_default"], model_default, is_secret=False)

    if "model_fast" in payload and payload.get("model_fast") is not None:
        model_fast = str(payload.get("model_fast") or "").strip() or spec["default_model_fast"]
        await set_setting(keys["model_fast"], model_fast, is_secret=False)

    incoming_key = payload.get("api_key")
    if incoming_key is not None:
        stripped = str(incoming_key).strip()
        if stripped and not is_masked_secret(stripped):
            await set_setting(keys["api_key"], stripped, is_secret=True)

    return await get_provider_config(p, reveal_secret=False)


def _extract_models(data: Any) -> list[str]:
    raw = data.get("data") if isinstance(data, dict) else data
    if not isinstance(raw, list):
        raw = data.get("models") if isinstance(data, dict) and isinstance(data.get("models"), list) else []
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if isinstance(item, str):
            mid = item.strip()
        elif isinstance(item, dict):
            mid = str(item.get("id") or item.get("model") or item.get("name") or "").strip()
        else:
            continue
        if mid and mid not in seen:
            seen.add(mid)
            out.append(mid)
    out.sort(key=str.lower)
    return out


async def _persist_test_result(provider: str, status: str, latency_ms: int | None, models_count: int, error: str = "") -> None:
    keys = _setting_keys(provider)
    try:
        await set_setting(keys["test_status"], status, is_secret=False)
        await set_setting(keys["last_error"], error[:300], is_secret=False)
        await set_setting(keys["last_latency_ms"], str(latency_ms if latency_ms is not None else ""), is_secret=False)
        await set_setting(keys["models_count"], str(models_count), is_secret=False)
    except Exception:
        logger.debug("Could not persist test status for provider=%s", provider)


async def test_provider_connection(
    provider: str,
    *,
    api_key: str | None = None,
    base_url: str | None = None,
    model: str | None = None,
    timeout: float = 15.0,
    client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """Actively test provider reachability and authentication via /models (with minimal completion fallback)."""
    p = _validate_provider(provider)
    saved = await get_provider_config(p, reveal_secret=True)

    incoming_key = str(api_key or "").strip()
    eff_key = incoming_key if (incoming_key and not is_masked_secret(incoming_key)) else str(saved.get("api_key") or "").strip()
    eff_base = (str(base_url or "").strip() or str(saved.get("base_url") or "")).rstrip("/")
    eff_model = str(model or "").strip() or str(saved.get("model_fast") or saved.get("model_default") or "")

    if not eff_key:
        await _persist_test_result(p, "not_configured", None, 0, "Kein API-Schlüssel konfiguriert.")
        return {
            "status": "not_configured",
            "ok": False,
            "provider": p,
            "latency_ms": 0,
            "models": [],
            "models_count": 0,
            "has_api_key": False,
            "api_key_masked": "",
            "message": "Nicht konfiguriert: Bitte zuerst einen API-Schlüssel eintragen.",
        }

    headers = {"Authorization": f"Bearer {eff_key}", "Content-Type": "application/json"}
    started = time.monotonic()

    async def _run(http_client: httpx.AsyncClient) -> dict[str, Any]:
        models: list[str] = []
        resp = await http_client.get(f"{eff_base}/models", headers=headers)
        if resp.status_code == 200:
            try:
                models = _extract_models(resp.json())
            except Exception:
                models = []
            latency_ms = int((time.monotonic() - started) * 1000)
            await _persist_test_result(p, "connected", latency_ms, len(models), "")
            return {
                "status": "connected",
                "ok": True,
                "provider": p,
                "latency_ms": latency_ms,
                "models": models[:100],
                "models_count": len(models),
                "has_api_key": True,
                "api_key_masked": mask_secret(eff_key),
                "message": f"Verbunden ({len(models)} Modelle, {latency_ms} ms)",
            }

        if resp.status_code in {404, 405} and eff_model:
            comp_resp = await http_client.post(
                f"{eff_base}/chat/completions",
                headers=headers,
                json={"model": eff_model, "messages": [{"role": "user", "content": "ping"}], "max_tokens": 1},
            )
            latency_ms = int((time.monotonic() - started) * 1000)
            if comp_resp.status_code == 200:
                await _persist_test_result(p, "connected", latency_ms, 1, "")
                return {
                    "status": "connected",
                    "ok": True,
                    "provider": p,
                    "latency_ms": latency_ms,
                    "models": [eff_model],
                    "models_count": 1,
                    "has_api_key": True,
                    "api_key_masked": mask_secret(eff_key),
                    "message": f"Verbunden via Completion ({eff_model}, {latency_ms} ms)",
                }
            resp = comp_resp

        latency_ms = int((time.monotonic() - started) * 1000)
        err_detail = f"HTTP {resp.status_code}"
        try:
            body = resp.json()
            if isinstance(body, dict):
                err_obj = body.get("error")
                if isinstance(err_obj, dict) and err_obj.get("message"):
                    err_detail = f"HTTP {resp.status_code}: {str(err_obj['message'])[:180]}"
                elif isinstance(err_obj, str):
                    err_detail = f"HTTP {resp.status_code}: {err_obj[:180]}"
        except Exception:
            pass
        await _persist_test_result(p, "error", latency_ms, 0, err_detail)
        return {
            "status": "error",
            "ok": False,
            "provider": p,
            "latency_ms": latency_ms,
            "models": [],
            "models_count": 0,
            "has_api_key": True,
            "api_key_masked": mask_secret(eff_key),
            "error": err_detail,
            "message": f"Verbindungsfehler: {err_detail}",
        }

    try:
        if client is not None:
            return await _run(client)
        async with httpx.AsyncClient(timeout=timeout) as owned:
            return await _run(owned)
    except Exception as exc:
        latency_ms = int((time.monotonic() - started) * 1000)
        err_msg = str(exc).replace(eff_key, "***")[:220]
        await _persist_test_result(p, "error", latency_ms, 0, err_msg)
        return {
            "status": "error",
            "ok": False,
            "provider": p,
            "latency_ms": latency_ms,
            "models": [],
            "models_count": 0,
            "has_api_key": True,
            "api_key_masked": mask_secret(eff_key),
            "error": err_msg,
            "message": f"Verbindung fehlgeschlagen: {err_msg}",
        }


async def resolve_direct_fallback_providers() -> list[dict[str, Any]]:
    """Return active direct providers (OpenAI / Gemini) configured with valid credentials."""
    providers: list[dict[str, Any]] = []
    for p in ("openai", "gemini"):
        try:
            cfg = await get_provider_config(p, reveal_secret=True)
        except Exception:
            spec = PROVIDER_SPECS[p]
            env_prefix = spec["env_prefix"]
            cfg = {
                "provider": p,
                "enabled": _coerce_bool(os.getenv(f"{env_prefix}_ENABLED"), False),
                "api_key": (os.getenv(f"{env_prefix}_API_KEY") or "").strip(),
                "base_url": (os.getenv(f"{env_prefix}_BASE_URL") or spec["default_base_url"]).strip().rstrip("/"),
                "model_default": (os.getenv(f"{env_prefix}_MODEL_DEFAULT") or spec["default_model_default"]).strip(),
                "model_fast": (os.getenv(f"{env_prefix}_MODEL_FAST") or spec["default_model_fast"]).strip(),
            }
        if cfg.get("enabled") and str(cfg.get("api_key") or "").strip():
            providers.append(
                {
                    "provider": p,
                    "base_url": str(cfg["base_url"]).rstrip("/"),
                    "api_key": str(cfg["api_key"]).strip(),
                    "model_default": str(cfg["model_default"]).strip(),
                    "model_fast": str(cfg["model_fast"]).strip(),
                }
            )
    return providers


async def _resolve_omniroute_target(omniroute_url: str | None = None, omniroute_api_key: str | None = None) -> tuple[str, str]:
    url = (
        omniroute_url
        or await get_setting("omniroute_url")
        or await get_setting("omni_route_base_url")
        or os.getenv("OMNIROUTE_BASE_URL")
        or os.getenv("OMNIROUTE_URL")
        or os.getenv("OMNI_ROUTE_URL")
        or ""
    ).strip()
    key = (
        omniroute_api_key
        or await get_setting("omniroute_api_key")
        or await get_setting("omni_route_api_key")
        or os.getenv("OMNIROUTE_API_KEY")
        or os.getenv("OMNI_ROUTE_API_KEY")
        or ""
    ).strip()
    return url, key


async def sync_providers_to_omniroute(
    *,
    omniroute_url: str | None = None,
    omniroute_api_key: str | None = None,
    client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """Synchronize enabled OpenAI/Gemini upstream keys and omnicore-auto-combos against OmniRoute."""
    from services.omniroute_provisioner import normalize_mgmt_base, normalize_v1_base, provision_omniroute_combos

    url, key = await _resolve_omniroute_target(omniroute_url, omniroute_api_key)
    if not url:
        return {
            "status": "not_configured",
            "providers": {},
            "combos": {"status": "not_configured", "combos_total": 0},
            "error": "OMNIROUTE_BASE_URL ist nicht konfiguriert.",
        }

    mgmt_base = normalize_mgmt_base(url)
    v1_base = normalize_v1_base(url)
    mgmt_token = (os.getenv("OMNIROUTE_MGMT_TOKEN") or key).strip()
    headers = {"Authorization": f"Bearer {mgmt_token}", "Content-Type": "application/json"}

    provider_results: dict[str, Any] = {}

    async def _run(http_client: httpx.AsyncClient) -> dict[str, Any]:
        existing_conns: list[dict[str, Any]] = []
        try:
            resp = await http_client.get(f"{mgmt_base}/api/providers", headers=headers)
            resp.raise_for_status()
            data = resp.json()
            raw = data.get("connections") if isinstance(data, dict) else data
            if isinstance(raw, list):
                existing_conns = [c for c in raw if isinstance(c, dict)]
        except Exception as exc:
            logger.warning("OmniRoute upstream provider listing failed: %s", exc)
            return {
                "status": "error",
                "omniroute_url": v1_base,
                "providers": {},
                "combos": {"status": "error", "combos_total": 0},
                "error": f"OmniRoute nicht erreichbar: {exc}",
            }

        for p, spec in PROVIDER_SPECS.items():
            cfg = await get_provider_config(p, reveal_secret=True)
            api_key_val = str(cfg.get("api_key") or "").strip()
            enabled = bool(cfg.get("enabled"))
            if not api_key_val or not enabled:
                provider_results[p] = {"action": "skipped", "reason": "disabled_or_no_key"}
                continue

            target_provider = spec["omniroute_provider"]
            match = next(
                (
                    c
                    for c in existing_conns
                    if str(c.get("provider") or "").lower() == target_provider
                    and (
                        str(c.get("name") or "") == spec["omniroute_name"]
                        or len([x for x in existing_conns if str(x.get("provider") or "").lower() == target_provider]) == 1
                    )
                ),
                None,
            )
            payload = {
                "provider": target_provider,
                "apiKey": api_key_val,
                "name": spec["omniroute_name"],
                "priority": 1,
                "isActive": True,
                "defaultModel": cfg["model_default"],
                "providerSpecificData": {
                    "name": spec["omniroute_name"],
                    "baseUrl": cfg["base_url"],
                    "modelDefault": cfg["model_default"],
                    "modelFast": cfg["model_fast"],
                },
            }
            try:
                if match and match.get("id"):
                    up = await http_client.put(f"{mgmt_base}/api/providers/{match['id']}", headers=headers, json=payload)
                    if up.status_code == 405:
                        up = await http_client.patch(f"{mgmt_base}/api/providers/{match['id']}", headers=headers, json=payload)
                    up.raise_for_status()
                    provider_results[p] = {"action": "updated", "provider": target_provider, "id": str(match["id"])}
                else:
                    cr = await http_client.post(f"{mgmt_base}/api/providers", headers=headers, json=payload)
                    cr.raise_for_status()
                    created_data = cr.json() if cr.content else {}
                    cid = str((created_data.get("connection") or created_data).get("id") or "")
                    provider_results[p] = {"action": "created", "provider": target_provider, "id": cid}
            except Exception as exc:
                safe_err = str(exc).replace(api_key_val, "***")[:220]
                logger.warning("OmniRoute provider sync failed for %s: %s", p, safe_err)
                provider_results[p] = {"action": "failed", "provider": target_provider, "error": safe_err}

        cfg_path = await get_setting("omniroute_combo_config_path") or None
        combo_summary = await provision_omniroute_combos(
            omniroute_url=v1_base,
            api_key=key,
            mgmt_token=mgmt_token,
            config_path=cfg_path,
            client=http_client,
        )
        combo_dict = combo_summary.to_dict()
        overall = "ok"
        if combo_dict.get("status") == "error" or any(v.get("action") == "failed" for v in provider_results.values()):
            overall = "partial"
        return {
            "status": overall,
            "omniroute_url": v1_base,
            "providers": provider_results,
            "combos": combo_dict,
        }

    if client is not None:
        return await _run(client)
    async with httpx.AsyncClient(timeout=20.0) as owned:
        return await _run(owned)
