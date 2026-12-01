"""Idempotenter OmniRoute-Combo-Provisioner.

Lädt die Combo-Konfiguration (`omnicore-auto-combos.json`), fragt aktive Provider
und verfügbare Modelle aus OmniRoute ab, bildet jede Combo auf *tatsächlich
verfügbare* Provider-Modelle ab (Prioritäts-Kaskade + Fallbacks) und legt/aktualisiert
alle Combos idempotent über die OmniRoute-Verwaltungs-API an.

Bedienbar als:
- Library:  ``await provision_omniroute_combos(...)``
- CLI:      ``python -m services.omniroute_provisioner --omniroute-url ...``
- Startup-Hook aus ``main.configure_omniroute``
- UI-„Aktualisieren“-Aktion ``/api/omniroute/sync-combos`` (+ ``/api/omniroute/gateway/models``)

Keine Secrets werden geloggt. Auth über ``OMNIROUTE_API_KEY`` /
``OMNIROUTE_MGMT_TOKEN`` bzw. ``--credentials-file`` (z. B.
``/root/.omni-enterprise-credentials.txt``).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

import httpx

logger = logging.getLogger(__name__)

DEFAULT_CONFIG_FILENAME = "omnicore-auto-combos.json"
DEFAULT_CONFIG_RELATIVE = os.path.join("config", "omniroute", DEFAULT_CONFIG_FILENAME)
DEFAULT_OMNIROUTE_URL = "http://192.168.178.254:20128"

# Von OmniRoute unterstützte Combo-Routing-Strategien (empirisch verifiziert).
VALID_STRATEGIES: frozenset[str] = frozenset(
    {
        "priority",
        "round-robin",
        "auto",
        "cost-optimized",
        "lkgp",
        "fusion",
        "pipeline",
        "headroom",
        "context-optimized",
        "cache-optimized",
        "random",
        "weighted",
    }
)

# Mapping ungültiger/älterer Strategienamen auf unterstützte Werte (Härting).
STRATEGY_ALIASES: dict[str, str] = {
    "lkgp": "lkgp",
    "last-known-good": "lkgp",
    "least-known-good-provider": "lkgp",
    "smart": "lkgp",
    "score": "lkgp",
    "scored": "lkgp",
    "quality": "lkgp",
    "rules": "priority",
    "rule": "priority",
    "sla-aware": "priority",
    "latency": "priority",
    "fast": "priority",
    "speed": "priority",
    "priority": "priority",
    "ordered": "priority",
    "cascade": "priority",
    "fallback": "priority",
    "cost": "cost-optimized",
    "cost-optimized": "cost-optimized",
    "cheap": "cost-optimized",
    "thrifty": "cost-optimized",
    "budget": "cost-optimized",
    "auto": "auto",
    "fusion": "fusion",
    "multi-model": "fusion",
    "panel": "fusion",
    "pipeline": "pipeline",
    "headroom": "headroom",
    "quota": "headroom",
    "context-optimized": "context-optimized",
    "long-context": "context-optimized",
    "cache-optimized": "cache-optimized",
    "cache": "cache-optimized",
    "round-robin": "round-robin",
    "random": "random",
    "weighted": "weighted",
}

GLOBAL_FALLBACK_ALIASES: tuple[str, ...] = ("auto/smart", "auto", "auto/cheap")
RELIABLE_PROVIDER_MODELS: tuple[str, ...] = ("kilocode/openrouter/free", "copilot-web/copilot-pro")
ALIAS_MODEL_PREFIXES: tuple[str, ...] = ("auto/", "omnicore-", "omni-", "autocoding")
BUILTIN_ALIASES: frozenset[str] = frozenset(
    {
        "auto",
        "auto/smart",
        "auto/fast",
        "auto/cheap",
        "auto/coding",
        "auto/vision",
        "auto/offline",
        "auto/subscription",
        "auto/thrifty",
        "auto/lkgp",
        "auto/chaos",
        "auto/reasoning",
        "auto/pro-reasoning",
        "auto/best-reasoning",
        "autocoding",
    }
)


def normalize_strategy(strategy: str | None) -> str:
    """Map a routing strategy onto an OmniRoute-supported value."""
    if not strategy:
        return "priority"
    key = str(strategy).strip().lower()
    if key in VALID_STRATEGIES:
        return key
    mapped = STRATEGY_ALIASES.get(key)
    if mapped in VALID_STRATEGIES:
        return mapped
    return "priority"


def is_alias_model(model: str) -> bool:
    """True for OmniRoute built-in aliases / combos (not concrete provider models)."""
    m = (model or "").strip()
    if not m:
        return False
    if m in BUILTIN_ALIASES:
        return True
    return any(m.startswith(prefix) for prefix in ALIAS_MODEL_PREFIXES)


def normalize_v1_base(url: str) -> str:
    """Normalize an OmniRoute URL to a `.../v1` base."""
    base = (url or "").strip().rstrip("/")
    if not base:
        return base
    if base.endswith("/v1"):
        return base
    return base + "/v1"


def normalize_mgmt_base(url: str) -> str:
    """Derive the OmniRoute management base (root, without `/v1`, `/api`, `/api/v1`)."""
    base = (url or "").strip().rstrip("/")
    for suffix in ("/api/v1", "/v1", "/api"):
        if base.endswith(suffix):
            base = base[: -len(suffix)]
            break
    return base


def provider_id_for(model: str, explicit: str | None = None) -> str | None:
    """Derive a provider id for a model id (None for built-in aliases)."""
    if explicit:
        return str(explicit).strip() or None
    m = (model or "").strip()
    if not m or is_alias_model(m):
        return None
    if "/" in m:
        return m.split("/", 1)[0] or None
    return None


def default_config_path() -> Path:
    """Locate `omnicore-auto-combos.json` across dev/prod layouts."""
    env = os.getenv("OMNIROUTE_COMBO_CONFIG")
    candidates: list[Path] = []
    if env:
        candidates.append(Path(env))
    candidates.append(Path("/app") / DEFAULT_CONFIG_RELATIVE)
    candidates.append(Path.cwd() / DEFAULT_CONFIG_RELATIVE)
    candidates.append(Path(__file__).resolve().parent.parent / DEFAULT_CONFIG_RELATIVE)
    candidates.append(Path(__file__).resolve().parent.parent / "config" / "omniroute" / DEFAULT_CONFIG_FILENAME)
    for cand in candidates:
        if cand.is_file():
            return cand
    return candidates[0] if candidates else Path(DEFAULT_CONFIG_RELATIVE)


def validate_combo_config(data: Any) -> dict[str, Any]:
    """Validate and normalize a combo-config document."""
    if not isinstance(data, dict):
        raise ValueError("Combo-Config muss ein JSON-Objekt sein.")
    combos = data.get("combos")
    if not isinstance(combos, list) or not combos:
        raise ValueError("Combo-Config enthält keine 'combos'.")
    seen: set[str] = set()
    for idx, combo in enumerate(combos):
        if not isinstance(combo, dict):
            raise ValueError(f"Combo #{idx} ist kein Objekt.")
        name = str(combo.get("name") or "").strip()
        if not name:
            raise ValueError(f"Combo #{idx} hat keinen 'name'.")
        if name in seen:
            raise ValueError(f"Doppelter Combo-Name: {name}")
        seen.add(name)
        combo["name"] = name
        combo["strategy"] = normalize_strategy(combo.get("strategy"))
    return data


def load_combo_config(path: str | os.PathLike[str] | None = None) -> dict[str, Any]:
    """Load + validate the combo configuration from disk."""
    cfg_path = Path(path) if path else default_config_path()
    if not cfg_path.is_file():
        # tolerate relative paths / missing entries -> fall back to discovery
        fallback = default_config_path()
        if fallback.is_file():
            cfg_path = fallback
    raw = cfg_path.read_text(encoding="utf-8")
    data = json.loads(raw)
    return validate_combo_config(data)


def _ordered_unique(items: Iterable[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        v = str(item).strip()
        if not v or v in seen:
            continue
        seen.add(v)
        out.append(v)
    return out


def combo_preference_list(combo: dict[str, Any]) -> list[str]:
    """Ordered candidate model ids from explicit targets + `prefer`."""
    candidates: list[str] = []
    for target in combo.get("targets") or []:
        if isinstance(target, dict):
            model = str(target.get("model") or "").strip()
            if model:
                candidates.append(model)
        elif isinstance(target, str):
            candidates.append(target.strip())
    for model in combo.get("prefer") or []:
        if isinstance(model, str) and model.strip():
            candidates.append(model.strip())
    return _ordered_unique(candidates)


def resolve_combo_models(
    combo: dict[str, Any],
    available_ids: set[str],
    *,
    active_providers: set[str] | None = None,
    global_fallbacks: Iterable[str] = GLOBAL_FALLBACK_ALIASES,
    reliable_models: Iterable[str] = RELIABLE_PROVIDER_MODELS,
    max_models: int = 8,
) -> list[dict[str, Any]]:
    """Build an OmniRoute-native `models` list on *actually available* providers.

    Concrete provider models not present in `available_ids` are dropped. Built-in
    `auto/*`/combo aliases are kept verbatim. A reliable working provider model and
    global fallback aliases are appended to form a priority cascade.
    """
    active_providers = active_providers or set()
    ordered = combo_preference_list(combo)

    resolved: list[dict[str, Any]] = []
    seen_models: set[str] = set()

    def add_model(model: str, provider_id: str | None, weight: int) -> None:
        model = model.strip()
        if not model or model in seen_models:
            return
        seen_models.add(model)
        entry: dict[str, Any] = {"kind": "model", "model": model, "weight": weight}
        pid = provider_id_for(model, provider_id)
        if pid:
            entry["providerId"] = pid
        resolved.append(entry)

    concrete = [m for m in ordered if not is_alias_model(m)]
    aliases = [m for m in ordered if is_alias_model(m)]

    # 1) concrete provider models, filtered to what OmniRoute actually exposes,
    #    preferring providers that are active. Ranked order = priority cascade.
    ranked_concrete = sorted(
        concrete,
        key=lambda m: (
            0 if (provider_id_for(m) in active_providers or not active_providers) else 1,
            ordered.index(m),
        ),
    )
    for model in ranked_concrete:
        if model not in available_ids:
            continue
        add_model(model, None, weight=100)
        if len(resolved) >= max_models:
            break

    # 2) any explicitly referenced built-in aliases from targets/prefer
    for model in aliases:
        if len(resolved) >= max_models:
            break
        add_model(model, None, weight=10)

    # 3) reliable working provider models (if actually available) as concrete fallback
    for model in reliable_models:
        if len(resolved) >= max_models:
            break
        if model in available_ids or not available_ids:
            add_model(model, None, weight=5)

    # 4) global fallback aliases (provisioned separately / built-in)
    fallbacks = list(combo.get("fallbacks") if combo.get("fallbacks") is not None else list(global_fallbacks))
    for model in fallbacks:
        model = str(model).strip()
        if not model or model == combo["name"]:
            continue
        add_model(model, None, weight=1)

    # combo requires at least one model
    if not resolved:
        for model in list(global_fallbacks) + list(reliable_models) + ["auto"]:
            add_model(model, None, weight=1)
            if resolved:
                break

    # assign ids deterministically
    for i, entry in enumerate(resolved, start=1):
        prefix = combo["name"].replace("/", "-").replace("_", "-")
        safe_model = entry["model"].replace("/", "-").replace("_", "-").replace(":", "-")
        entry["id"] = f"{prefix}-model-{i}-{safe_model}"
    return resolved


def build_combo_payload(
    combo: dict[str, Any],
    available_ids: set[str],
    *,
    active_providers: set[str] | None = None,
    global_fallbacks: Iterable[str] = GLOBAL_FALLBACK_ALIASES,
    reliable_models: Iterable[str] = RELIABLE_PROVIDER_MODELS,
    routing_defaults: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Translate our combo schema into an OmniRoute-native combo payload."""
    strategy = normalize_strategy(combo.get("strategy"))
    models = resolve_combo_models(
        combo,
        available_ids,
        active_providers=active_providers,
        global_fallbacks=global_fallbacks,
        reliable_models=reliable_models,
    )
    base_config = dict(routing_defaults or {})
    base_config.update(combo.get("config") or {})
    base_config.setdefault("on_error", "next")
    base_config.setdefault("on_exhausted", "next")
    base_config.setdefault("fallback_strategy", combo.get("fallback_strategy") or "priority")
    base_config.setdefault("routerStrategy", strategy)
    ordered_models = [m["model"] for m in models]
    base_config["fallback_chain"] = ordered_models
    base_config["alias_fallbacks"] = [m["model"] for m in models if is_alias_model(m["model"])]
    base_config["description"] = combo.get("description") or ""
    base_config["use_cases"] = list(combo.get("use_cases") or [])
    base_config["source"] = "omnicore-auto-combos.json"
    return {
        "name": combo["name"],
        "models": models,
        "strategy": strategy,
        "config": base_config,
    }


@dataclass
class ComboSyncResult:
    name: str
    action: str  # created | updated | unchanged | failed | skipped
    strategy: str
    models: list[str]
    fallback_chain: list[str]
    provider_models: list[str]
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "action": self.action,
            "strategy": self.strategy,
            "models": self.models,
            "provider_models": self.provider_models,
            "fallback_chain": self.fallback_chain,
            "error": self.error,
        }


@dataclass
class SyncSummary:
    status: str
    omniroute_url: str
    combos_total: int
    combos_created: int = 0
    combos_updated: int = 0
    combos_unchanged: int = 0
    combos_failed: int = 0
    available_models: int = 0
    active_providers: int = 0
    results: list[ComboSyncResult] = field(default_factory=list)
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "omniroute_url": self.omniroute_url,
            "combos_total": self.combos_total,
            "combos_created": self.combos_created,
            "combos_updated": self.combos_updated,
            "combos_unchanged": self.combos_unchanged,
            "combos_failed": self.combos_failed,
            "available_models": self.available_models,
            "active_providers": self.active_providers,
            "results": [r.to_dict() for r in self.results],
            "error": self.error,
        }


async def fetch_available_models(client: httpx.AsyncClient, v1_base: str, headers: dict[str, str]) -> set[str]:
    """GET `/v1/models` -> set of available model ids."""
    resp = await client.get(f"{v1_base}/models", headers=headers)
    resp.raise_for_status()
    data = resp.json()
    raw = data.get("data") if isinstance(data, dict) else data
    ids: set[str] = set()
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, str):
                ids.add(item)
            elif isinstance(item, dict):
                mid = str(item.get("id") or item.get("model") or item.get("name") or "").strip()
                if mid:
                    ids.add(mid)
    return ids


async def fetch_active_providers(client: httpx.AsyncClient, mgmt_base: str, headers: dict[str, str]) -> set[str]:
    """GET `/api/providers` -> set of active provider ids (best-effort)."""
    try:
        resp = await client.get(f"{mgmt_base}/api/providers", headers=headers)
        resp.raise_for_status()
        data = resp.json()
    except Exception as exc:  # pragma: no cover - provider listing optional
        logger.warning("OmniRoute provider listing failed: %s", exc)
        return set()
    connections = data.get("connections") if isinstance(data, dict) else data
    providers: set[str] = set()
    if isinstance(connections, list):
        for conn in connections:
            if not isinstance(conn, dict):
                continue
            if conn.get("isActive") is False:
                continue
            name = str(conn.get("provider") or conn.get("id") or "").strip()
            if name:
                providers.add(name)
    return providers


async def list_existing_combos(client: httpx.AsyncClient, mgmt_base: str, headers: dict[str, str]) -> dict[str, dict[str, Any]]:
    """GET `/api/combos` -> name -> combo."""
    resp = await client.get(f"{mgmt_base}/api/combos", headers=headers)
    resp.raise_for_status()
    data = resp.json()
    combos = data.get("combos") if isinstance(data, dict) else data
    out: dict[str, dict[str, Any]] = {}
    if isinstance(combos, list):
        for combo in combos:
            if isinstance(combo, dict) and combo.get("name"):
                out[str(combo["name"])] = combo
    return out


def _norm_model_entry(m: dict[str, Any]) -> tuple[str, str | None]:
    model = str(m.get("model") or "")
    pid = m.get("providerId")
    if pid in (None, "", "auto") and is_alias_model(model):
        pid = "auto"
    if pid == "":
        pid = None
    return model, pid


def _combo_unchanged(existing: dict[str, Any], payload: dict[str, Any]) -> bool:
    """Cheap idempotency check: same strategy + same ordered model list."""
    if str(existing.get("strategy")) != payload["strategy"]:
        return False
    existing_models = [_norm_model_entry(m) for m in (existing.get("models") or []) if isinstance(m, dict)]
    new_models = [_norm_model_entry(m) for m in payload["models"]]
    return existing_models == new_models


async def upsert_combo(
    client: httpx.AsyncClient,
    mgmt_base: str,
    headers: dict[str, str],
    payload: dict[str, Any],
    existing: dict[str, dict[str, Any]],
) -> ComboSyncResult:
    name = payload["name"]
    model_names = [m["model"] for m in payload["models"]]
    provider_models = [m["model"] for m in payload["models"] if not is_alias_model(m["model"])]
    fallback_chain = model_names
    current = existing.get(name)
    try:
        if current and _combo_unchanged(current, payload):
            return ComboSyncResult(name, "unchanged", payload["strategy"], model_names, fallback_chain, provider_models)
        if current and current.get("id"):
            resp = await client.put(f"{mgmt_base}/api/combos/{current['id']}", headers=headers, json=payload)
            resp.raise_for_status()
            return ComboSyncResult(name, "updated", payload["strategy"], model_names, fallback_chain, provider_models)
        resp = await client.post(f"{mgmt_base}/api/combos", headers=headers, json=payload)
        resp.raise_for_status()
        return ComboSyncResult(name, "created", payload["strategy"], model_names, fallback_chain, provider_models)
    except Exception as exc:
        logger.warning("Combo '%s' konnte nicht synchronisiert werden: %s", name, exc)
        return ComboSyncResult(name, "failed", payload["strategy"], model_names, fallback_chain, provider_models, error=str(exc)[:300])


async def provision_omniroute_combos(
    *,
    omniroute_url: str | None = None,
    api_key: str | None = None,
    mgmt_token: str | None = None,
    config_path: str | os.PathLike[str] | None = None,
    timeout: float = 30.0,
    client: httpx.AsyncClient | None = None,
) -> SyncSummary:
    """Idempotently provision all combos from `omnicore-auto-combos.json`."""
    url = (omniroute_url or os.getenv("OMNIROUTE_URL") or DEFAULT_OMNIROUTE_URL).strip()
    key = api_key or os.getenv("OMNIROUTE_API_KEY") or ""
    token = mgmt_token or os.getenv("OMNIROUTE_MGMT_TOKEN") or key
    v1_base = normalize_v1_base(url)
    mgmt_base = normalize_mgmt_base(url)

    v1_headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    mgmt_headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

    try:
        config = load_combo_config(config_path)
    except Exception as exc:
        return SyncSummary(status="error", omniroute_url=v1_base, combos_total=0, error=f"Combo-Config konnte nicht geladen werden: {exc}")

    meta = config.get("meta") or {}
    global_fallbacks = meta.get("global_fallback_aliases") or meta.get("fallback_chain") or list(GLOBAL_FALLBACK_ALIASES)
    reliable_models = meta.get("reliable_provider_models") or list(RELIABLE_PROVIDER_MODELS)
    routing_defaults = meta.get("routing_defaults") or {}
    combos = config["combos"]

    summary = SyncSummary(status="ok", omniroute_url=v1_base, combos_total=len(combos))

    async def _run(http_client: httpx.AsyncClient) -> SyncSummary:
        try:
            available_ids = await fetch_available_models(http_client, v1_base, v1_headers)
        except Exception as exc:
            summary.status = "error"
            summary.error = f"Verfügbare Modelle konnten nicht geladen werden: {exc}"
            return summary
        summary.available_models = len(available_ids)

        active_providers = await fetch_active_providers(http_client, mgmt_base, mgmt_headers)
        summary.active_providers = len(active_providers)

        try:
            existing = await list_existing_combos(http_client, mgmt_base, mgmt_headers)
        except Exception as exc:
            summary.status = "error"
            summary.error = f"Bestehende Combos konnten nicht geladen werden: {exc}"
            return summary

        for combo in combos:
            payload = build_combo_payload(
                combo,
                available_ids,
                active_providers=active_providers,
                global_fallbacks=global_fallbacks,
                reliable_models=reliable_models,
                routing_defaults=routing_defaults,
            )
            result = await upsert_combo(http_client, mgmt_base, mgmt_headers, payload, existing)
            summary.results.append(result)
            if result.action == "created":
                summary.combos_created += 1
            elif result.action == "updated":
                summary.combos_updated += 1
            elif result.action == "unchanged":
                summary.combos_unchanged += 1
            elif result.action == "failed":
                summary.combos_failed += 1

        if summary.combos_failed:
            summary.status = "partial"
        return summary

    if client is not None:
        return await _run(client)
    async with httpx.AsyncClient(timeout=timeout) as owned:
        return await _run(owned)


def load_omniroute_credentials(path: str | os.PathLike[str]) -> dict[str, str]:
    """Parse `/root/.omni-enterprise-credentials.txt` (Markdown table) for OmniRoute.

    Returns non-secret ``url`` plus ``api_key``/``mgmt_token``. Never logs values.
    """
    p = Path(path)
    result: dict[str, str] = {}
    if not p.is_file():
        return result
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line.startswith("|"):
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if not cells:
            continue
        # table row: | OmniRoute | <url> | <user> | <auth> | <key> |
        if cells[0].lower() == "omniroute":
            if len(cells) >= 2 and cells[1] and cells[1] not in {"—", "-"}:
                result["url"] = cells[1].rstrip("/")
            key_cell = cells[4] if len(cells) >= 5 else (cells[-1] if len(cells) >= 2 else "")
            if key_cell and key_cell not in {"—", "-", "api-key"}:
                result["api_key"] = key_cell
                result.setdefault("mgmt_token", key_cell)
        elif cells[0].upper() in {"OMNIROUTE_MGMT_TOKEN", "OMNIROUTE_MANAGEMENT_TOKEN"} or (
            cells[0].startswith("OmniRoute") and "management" in cells[0].lower()
        ):
            token = cells[-1]
            if token and token not in {"—", "-"}:
                result["mgmt_token"] = token
    return result


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Idempotenter OmniRoute-Combo-Provisioner (OMNI-CORE).")
    parser.add_argument("--omniroute-url", default=None)
    parser.add_argument("--api-key", default=None)
    parser.add_argument("--mgmt-token", default=None)
    parser.add_argument("--config", default=os.getenv("OMNIROUTE_COMBO_CONFIG") or None)
    parser.add_argument("--credentials-file", default=os.getenv("OMNIROUTE_CREDENTIALS_FILE") or None)
    parser.add_argument("--timeout", type=float, default=30.0)
    parser.add_argument("--quiet", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    args = _build_arg_parser().parse_args(argv)

    creds: dict[str, str] = {}
    if args.credentials_file:
        creds = load_omniroute_credentials(args.credentials_file)
    url = (
        args.omniroute_url
        or creds.get("url")
        or os.getenv("OMNIROUTE_URL")
        or DEFAULT_OMNIROUTE_URL
    )
    api_key = args.api_key or creds.get("api_key") or os.getenv("OMNIROUTE_API_KEY", "")
    mgmt_token = args.mgmt_token or creds.get("mgmt_token") or os.getenv("OMNIROUTE_MGMT_TOKEN", "")

    summary = asyncio.run(
        provision_omniroute_combos(
            omniroute_url=url,
            api_key=api_key,
            mgmt_token=mgmt_token or api_key,
            config_path=args.config,
            timeout=args.timeout,
        )
    )
    out = summary.to_dict()
    print(json.dumps(out, indent=2, ensure_ascii=False))
    if not args.quiet:
        logger.info(
            "OmniRoute-Sync: status=%s combos=%s created=%s updated=%s unchanged=%s failed=%s models=%s providers=%s",
            summary.status,
            summary.combos_total,
            summary.combos_created,
            summary.combos_updated,
            summary.combos_unchanged,
            summary.combos_failed,
            summary.available_models,
            summary.active_providers,
        )
    return 0 if summary.status in {"ok", "partial"} and summary.combos_failed == 0 else (0 if summary.status == "ok" else 1)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
