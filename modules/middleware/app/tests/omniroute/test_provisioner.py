"""Tests: OmniRoute combo-config loading, provider mapping, idempotent sync."""
from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from services.omniroute_provisioner import (
    GLOBAL_FALLBACK_ALIASES,
    RELIABLE_PROVIDER_MODELS,
    VALID_STRATEGIES,
    build_combo_payload,
    is_alias_model,
    load_combo_config,
    load_omniroute_credentials,
    normalize_mgmt_base,
    normalize_strategy,
    normalize_v1_base,
    provider_id_for,
    provision_omniroute_combos,
    resolve_combo_models,
    upsert_combo,
    _combo_unchanged,
)

APP_ROOT = Path(__file__).resolve().parents[2]
COMBO_CONFIG = APP_ROOT / "config" / "omniroute" / "omnicore-auto-combos.json"

REQUIRED_PROFILES = [
    "omni-admin-agent",
    "omni-content-seo",
    "autocoding",
    "auto/fast",
    "omnicore-trend-analysis",
    "omni-vision-photo",
    "omnicore-photoshoot-identity",
    "omnicore-critical-fusion",
    "omnicore-subscription-thrifty",
]
REQUIRED_ALIASES = ["auto/smart", "auto", "auto/cheap"]


# ── Combo-Config loading ────────────────────────────────────────────────

def test_combo_config_file_exists_and_is_valid_json():
    assert COMBO_CONFIG.is_file(), COMBO_CONFIG
    json.loads(COMBO_CONFIG.read_text(encoding="utf-8"))


def test_load_combo_config_has_all_required_profiles_and_aliases():
    cfg = load_combo_config(COMBO_CONFIG)
    names = [c["name"] for c in cfg["combos"]]
    for profile in REQUIRED_PROFILES:
        assert profile in names, profile
    for alias in REQUIRED_ALIASES:
        assert alias in names, alias
    assert len(names) == len(set(names)), "duplicate combo names"
    assert len(REQUIRED_PROFILES) == 9


def test_load_combo_config_strategies_are_valid():
    cfg = load_combo_config(COMBO_CONFIG)
    for combo in cfg["combos"]:
        assert combo["strategy"] in VALID_STRATEGIES, combo["name"]


def test_load_combo_config_has_no_secrets():
    raw = COMBO_CONFIG.read_text(encoding="utf-8").lower()
    for marker in ("api_key", "apikey", "secret", "token", "password", "bearer"):
        # 'token' appears in prose like 'Management-Token' in notes; ensure no assignments
        assert f'"{marker}":' not in raw, marker


def test_global_fallback_aliases_match_requirement():
    cfg = load_combo_config(COMBO_CONFIG)
    assert cfg["meta"]["global_fallback_aliases"] == ["auto/smart", "auto", "auto/cheap"]
    assert GLOBAL_FALLBACK_ALIASES == ("auto/smart", "auto", "auto/cheap")


def test_content_seo_has_german_clubwear_and_seo_limits():
    cfg = load_combo_config(COMBO_CONFIG)
    combo = next(c for c in cfg["combos"] if c["name"] == "omni-content-seo")
    assert combo["config"]["seo_title_max_chars"] == 56
    assert combo["config"]["seo_description_max_chars"] == 155
    assert combo["config"]["anti_hallucination"] is True
    assert combo["config"]["language"] == "de"
    assert combo["config"]["domain"] == "e-commerce-clubwear"


def test_auto_fast_has_clubwear_scoring_and_eveningwear_exclusion():
    cfg = load_combo_config(COMBO_CONFIG)
    combo = next(c for c in cfg["combos"] if c["name"] == "auto/fast")
    assert combo["config"]["clubwear_style_scoring"] is True
    assert combo["config"]["exclude_eveningwear"] is True
    assert combo["config"]["attribute_extraction"] is True


def test_critical_fusion_price_pangv_go_live_validation():
    cfg = load_combo_config(COMBO_CONFIG)
    combo = next(c for c in cfg["combos"] if c["name"] == "omnicore-critical-fusion")
    assert combo["strategy"] == "fusion"
    assert combo["config"]["price_validation"] is True
    assert combo["config"]["pangv_validation"] is True
    assert combo["config"]["go_live_validation"] is True
    assert combo["config"]["multi_model"] is True


# ── Strategy normalization ──────────────────────────────────────────────

@pytest.mark.parametrize(
    "raw,expected",
    [
        ("priority", "priority"),
        ("lkgp", "lkgp"),
        ("fusion", "fusion"),
        ("pipeline", "pipeline"),
        ("cost-optimized", "cost-optimized"),
        ("cost", "cost-optimized"),
        ("cheap", "cost-optimized"),
        ("sla-aware", "priority"),
        ("latency", "priority"),
        ("score", "lkgp"),
        ("rules", "priority"),
        ("nonsense", "priority"),
        ("", "priority"),
        (None, "priority"),
    ],
)
def test_normalize_strategy(raw, expected):
    assert normalize_strategy(raw) == expected


def test_only_valid_strategies_emitted():
    cfg = load_combo_config(COMBO_CONFIG)
    for combo in cfg["combos"]:
        payload = build_combo_payload(combo, set(RELIABLE_PROVIDER_MODELS))
        assert payload["strategy"] in VALID_STRATEGIES


# ── URL normalization ───────────────────────────────────────────────────

def test_normalize_v1_base_and_mgmt_base():
    assert normalize_v1_base("http://h:20128") == "http://h:20128/v1"
    assert normalize_v1_base("http://h:20128/") == "http://h:20128/v1"
    assert normalize_v1_base("http://h:20128/v1") == "http://h:20128/v1"
    assert normalize_v1_base("http://h:20128/v1/") == "http://h:20128/v1"
    assert normalize_mgmt_base("http://h:20128/v1") == "http://h:20128"
    assert normalize_mgmt_base("http://h:20128") == "http://h:20128"


# ── Provider mapping ────────────────────────────────────────────────────

def test_provider_id_for():
    assert provider_id_for("kilocode/openrouter/free") == "kilocode"
    assert provider_id_for("kr/claude-haiku-4.5") == "kr"
    assert provider_id_for("kr/claude-haiku-4.5", "explicit") == "explicit"
    assert provider_id_for("auto/smart") is None
    assert provider_id_for("auto") is None
    assert provider_id_for("bareword") is None


def test_is_alias_model():
    assert is_alias_model("auto/smart")
    assert is_alias_model("auto")
    assert is_alias_model("auto/fast")
    assert is_alias_model("autocoding")
    assert not is_alias_model("kilocode/openrouter/free")
    assert not is_alias_model("kr/claude-haiku-4.5")


def test_resolve_filters_unavailable_and_builds_cascade():
    available = {"kilocode/openrouter/free", "kr/claude-haiku-4.5"}
    combo = {
        "name": "test",
        "prefer": ["not-available/model", "kr/claude-haiku-4.5", "kilocode/openrouter/free"],
        "fallbacks": ["auto/smart", "auto", "auto/cheap"],
    }
    models = resolve_combo_models(combo, available, active_providers={"kr", "kilocode"})
    ids = [m["model"] for m in models]
    assert "not-available/model" not in ids
    assert ids[0] in {"kr/claude-haiku-4.5", "kilocode/openrouter/free"}
    # reliable model retained if available
    assert "kilocode/openrouter/free" in ids
    # fallbacks appended
    for alias in GLOBAL_FALLBACK_ALIASES:
        assert alias in ids
    # provider ids derived
    kr = next(m for m in models if m["model"] == "kr/claude-haiku-4.5")
    assert kr["providerId"] == "kr"
    # ids assigned
    assert all("id" in m for m in models)


def test_resolve_always_yields_at_least_one_model():
    models = resolve_combo_models({"name": "x", "prefer": ["nope/nope"], "fallbacks": []}, set())
    assert len(models) >= 1


def test_resolve_no_duplicate_models():
    available = {"kilocode/openrouter/free"}
    combo = {"name": "x", "prefer": ["kilocode/openrouter/free", "kilocode/openrouter/free"], "fallbacks": ["auto"]}
    models = resolve_combo_models(combo, available)
    names = [m["model"] for m in models]
    assert len(names) == len(set(names))


def test_build_combo_payload_shape():
    combo = {
        "name": "omni-admin-agent",
        "strategy": "sla-aware",  # invalid -> normalized
        "prefer": ["kilocode/openrouter/free"],
        "fallbacks": ["auto/smart", "auto", "auto/cheap"],
        "config": {"on_error": "next"},
        "description": "d",
        "use_cases": ["agent"],
    }
    payload = build_combo_payload(combo, {"kilocode/openrouter/free"})
    assert payload["name"] == "omni-admin-agent"
    assert payload["strategy"] == "priority"
    assert payload["models"], "needs models"
    assert payload["config"]["on_error"] == "next"
    assert payload["config"]["on_exhausted"] == "next"
    assert "auto/smart" in payload["config"]["fallback_chain"]
    assert payload["config"]["fallback_chain"][0] == "kilocode/openrouter/free"


# ── Idempotency ─────────────────────────────────────────────────────────

def test_combo_unchanged_detection():
    payload = {"strategy": "priority", "models": [{"model": "a", "providerId": "p"}, {"model": "auto", "providerId": None}]}
    existing = {"strategy": "priority", "models": [{"model": "a", "providerId": "p"}, {"model": "auto", "providerId": None}]}
    assert _combo_unchanged(existing, payload) is True
    existing2 = {"strategy": "lkgp", "models": payload["models"]}
    assert _combo_unchanged(existing2, payload) is False
    existing3 = {"strategy": "priority", "models": [{"model": "a", "providerId": "p"}]}
    assert _combo_unchanged(existing3, payload) is False


@pytest.mark.asyncio
async def test_upsert_creates_then_updates_then_unchanged():
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        if request.method == "POST":
            return httpx.Response(201, json={**json.loads(request.content), "id": "x"})
        if request.method == "PUT":
            return httpx.Response(200, json={**json.loads(request.content), "id": "x"})
        return httpx.Response(200, json={})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        payload = {"name": "c", "strategy": "priority", "models": [{"kind": "model", "model": "a", "providerId": "p", "weight": 100, "id": "c-model-1-a"}], "config": {}}
        # create
        r1 = await upsert_combo(client, "http://test", {}, payload, {})
        assert r1.action == "created"
        # unchanged (existing matches)
        existing = {"c": {"id": "x", "name": "c", "strategy": "priority", "models": payload["models"]}}
        r2 = await upsert_combo(client, "http://test", {}, payload, existing)
        assert r2.action == "unchanged"
        # updated (different model set)
        existing_changed = {"c": {"id": "x", "name": "c", "strategy": "priority", "models": [{"model": "z", "providerId": "q"}]}}
        r3 = await upsert_combo(client, "http://test", {}, payload, existing_changed)
        assert r3.action == "updated"

    assert any(m == "POST" for m, _ in calls)
    assert any(m == "PUT" for m, _ in calls)


def _mock_omniroute(created_log: list, *, existing=None):
    available = [
        {"id": "kilocode/openrouter/free"},
        {"id": "copilot-web/copilot-pro"},
        {"id": "kr/claude-haiku-4.5"},
        {"id": "kr/claude-sonnet-4.5"},
        {"id": "kr/qwen3-coder-next"},
        {"id": "anthropic/claude-opus-4.6"},
        {"id": "gemini/gemini-2.5-pro"},
        {"id": "gemini/gemini-2.5-flash"},
    ]
    providers = {"connections": [
        {"provider": "kilocode", "isActive": True},
        {"provider": "copilot-web", "isActive": True},
        {"provider": "kr", "isActive": True},
        {"provider": "anthropic", "isActive": True},
        {"provider": "gemini", "isActive": True},
    ], "total": 5}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path == "/v1/models":
            return httpx.Response(200, json={"data": available})
        if request.method == "GET" and path == "/api/providers":
            return httpx.Response(200, json=providers)
        if request.method == "GET" and path == "/api/combos":
            return httpx.Response(200, json={"combos": existing or []})
        if request.method == "POST" and path == "/api/combos":
            body = json.loads(request.content)
            created_log.append(body)
            return httpx.Response(201, json={**body, "id": f"id-{len(created_log)}"})
        if request.method == "PUT" and path.startswith("/api/combos/"):
            body = json.loads(request.content)
            created_log.append(body)
            return httpx.Response(200, json={**body, "id": path.rsplit("/", 1)[-1]})
        return httpx.Response(404, json={"error": path})

    return httpx.MockTransport(handler)


@pytest.mark.asyncio
async def test_provision_idempotent_sync_all_combos(tmp_path):
    cfg = load_combo_config(COMBO_CONFIG)
    cfg_file = tmp_path / "omnicore-auto-combos.json"
    cfg_file.write_text(json.dumps(cfg), encoding="utf-8")

    created: list = []
    transport = _mock_omniroute(created)
    async with httpx.AsyncClient(transport=transport) as client:
        summary = await provision_omniroute_combos(
            omniroute_url="http://test:20128",
            api_key="secret",
            config_path=str(cfg_file),
            client=client,
        )

    assert summary.status == "ok", summary.error
    assert summary.combos_total == 12
    assert summary.combos_created == 12
    assert summary.combos_failed == 0
    names = {c["name"] for c in created}
    for profile in REQUIRED_PROFILES + REQUIRED_ALIASES:
        assert profile in names, profile
    # no secrets leaked into payloads
    blob = json.dumps(created).lower()
    assert "secret" not in blob
    # every combo has >=1 model + valid strategy
    for combo in created:
        assert combo["models"], combo["name"]
        assert combo["strategy"] in VALID_STRATEGIES

    # second run against now-existing combos -> no new creations (idempotent)
    created2: list = []
    existing = [{**c, "id": f"id-{i}"} for i, c in enumerate(created)]
    transport2 = _mock_omniroute(created2, existing=existing)
    async with httpx.AsyncClient(transport=transport2) as client2:
        summary2 = await provision_omniroute_combos(
            omniroute_url="http://test:20128",
            api_key="secret",
            config_path=str(cfg_file),
            client=client2,
        )
    assert summary2.combos_failed == 0
    assert summary2.combos_created == 0
    assert summary2.combos_unchanged == 12, summary2.to_dict()
    assert created2 == [], "idempotent: no writes on second run"


@pytest.mark.asyncio
async def test_provision_unknown_provider_models_filtered(tmp_path):
    cfg = {
        "meta": {"global_fallback_aliases": ["auto/smart", "auto", "auto/cheap"], "reliable_provider_models": []},
        "combos": [{
            "name": "omni-admin-agent",
            "strategy": "priority",
            "prefer": ["does-not-exist/model", "kilocode/openrouter/free"],
            "fallbacks": ["auto/smart", "auto", "auto/cheap"],
        }],
    }
    cfg_file = tmp_path / "c.json"
    cfg_file.write_text(json.dumps(cfg), encoding="utf-8")
    created: list = []
    transport = _mock_omniroute(created)
    async with httpx.AsyncClient(transport=transport) as client:
        summary = await provision_omniroute_combos(omniroute_url="http://t:20128", api_key="k", config_path=str(cfg_file), client=client)
    assert summary.status == "ok"
    model_names = [m["model"] for m in created[0]["models"]]
    assert "does-not-exist/model" not in model_names
    assert "kilocode/openrouter/free" in model_names
    assert "auto/smart" in model_names


# ── Credentials parsing (no secret echoing) ─────────────────────────────

def test_load_omniroute_credentials_markdown_table(tmp_path):
    secret = "SUPERSECRETTOKEN123"
    md = f"""# Credentials

| Service | URL | User | Auth | Key |
|---|---|---|---|---|
| Proxmox VE | https://x | root | pw | x |
| OmniRoute | http://192.168.178.254:20128 | — | api-key | {secret} |
| OmniRoute Postgres | — | — | — | dbsecret |
"""
    f = tmp_path / "creds.txt"
    f.write_text(md, encoding="utf-8")
    creds = load_omniroute_credentials(f)
    assert creds["url"] == "http://192.168.178.254:20128"
    assert creds["api_key"] == secret
    assert creds["mgmt_token"] == secret
    # parser does not echo; nothing printed here
    assert load_omniroute_credentials(tmp_path / "missing.txt") == {}


def test_reliable_provider_models_default():
    assert "kilocode/openrouter/free" in RELIABLE_PROVIDER_MODELS
