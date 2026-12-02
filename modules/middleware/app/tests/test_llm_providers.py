import asyncio

import httpx

import database
from services import llm_providers


def _run_async(coro):
    return asyncio.run(coro)


def test_masking_and_has_api_key(tmp_path, monkeypatch):
    db_path = tmp_path / "test.db"
    monkeypatch.setattr(database, "DATABASE_URL", "")
    monkeypatch.setattr(database, "DATABASE_PATH", db_path)

    async def _run():
        await database.close_pg_pool()
        await database.init_db()
        try:
            await database.set_setting("openai_api_key", "sk-abcdefghijklmnopqrstuvwxyz", is_secret=True)
            cfg = await llm_providers.get_provider_config("openai", reveal_secret=False)
            assert cfg["has_api_key"] is True
            assert cfg["api_key_masked"] == "sk-****wxyz"
            assert "api_key" not in cfg

            listed = await database.list_settings()
            assert listed["openai_api_key"] == "sk-****wxyz"
        finally:
            await database.close_pg_pool()

    _run_async(_run())


def test_empty_or_masked_update_preserves_existing_key(tmp_path, monkeypatch):
    db_path = tmp_path / "test.db"
    monkeypatch.setattr(database, "DATABASE_URL", "")
    monkeypatch.setattr(database, "DATABASE_PATH", db_path)

    async def _run():
        await database.close_pg_pool()
        await database.init_db()
        try:
            await database.set_setting("openai_api_key", "sk-secret-12345678", is_secret=True)
            await llm_providers.save_provider_config("openai", {"api_key": "", "enabled": True})
            cfg = await llm_providers.get_provider_config("openai", reveal_secret=True)
            assert cfg["api_key"] == "sk-secret-12345678"
            assert cfg["enabled"] is True

            await llm_providers.save_provider_config("openai", {"api_key": cfg["api_key_masked"]})
            cfg2 = await llm_providers.get_provider_config("openai", reveal_secret=True)
            assert cfg2["api_key"] == "sk-secret-12345678"
        finally:
            await database.close_pg_pool()

    _run_async(_run())


def test_provider_test_endpoint_success_and_error(tmp_path, monkeypatch):
    db_path = tmp_path / "test.db"
    monkeypatch.setattr(database, "DATABASE_URL", "")
    monkeypatch.setattr(database, "DATABASE_PATH", db_path)

    async def _run():
        await database.close_pg_pool()
        await database.init_db()
        try:
            async def handler(request: httpx.Request):
                if request.url.path.endswith("/models"):
                    if request.headers.get("Authorization") == "Bearer bad":
                        return httpx.Response(401, json={"error": {"message": "invalid key"}})
                    return httpx.Response(200, json={"data": [{"id": "gpt-4o"}, {"id": "gpt-4o-mini"}]})
                return httpx.Response(404)

            transport = httpx.MockTransport(handler)
            async with httpx.AsyncClient(transport=transport) as client:
                ok = await llm_providers.test_provider_connection(
                    "openai", api_key="sk-good-12345678", base_url="https://api.openai.com/v1", client=client
                )
                assert ok["status"] == "connected"
                assert ok["ok"] is True
                assert ok["latency_ms"] >= 0
                assert "gpt-4o" in ok["models"]

                bad = await llm_providers.test_provider_connection(
                    "openai", api_key="bad", base_url="https://api.openai.com/v1", client=client
                )
                assert bad["status"] == "error"
                assert bad["ok"] is False
                assert "401" in bad.get("error", "")
        finally:
            await database.close_pg_pool()

    _run_async(_run())


def test_omniroute_combo_sync_adds_openai_gemini_models():
    from services.omniroute_provisioner import load_combo_config

    cfg = load_combo_config("config/omniroute/omnicore-auto-combos.json")
    combos = {c["name"]: c for c in cfg["combos"]}
    for name in ["omni-content-seo", "omni-admin-agent", "auto/fast", "omni-vision-photo", "omnicore-critical-fusion"]:
        assert name in combos
    assert "openai/gpt-4o" in combos["omni-admin-agent"]["prefer"]
    assert "gemini/gemini-2.5-pro" in combos["omni-admin-agent"]["prefer"]
    assert "openai/gpt-4o-mini" in combos["auto/fast"]["prefer"]
    assert "gemini/gemini-2.5-flash" in combos["auto/fast"]["prefer"]


def test_direct_fallback_when_omniroute_unreachable(tmp_path, monkeypatch):
    from services.omniroute_client import OmniRouteClient

    db_path = tmp_path / "test.db"
    monkeypatch.setattr(database, "DATABASE_URL", "")
    monkeypatch.setattr(database, "DATABASE_PATH", db_path)

    async def _run():
        await database.close_pg_pool()
        await database.init_db()
        try:
            async def handler(request: httpx.Request):
                if "omniroute.local" in str(request.url):
                    raise httpx.ConnectError("boom", request=request)
                if request.url.path.endswith("/chat/completions"):
                    auth = request.headers.get("Authorization", "")
                    if "openai-key" in auth:
                        return httpx.Response(200, json={"choices":[{"message":{"content":"ok-openai","tool_calls":[]}}]})
                    return httpx.Response(401, json={"error":"bad"})
                return httpx.Response(404)

            transport = httpx.MockTransport(handler)
            client = OmniRouteClient(
                base_url="http://omniroute.local/v1",
                api_key="or-key",
                transport=transport,
                fallback_providers=[{"provider":"openai","base_url":"https://api.openai.com/v1","api_key":"openai-key","model_default":"gpt-4o","model_fast":"gpt-4o-mini"}],
            )
            res = await client.chat_completion(model="omnicore-copilot", messages=[{"role":"user","content":"hi"}], timeout=5.0)
            assert res["content"] == "ok-openai"
            assert res["provider_used"] == "openai"
            assert res["fallback_used"] is True
        finally:
            await database.close_pg_pool()

    _run_async(_run())
