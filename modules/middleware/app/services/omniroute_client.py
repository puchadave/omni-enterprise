"""OmniRoute AI Gateway client with automatic direct OpenAI / Gemini fallback."""

from __future__ import annotations

import json
import logging
import os
from typing import Any, Awaitable, Callable, Dict, Optional

import httpx

logger = logging.getLogger(__name__)

_FAST_MODEL_HINTS = ("fast", "cheap", "thrifty", "mini", "flash", "haiku", "bulk")


def _select_fallback_targets(requested_model: str, providers: list[dict[str, Any]]) -> list[tuple[dict[str, Any], str]]:
    """Order direct fallback providers and map alias/combo names to concrete provider models."""
    req = str(requested_model or "").strip()
    req_low = req.lower()

    def _order_key(p: dict[str, Any]) -> int:
        name = str(p.get("provider") or "").lower()
        if (req_low.startswith("openai/") or req_low.startswith("gpt-") or req_low.startswith("o1") or req_low.startswith("o3")) and name == "openai":
            return 0
        if (req_low.startswith("gemini/") or req_low.startswith("gemini-")) and name == "gemini":
            return 0
        return 1 if name == "openai" else 2

    ordered = sorted(providers, key=_order_key)
    out: list[tuple[dict[str, Any], str]] = []
    is_fast = any(hint in req_low for hint in _FAST_MODEL_HINTS)
    for prov in ordered:
        pname = str(prov.get("provider") or "").lower()
        if pname == "openai" and (req_low.startswith("openai/") or req_low.startswith("gpt-")):
            target_model = req.split("/", 1)[1] if req_low.startswith("openai/") else req
        elif pname == "gemini" and (req_low.startswith("gemini/") or req_low.startswith("gemini-")):
            target_model = req.split("/", 1)[1] if req_low.startswith("gemini/") else req
        else:
            target_model = (
                str(prov.get("model_fast") or prov.get("model_default") or "")
                if is_fast
                else str(prov.get("model_default") or prov.get("model_fast") or "")
            )
        if not target_model:
            target_model = "gpt-4o" if pname == "openai" else "gemini-2.5-pro"
        out.append((prov, target_model))
    return out


class OmniRouteClient:
    """Thin async client for the OmniRoute OpenAI-compatible gateway with direct provider fallback."""

    def __init__(
        self,
        base_url: str = "",
        api_key: str = "",
        *,
        fallback_providers: list[dict[str, Any]] | None = None,
        fallback_resolver: Callable[[], Awaitable[list[dict[str, Any]]]] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.base_url: str = str(base_url or "").strip().rstrip("/")
        self.api_key: str = str(api_key or "").strip()
        self.fallback_providers: list[dict[str, Any]] | None = fallback_providers
        self.fallback_resolver = fallback_resolver
        self.transport = transport
        self.headers: Dict[str, str] = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }

    def _client(self, timeout: float) -> httpx.AsyncClient:
        kwargs: dict[str, Any] = {"timeout": timeout}
        if self.transport is not None:
            kwargs["transport"] = self.transport
        return httpx.AsyncClient(**kwargs)

    async def _get_fallback_providers(self) -> list[dict[str, Any]]:
        if self.fallback_providers is not None:
            return [p for p in self.fallback_providers if str(p.get("api_key") or "").strip()]
        if self.fallback_resolver is not None:
            try:
                return await self.fallback_resolver()
            except Exception as exc:
                logger.debug("Fallback provider resolver failed: %s", exc)
        try:
            from services.llm_providers import resolve_direct_fallback_providers
            return await resolve_direct_fallback_providers()
        except Exception:
            return []

    async def check_health(self) -> bool:
        """Check OmniRoute availability via the OpenAI-compatible /models endpoint."""
        if not self.base_url:
            return False
        try:
            async with self._client(5.0) as client:
                response = await client.get(f"{self.base_url}/models", headers=self.headers)
                return response.status_code == 200
        except Exception as exc:
            logger.error("OmniRoute health check failed: %s", exc)
            return False

    async def list_models(self) -> list[dict[str, Any]]:
        """Fetch available models from the OpenAI-compatible /models endpoint."""
        try:
            async with self._client(10.0) as client:
                response = await client.get(f"{self.base_url}/models", headers=self.headers)
                response.raise_for_status()
                data = response.json()
        except Exception as exc:
            logger.error("OmniRoute model listing failed: %s", exc)
            raise

        raw = data.get("data") if isinstance(data, dict) else data
        if not isinstance(raw, list):
            raw = []
        models: list[dict[str, Any]] = []
        seen: set[str] = set()
        for item in raw:
            if isinstance(item, str):
                model_id = item
                entry: dict[str, Any] = {"id": model_id, "name": model_id}
            elif isinstance(item, dict):
                model_id = str(item.get("id") or item.get("model") or item.get("name") or "").strip()
                if not model_id:
                    continue
                entry = {"id": model_id, "name": str(item.get("name") or model_id), **{k: v for k, v in item.items() if k not in {"id", "name"}}}
            else:
                continue
            if model_id in seen:
                continue
            seen.add(model_id)
            models.append(entry)
        models.sort(key=lambda m: str(m.get("id", "")).lower())
        return models

    @staticmethod
    def _parse_completion_response(data: dict[str, Any], *, provider_used: str, fallback_used: bool) -> dict[str, Any]:
        message = data.get("choices", [{}])[0].get("message", {})
        tool_calls: list[dict[str, Any]] = []
        for call in message.get("tool_calls", []) or []:
            function = call.get("function", {})
            tool_calls.append({
                "id": call.get("id"),
                "name": function.get("name"),
                "arguments": function.get("arguments", "{}"),
            })
        return {
            "content": message.get("content", ""),
            "tool_calls": tool_calls,
            "raw": data,
            "provider_used": provider_used,
            "fallback_used": fallback_used,
        }

    async def chat_completion(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] = "auto",
        timeout: float = 60.0,
        response_format: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Call OmniRoute /chat/completions, falling back automatically to direct OpenAI / Gemini if unreachable."""
        payload: dict[str, Any] = {
            "model": model,
            "messages": messages,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = tool_choice
        if response_format:
            payload["response_format"] = response_format

        primary_exc: Exception | None = None
        if self.base_url:
            try:
                async with self._client(timeout) as client:
                    response = await client.post(
                        f"{self.base_url}/chat/completions",
                        headers=self.headers,
                        json=payload,
                    )
                    response.raise_for_status()
                    return self._parse_completion_response(
                        response.json(),
                        provider_used="omniroute",
                        fallback_used=False,
                    )
            except Exception as exc:
                primary_exc = exc
                logger.warning("OmniRoute chat completion failed (%s); checking direct provider fallback.", exc)

        fallback_list = await self._get_fallback_providers()
        if fallback_list:
            for prov, target_model in _select_fallback_targets(model, fallback_list):
                fb_base = str(prov.get("base_url") or "").rstrip("/")
                fb_key = str(prov.get("api_key") or "").strip()
                pname = str(prov.get("provider") or "direct")
                if not fb_base or not fb_key:
                    continue
                fb_payload = dict(payload)
                fb_payload["model"] = target_model
                fb_headers = {
                    "Authorization": f"Bearer {fb_key}",
                    "Content-Type": "application/json",
                }
                try:
                    async with self._client(timeout) as client:
                        resp = await client.post(
                            f"{fb_base}/chat/completions",
                            headers=fb_headers,
                            json=fb_payload,
                        )
                        if resp.status_code == 400 and "response_format" in fb_payload:
                            fb_payload.pop("response_format", None)
                            resp = await client.post(
                                f"{fb_base}/chat/completions",
                                headers=fb_headers,
                                json=fb_payload,
                            )
                        resp.raise_for_status()
                        logger.info("Direct LLM fallback succeeded via provider=%s model=%s", pname, target_model)
                        return self._parse_completion_response(
                            resp.json(),
                            provider_used=pname,
                            fallback_used=True,
                        )
                except Exception as fb_exc:
                    logger.warning("Direct fallback provider=%s failed: %s", pname, fb_exc)
                    primary_exc = fb_exc

        if primary_exc is not None:
            logger.error("OmniRoute chat completion failed with no working fallback: %s", primary_exc)
            raise primary_exc
        raise RuntimeError("Neither OmniRoute nor any direct AI provider (OpenAI/Gemini) is configured.")

    async def chat_completions(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] = "auto",
        timeout: float = 60.0,
    ) -> dict[str, Any]:
        """Alias for chat_completion for callers expecting plural naming."""
        return await self.chat_completion(
            model=model,
            messages=messages,
            tools=tools,
            tool_choice=tool_choice,
            timeout=timeout,
        )

    async def get_ai_trend_analysis(self, prompt: str) -> Optional[Dict[str, Any]]:
        """Request a structured JSON fashion trend analysis from OmniRoute or direct fallback."""
        model = (
            os.getenv("OMNIROUTE_TREND_MODEL")
            or os.getenv("OMNIROUTE_DEFAULT_COMBO")
            or os.getenv("OMNIROUTE_SALES_COMBO")
            or "auto"
        )
        messages = [
            {"role": "system", "content": "You are a fashion trend analyst. Return ONLY valid JSON (no markdown)."},
            {"role": "user", "content": prompt},
        ]
        try:
            res = await self.chat_completion(
                model=model,
                messages=messages,
                timeout=30.0,
                response_format={"type": "json_object"},
            )
            content_str = res.get("content", "")
            if isinstance(content_str, dict):
                return content_str
            s = str(content_str or "").strip()
            try:
                return json.loads(s)
            except Exception:
                jstart = s.find("{")
                jend = s.rfind("}")
                if jstart != -1 and jend != -1:
                    return json.loads(s[jstart:jend + 1])
                return None
        except Exception as exc:
            logger.error("OmniRoute AI analysis failed: %s", exc)
            return None

    async def optimize_seo(self, product_data: Dict[str, Any]) -> Dict[str, str]:
        """Optimize SEO title/description via OmniRoute."""
        prompt = f"Optimize SEO for this product: {json.dumps(product_data)}. Provide 'title' and 'description'."
        result = await self.get_ai_trend_analysis(prompt)
        if result:
            return {
                "title": result.get("title", product_data.get("title", "")),
                "description": result.get("description", product_data.get("description", "")),
            }
        return {"title": product_data.get("title", ""), "description": product_data.get("description", "")}
