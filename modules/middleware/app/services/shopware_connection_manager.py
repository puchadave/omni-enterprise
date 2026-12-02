"""Shopware 6 API Connection Manager.

Implements authenticated access to Shopware 6 Store API and Admin API.
Handles client-credentials authentication, token refresh, retry logic,
rate-limit handling, and structured error classes.

Shopware 6 uses OAuth2 client-credentials flow:
- POST /oauth/token with client_id and client_secret
- Bearer token in Authorization header for subsequent requests
- Store API: /store-api/{endpoint}
- Admin API: /api/{endpoint}
"""

from __future__ import annotations

import json
import logging
import os
import time
from collections.abc import Iterator
from datetime import datetime, timezone, timedelta
from typing import Any

import httpx

logger = logging.getLogger(__name__)


# ── Defaults ──────────────────────────────────────────────────────────────

DEFAULT_API_VERSION: str = "6.0"
DEFAULT_TIMEOUT: float = 30.0
DEFAULT_RETRY_COUNT: int = 3
DEFAULT_RETRY_DELAY: float = 1.0
TOKEN_REFRESH_MARGIN_SECONDS: int = 60


# ── Exceptions ─────────────────────────────────────────────────────────────

class ShopwareAPIError(RuntimeError):
    """Raised when the Shopware API returns a non-2xx status code."""
    def __init__(self, status_code: int, message: str, response_text: str | None = None) -> None:
        self.status_code = status_code
        self.message = message
        self.response_text = response_text
        super().__init__(f"Shopware API {status_code}: {message}")


class ShopwareAuthenticationError(ShopwareAPIError):
    """Raised when authentication fails (401/403)."""


class ShopwareNotFoundError(ShopwareAPIError):
    """Raised when a resource is not found (404)."""


class ShopwareRateLimitError(ShopwareAPIError):
    """Raised when rate limit is hit (429)."""


# ── Token Management ──────────────────────────────────────────────────────

class ShopwareAuthToken:
    """OAuth2 access token with expiration tracking."""

    def __init__(self, access_token: str, expires_in: int) -> None:
        self.access_token: str = access_token
        self.expires_in: int = expires_in
        self.obtained_at: datetime = datetime.now(timezone.utc)

    @property
    def is_expired(self) -> bool:
        """Check if token is expired (with refresh margin)."""
        expiry = self.obtained_at + timedelta(seconds=self.expires_in - TOKEN_REFRESH_MARGIN_SECONDS)
        return datetime.now(timezone.utc) >= expiry

    @property
    def authorization_header(self) -> dict[str, str]:
        """Return Authorization header dict."""
        return {"Authorization": f"Bearer {self.access_token}"}


# ── Connection Manager ────────────────────────────────────────────────────

class ShopwareConnectionManager:
    """Central connection manager for Shopware 6 API.

    Handles:
    - OAuth2 client-credentials authentication
    - Token caching and automatic refresh
    - Retry logic with exponential backoff
    - Rate limit handling (429)
    - Store API and Admin API endpoints
    - Request/response logging (sans secrets)
    - Connection health checking
    """

    def __init__(
        self,
        shop_url: str,
        client_id: str,
        client_secret: str,
        api_version: str = DEFAULT_API_VERSION,
        timeout: float = DEFAULT_TIMEOUT,
        retry_count: int = DEFAULT_RETRY_COUNT,
        retry_delay: float = DEFAULT_RETRY_DELAY,
        host_header: str | None = None,
        default_language: str | None = None,
    ) -> None:
        self.shop_url: str = shop_url.rstrip("/")
        self.client_id: str = client_id
        self.client_secret: str = client_secret
        self.api_version: str = api_version
        self.timeout: float = timeout
        self.retry_count: int = retry_count
        self.retry_delay: float = retry_delay
        # HTTP 429 rate-limit hardening
        self.rate_limit_retries: int = int(os.getenv("SHOPWARE_RATE_LIMIT_RETRIES", "5") or 5)
        self.rate_limit_backoff: list[float] = [2.0, 4.0, 8.0, 15.0, 30.0]
        try:
            self.sync_delay: float = max(0.0, float(os.getenv("SHOPWARE_SYNC_DELAY_MS", "250") or 250) / 1000.0)
        except (TypeError, ValueError):
            self.sync_delay = 0.25
        self.host_header: str | None = (host_header or "").strip() or None
        self.default_language: str = str(default_language or os.getenv("SHOPWARE_DEFAULT_LANGUAGE") or "de-DE").strip()
        self.language_id: str | None = str(os.getenv("SHOPWARE_GERMAN_LANGUAGE_ID") or "").strip() or None
        self._language_id_resolved: bool = bool(self.language_id)
        self._client: httpx.AsyncClient | None = None
        self._token: ShopwareAuthToken | None = None
        self._request_count: int = 0
        self._error_count: int = 0
        self._success_count: int = 0
        self._endpoint_counts: dict[str, int] = {}
        self._api_version_detected: str | None = None

    # ── Lifecycle ────────────────────────────────────────────────────────

    async def _ensure_client(self) -> None:
        """Ensure the HTTP client is initialized."""
        if self._client is None:
            self._client = httpx.AsyncClient(
                base_url=self.shop_url,
                timeout=self.timeout,
                headers={"Accept": "application/json", "Content-Type": "application/json"},
            )

    async def close(self) -> None:
        """Close the HTTP client and release resources."""
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def __aenter__(self) -> ShopwareConnectionManager:
        await self._ensure_client()
        return self

    async def __aexit__(self, *args: Any) -> None:
        await self.close()

    # ── Authentication ──────────────────────────────────────────────────

    async def _authenticate(self) -> ShopwareAuthToken:
        """Perform OAuth2 client-credentials authentication."""
        await self._ensure_client()
        assert self._client is not None

        payload = {
            "client_id": self.client_id,
            "client_secret": self.client_secret,
            "grant_type": "client_credentials",
        }
        headers = {"Host": self.host_header} if self.host_header else None
        last_resp = None
        for token_url in [f"{self.shop_url}/api/oauth/token", f"{self.shop_url}/oauth/token"]:
            response = await self._client.post(token_url, json=payload, headers=headers)
            self._request_count += 1
            last_resp = response
            if response.status_code == 200:
                data = response.json()
                self._success_count += 1
                token = ShopwareAuthToken(
                    access_token=data["access_token"],
                    expires_in=int(data.get("expires_in", 3600)),
                )
                self._token = token
                logger.info("Shopware authentication successful, token expires in %ds", token.expires_in)
                return token
            if response.status_code in (401, 403):
                self._error_count += 1
                raise ShopwareAuthenticationError(response.status_code, "Invalid client credentials", response.text)
            # try next endpoint on 404/html routing issues
            if response.status_code == 404 or "text/html" in (response.headers.get("content-type") or ""):
                continue
            self._error_count += 1
            raise ShopwareAPIError(response.status_code, response.text, response.text)
        if last_resp is not None:
            self._error_count += 1
            raise ShopwareAPIError(last_resp.status_code, last_resp.text, last_resp.text)
        raise ShopwareAPIError(0, "No token endpoint responded")

    async def _get_valid_token(self) -> ShopwareAuthToken:
        """Return a valid access token, refreshing if needed."""
        if self._token is None or self._token.is_expired:
            return await self._authenticate()
        return self._token

    async def resolve_language_id(self, locale: str | None = None) -> str | None:
        locale = str(locale or self.default_language or "de-DE").strip()
        if self.language_id and not locale:
            return self.language_id
        if locale.lower() == "de-de" and self.language_id:
            return self.language_id
        try:
            response = await self._request(
                "POST",
                "/api/search/language",
                json_body={"filter": [{"type": "equals", "field": "locale.code", "value": locale}], "limit": 1},
                use_admin_api=True,
            )
            data = response.json() if hasattr(response, "json") else {}
            items = data.get("data") or []
            if items and items[0].get("id"):
                self.language_id = str(items[0]["id"])
                self._language_id_resolved = True
                return self.language_id
        except Exception:
            pass
        return self.language_id

    # ── Request Execution ───────────────────────────────────────────────

    @staticmethod
    def _retry_after_seconds(response: httpx.Response) -> float | None:
        """Read Retry-After header or Shopware 429 body meta.parameters.seconds."""
        header = response.headers.get("Retry-After")
        if header:
            try:
                return max(0.0, float(header))
            except (TypeError, ValueError):
                pass
        try:
            body = response.json()
        except Exception:
            return None
        if isinstance(body, dict):
            errors = body.get("errors") or []
            if isinstance(errors, list):
                for err in errors:
                    if not isinstance(err, dict):
                        continue
                    params = (err.get("meta") or {}).get("parameters") or {}
                    secs = params.get("seconds") or params.get("retry_after")
                    if secs is not None:
                        try:
                            return max(0.0, float(secs))
                        except (TypeError, ValueError):
                            continue
        return None

    async def _request(
        self,
        method: str,
        endpoint: str,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        use_admin_api: bool = False,
    ) -> httpx.Response:
        """Execute a single HTTP request with retry logic and auth."""
        token = await self._get_valid_token()
        url = endpoint
        request_headers: dict[str, str] = dict(token.authorization_header)
        if self.host_header:
            request_headers["Host"] = self.host_header
        if use_admin_api and self.language_id:
            request_headers["sw-language-id"] = self.language_id
        if headers:
            request_headers.update(headers)

        last_exception: Exception | None = None
        max_attempts = max(self.retry_count, self.rate_limit_retries) + 1
        for attempt in range(max_attempts):
            try:
                self._request_count += 1
                response = await self._client.request(
                    method=method,
                    url=url,
                    headers=request_headers,
                    params=params,
                    json=json_body,
                    timeout=self.timeout,
                )

                # Rate limit handling: exponential backoff + Retry-After header,
                # at least 5 retries (2s,4s,8s,15s,30s) for HTTP 429.
                if response.status_code == 429:
                    retry_after = self._retry_after_seconds(response)
                    backoff_idx = min(attempt, len(self.rate_limit_backoff) - 1)
                    delay = retry_after if retry_after is not None else self.rate_limit_backoff[backoff_idx]
                    await __import__("asyncio").sleep(delay)
                    last_exception = ShopwareRateLimitError(
                        response.status_code, "Rate limit hit", response.text
                    )
                    continue

                # Retry on server errors (5xx)
                if 500 <= response.status_code < 600 and attempt < self.retry_count:
                    await __import__("asyncio").sleep(self.retry_delay * (2 ** attempt))
                    last_exception = ShopwareAPIError(response.status_code, response.text)
                    continue

                # Client errors (4xx) - not retryable
                if 400 <= response.status_code < 500:
                    if response.status_code == 401:
                        # Token might be expired, force refresh
                        self._token = None
                        raise ShopwareAuthenticationError(
                            response.status_code, response.text, response.text
                        )
                    if response.status_code == 403:
                        raise ShopwareAuthenticationError(
                            response.status_code, response.text, response.text
                        )
                    if response.status_code == 404:
                        raise ShopwareNotFoundError(
                            response.status_code, response.text, response.text
                        )
                    raise ShopwareAPIError(response.status_code, response.text, response.text)

                # Success
                self._success_count += 1
                ep = endpoint.split("/")[-1] if endpoint else "root"
                self._endpoint_counts[ep] = self._endpoint_counts.get(ep, 0) + 1
                return response

            except (ShopwareAPIError, ShopwareAuthenticationError, ShopwareNotFoundError, ShopwareRateLimitError):
                raise
            except Exception as exc:
                last_exception = exc
                if attempt < self.retry_count:
                    await __import__("asyncio").sleep(self.retry_delay * (2 ** attempt))
                else:
                    raise

        if last_exception is not None:
            raise last_exception
        raise ShopwareAPIError(0, "Unknown request failure")

    # ── Store API Endpoints ─────────────────────────────────────────────

    async def get_products(
        self,
        limit: int = 25,
        page: int = 1,
        sales_channel_id: str | None = None,
        filter_json: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Retrieve products from Shopware Store API."""
        headers: dict[str, str] = {}
        if sales_channel_id:
            headers["sw-context-token"] = sales_channel_id

        body: dict[str, Any] = {
            "filter": [{"type": "equals", "field": "active", "value": True}],
            "limit": limit,
            "page": page,
        }
        if filter_json:
            body["filter"].extend(filter_json.get("filter", []))

        response = await self._request("POST", "/store-api/product", json_body=body, headers=headers)
        return response.json()

    async def get_product(self, product_id: str) -> dict[str, Any]:
        """Retrieve a single product by ID."""
        response = await self._request("GET", f"/store-api/product/{product_id}")
        return response.json()

    async def create_product(self, product_data: dict[str, Any]) -> dict[str, Any]:
        """Create a new product via Admin API."""
        response = await self._request("POST", "/api/product", json_body=product_data, use_admin_api=True)
        if response.status_code == 204 or not (response.text or "").strip():
            loc = response.headers.get("location") or response.headers.get("Location") or ""
            pid = loc.rstrip("/").split("/")[-1] if loc else ""
            return {"id": pid} if pid else {"status": "ok"}
        try:
            return response.json()
        except Exception:
            return {"status": "ok", "raw": response.text[:500]}

    async def update_product(self, product_id: str, product_data: dict[str, Any]) -> dict[str, Any]:
        """Update an existing product via Admin API (PATCH)."""
        response = await self._request("PATCH", f"/api/product/{product_id}", json_body=product_data, use_admin_api=True)
        return response.json()

    async def delete_product(self, product_id: str) -> dict[str, Any]:
        """Delete a product via Admin API."""
        response = await self._request("DELETE", f"/api/product/{product_id}", use_admin_api=True)
        return response.json()

    # ── Categories ──────────────────────────────────────────────────────

    async def get_categories(self, limit: int = 100, page: int = 1) -> dict[str, Any]:
        """Retrieve categories from Shopware."""
        body = {"limit": limit, "page": page}
        response = await self._request("POST", "/store-api/category", json_body=body)
        return response.json()

    async def create_category(self, category_data: dict[str, Any]) -> dict[str, Any]:
        """Create a category via Admin API."""
        response = await self._request("POST", "/api/category", json_body=category_data, use_admin_api=True)
        return response.json()

    # ── Sales Channels ──────────────────────────────────────────────────

    async def get_sales_channels(self) -> dict[str, Any]:
        """Retrieve sales channels."""
        response = await self._request("POST", "/store-api/sales-channel", json_body={})
        return response.json()

    # ── Languages ───────────────────────────────────────────────────────

    async def get_languages(self) -> dict[str, Any]:
        """Retrieve available languages."""
        response = await self._request("POST", "/store-api/language", json_body={})
        return response.json()

    # ── Currencies ──────────────────────────────────────────────────────

    async def get_currencies(self) -> dict[str, Any]:
        """Retrieve available currencies."""
        response = await self._request("POST", "/store-api/currency", json_body={})
        return response.json()

    # ── Tax Rules ───────────────────────────────────────────────────────

    async def get_tax_rules(self) -> dict[str, Any]:
        """Retrieve tax rules."""
        response = await self._request("POST", "/store-api/tax", json_body={})
        return response.json()

    # ── Orders ──────────────────────────────────────────────────────────

    async def create_order(self, order_data: dict[str, Any]) -> dict[str, Any]:
        """Create an order via Admin API."""
        response = await self._request("POST", "/api/order", json_body=order_data, use_admin_api=True)
        return response.json()

    # ── Health & Diagnostics ────────────────────────────────────────────

    async def check_health(self) -> dict[str, Any]:
        """Check Shopware API availability and return basic info."""
        await self._ensure_client()
        start = time.monotonic()
        # Prefer admin API probes; dockware/sales-channel host routing can break store-api probes.
        for endpoint, use_admin in [("/api/_info/version", True), ("/api/_action/system-info", True), ("/store-api/context", False)]:
            try:
                response = await self._request("GET", endpoint, use_admin_api=use_admin)
                elapsed = time.monotonic() - start
                self._success_count += 1
                detected = self._api_version_detected or self.api_version
                try:
                    data = response.json()
                    if isinstance(data, dict):
                        detected = str(data.get("version") or data.get("shopwareVersion") or data.get("apiVersion") or detected)
                except Exception:
                    pass
                return {
                    "status": "healthy",
                    "shop_url": self.shop_url,
                    "api_version": self.api_version,
                    "detected_version": detected,
                    "response_time_ms": int(elapsed * 1000),
                    "authenticated": self._token is not None and not self._token.is_expired,
                }
            except ShopwareAuthenticationError as exc:
                self._error_count += 1
                return {"status": "auth_error", "response_time_ms": int((time.monotonic() - start) * 1000), "error": str(exc)}
            except Exception:
                continue
        self._error_count += 1
        return {"status": "error", "response_time_ms": int((time.monotonic() - start) * 1000), "error": "No Shopware health endpoint responded successfully"}

    async def detect_version(self) -> str | None:
        """Attempt to detect the Shopware version."""
        try:
            response = await self._request("GET", "/api/_action/system-info", use_admin_api=True)
            data = response.json()
            version = data.get("version") or data.get("shopwareVersion") or data.get("apiVersion")
            if version:
                self._api_version_detected = str(version)
                return str(version)
        except Exception:
            pass
        return self.api_version

    # ── Configuration ───────────────────────────────────────────────────

    @property
    def request_count(self) -> int:
        return self._request_count

    @property
    def error_count(self) -> int:
        return self._error_count

    @property
    def success_count(self) -> int:
        return self._success_count

    @property
    def endpoint_stats(self) -> dict[str, int]:
        return self._endpoint_counts.copy()

    @property
    def is_authenticated(self) -> bool:
        return self._token is not None and not self._token.is_expired


    async def _request_binary(self, method: str, endpoint: str, *, content: bytes, content_type: str, params: dict[str, Any] | None = None) -> httpx.Response:
        token = await self._get_valid_token()
        headers = dict(token.authorization_header)
        headers["Content-Type"] = content_type
        if self.host_header:
            headers["Host"] = self.host_header
        await self._ensure_client()
        assert self._client is not None
        resp = await self._client.request(method, endpoint, params=params, content=content, headers=headers, timeout=max(self.timeout, 60.0))
        self._request_count += 1
        if resp.status_code >= 400:
            self._error_count += 1
            raise ShopwareAPIError(resp.status_code, resp.text, resp.text)
        self._success_count += 1
        return resp

    async def upload_product_media(self, *, file_path: str, file_name: str, mime_type: str = "image/jpeg", alt: str | None = None) -> str:
        import uuid
        await self._ensure_client()
        allowed_extensions = {"jpg", "jpeg", "png", "webp", "gif"}
        mime_extensions = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "image/gif": "gif"}
        ext = os.path.splitext(file_name)[1].lstrip(".").lower()
        if ext not in allowed_extensions:
            ext = mime_extensions.get(str(mime_type or "").lower(), "")
        if ext not in allowed_extensions:
            raise ShopwareAPIError(0, f"unsupported_media_type:{mime_type}:{file_name}")
        if ext == "jpeg":
            ext = "jpg"
        base = os.path.splitext(os.path.basename(file_name))[0]
        try:
            existing = await self._request(
                "POST",
                "/api/search/media",
                json_body={"filter": [{"type": "equals", "field": "fileName", "value": base}], "limit": 1},
                use_admin_api=True,
            )
            data_json = existing.json() if hasattr(existing, "json") else {}
            items = data_json.get("data") or []
            if items and items[0].get("id"):
                return str(items[0]["id"])
        except Exception:
            pass
        media_id = str(uuid.uuid4()).replace("-", "")
        await self._request("POST", "/api/media", json_body={"id": media_id, "alt": alt or file_name})
        with open(file_path, "rb") as f:
            data = f.read()
        await self._request_binary("POST", f"/api/_action/media/{media_id}/upload", params={"extension": ext, "fileName": base}, content=data, content_type=mime_type)
        return media_id

    async def resolve_manufacturer_id(self, name: str) -> str | None:
        import uuid
        clean_name = str(name or "").strip()
        if not clean_name:
            return None
        try:
            resp = await self._request(
                "POST",
                "/api/search/product-manufacturer",
                json_body={"filter": [{"type": "equals", "field": "name", "value": clean_name}], "limit": 1},
                use_admin_api=True,
            )
            body = resp.json() if hasattr(resp, "json") else {}
            rows = body.get("data") or []
            if rows and rows[0].get("id"):
                return str(rows[0]["id"])
        except Exception:
            pass
        manufacturer_id = str(uuid.uuid4()).replace("-", "")
        try:
            await self._request(
                "POST",
                "/api/product-manufacturer",
                json_body={"id": manufacturer_id, "name": clean_name},
                use_admin_api=False,
            )
            return manufacturer_id
        except Exception:
            resp = await self._request(
                "POST",
                "/api/search/product-manufacturer",
                json_body={"filter": [{"type": "equals", "field": "name", "value": clean_name}], "limit": 1},
                use_admin_api=True,
            )
            body = resp.json() if hasattr(resp, "json") else {}
            rows = body.get("data") or []
            return str(rows[0]["id"]) if rows and rows[0].get("id") else None

    async def get_product_with_media(self, product_id: str) -> dict[str, Any]:
        try:
            resp = await self._request(
                "POST",
                "/api/search/product",
                json_body={
                    "filter": [{"type": "equals", "field": "id", "value": str(product_id)}],
                    "associations": {"media": {}},
                    "limit": 1,
                },
                use_admin_api=True,
            )
            body = resp.json() if hasattr(resp, "json") else {}
            rows = body.get("data") or []
            return dict(rows[0]) if rows and isinstance(rows[0], dict) else {}
        except Exception:
            return {}

    async def upsert_product_with_media(self, product_id: str | None, payload: dict[str, Any], media_files: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        import uuid
        pid = str(product_id or payload.get("id") or uuid.uuid4()).replace("-", "")
        payload = dict(payload)
        payload["id"] = pid
        product_row = await self.get_product_with_media(pid) if product_id else {}
        existing_rows = [m for m in (product_row.get("media") or []) if isinstance(m, dict) and m.get("mediaId")]
        existing_by_media: dict[str, dict[str, Any]] = {str(m["mediaId"]): m for m in existing_rows}
        desired: list[tuple[str, str | None]] = [(str(m["mediaId"]), str(m.get("id")) if m.get("id") else None) for m in existing_rows]
        seen_media_ids = {mid for mid, _ in desired}
        for item in media_files or []:
            path = str(item.get("local_path") or item.get("path") or "")
            if not path or not os.path.exists(path):
                continue
            media_id = await self.upload_product_media(
                file_path=path,
                file_name=os.path.basename(path),
                mime_type=str(item.get("mime_type") or "image/jpeg"),
                alt=item.get("alt"),
            )
            if media_id not in seen_media_ids:
                desired.append((media_id, None))
                seen_media_ids.add(media_id)
        if desired:
            payload["media"] = [
                ({"id": pm_id, "mediaId": media_id, "position": i} if pm_id else {"mediaId": media_id, "position": i})
                for i, (media_id, pm_id) in enumerate(desired)
            ]
        requested_cover = str(payload.get("coverId") or "")
        target_media_id = ""
        if requested_cover in existing_by_media:
            target_media_id = requested_cover
        else:
            target_media_id = next((mid for mid, pm_id in desired if pm_id == requested_cover), "")
        if not target_media_id and desired:
            target_media_id = desired[0][0]
        payload.pop("coverId", None)
        try:
            if product_id:
                await self._request("PATCH", f"/api/product/{pid}", json_body=payload, use_admin_api=True)
            else:
                await self._request("POST", "/api/product", json_body=payload, use_admin_api=True)
        except ShopwareNotFoundError:
            await self._request("POST", "/api/product", json_body=payload, use_admin_api=True)
        refreshed = await self.get_product_with_media(pid)
        refreshed_rows = [m for m in (refreshed.get("media") or []) if isinstance(m, dict) and m.get("id")]
        cover_pm_id = next((str(m["id"]) for m in refreshed_rows if str(m.get("mediaId")) == target_media_id), "")
        if not cover_pm_id and refreshed_rows:
            cover_pm_id = str(refreshed_rows[0]["id"])
        if cover_pm_id:
            await self._request("PATCH", f"/api/product/{pid}", json_body={"coverId": cover_pm_id}, use_admin_api=True)
        payload["coverId"] = cover_pm_id or None
        return {"id": pid, "coverId": cover_pm_id or None, "coverMediaId": target_media_id or None, "media_count": len(refreshed_rows)}

    # ── Variant / configurator helpers ────────────────────────────────

    async def _find_or_create_property_group(self, name: str) -> str | None:
        import uuid
        clean = str(name or "").strip()
        if not clean:
            return None
        try:
            resp = await self._request("POST", "/api/search/property-group", json_body={"filter":[{"type":"equals","field":"name","value":clean}], "limit":1}, use_admin_api=True)
            rows = (resp.json() if hasattr(resp, "json") else {}).get("data") or []
            if rows and rows[0].get("id"):
                return str(rows[0]["id"])
        except Exception:
            pass
        gid = str(uuid.uuid4()).replace("-", "")
        try:
            await self._request("POST", "/api/property-group", json_body={"id": gid, "name": clean, "displayType": "text", "sortingType": "alphanumeric"}, use_admin_api=True)
            return gid
        except Exception:
            try:
                resp = await self._request("POST", "/api/search/property-group", json_body={"filter":[{"type":"equals","field":"name","value":clean}], "limit":1}, use_admin_api=True)
                rows = (resp.json() if hasattr(resp, "json") else {}).get("data") or []
                if rows and rows[0].get("id"):
                    return str(rows[0]["id"])
            except Exception:
                return None
        return None

    async def _find_or_create_property_option(self, group_id: str, name: str) -> str | None:
        import uuid
        clean = str(name or "").strip()
        if not group_id or not clean:
            return None
        try:
            resp = await self._request("POST", "/api/search/property-group-option", json_body={"filter":[{"type":"multi","operator":"and","queries":[{"type":"equals","field":"groupId","value":group_id},{"type":"equals","field":"name","value":clean}]}], "limit":1}, use_admin_api=True)
            rows = (resp.json() if hasattr(resp, "json") else {}).get("data") or []
            if rows and rows[0].get("id"):
                return str(rows[0]["id"])
        except Exception:
            pass
        oid = str(uuid.uuid4()).replace("-", "")
        try:
            await self._request("POST", "/api/property-group-option", json_body={"id": oid, "groupId": group_id, "name": clean}, use_admin_api=True)
            return oid
        except Exception:
            try:
                resp = await self._request("POST", "/api/search/property-group-option", json_body={"filter":[{"type":"multi","operator":"and","queries":[{"type":"equals","field":"groupId","value":group_id},{"type":"equals","field":"name","value":clean}]}], "limit":1}, use_admin_api=True)
                rows = (resp.json() if hasattr(resp, "json") else {}).get("data") or []
                if rows and rows[0].get("id"):
                    return str(rows[0]["id"])
            except Exception:
                return None
        return None

    async def find_product_id_by_number(self, product_number: str) -> str | None:
        pn = str(product_number or "").strip()
        if not pn:
            return None
        try:
            resp = await self._request("POST", "/api/search/product", json_body={"filter":[{"type":"equals","field":"productNumber","value":pn}], "limit":1, "includes":{"product":["id","productNumber","parentId"]}}, use_admin_api=True)
            rows = (resp.json() if hasattr(resp, "json") else {}).get("data") or []
            if rows and rows[0].get("id"):
                return str(rows[0]["id"])
        except Exception:
            return None
        return None

    async def upsert_grouped_variants(self, *, parent_payload: dict[str, Any], child_payloads: list[dict[str, Any]], option_axes: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        """Create/update a real Shopware parent+variant configurator structure.

        Non-destructive: never deletes existing products; uses upsert by productNumber/id.
        option_axes: [{name:'Color', values:[{sku:'...', value:'Red', option_id?}]}, ...]
        """
        import uuid
        parent = dict(parent_payload)
        parent_number = str(parent.get("productNumber") or parent.get("sku") or "").strip()
        if not parent_number:
            raise ShopwareAPIError(400, "missing_parent_productNumber")
        existing_parent = await self.find_product_id_by_number(parent_number)
        parent_id = str(existing_parent or parent.get("id") or uuid.uuid4()).replace("-", "")
        parent["id"] = parent_id

        # Resolve configurator option IDs
        option_id_by_sku: dict[str, list[str]] = {}
        config_settings: list[dict[str, Any]] = []
        for axis in option_axes or []:
            axis_name = str(axis.get("name") or "").strip()
            group_id = await self._find_or_create_property_group(axis_name)
            if not group_id:
                continue
            seen_opts: list[str] = []
            for v in axis.get("values") or []:
                sku = str(v.get("sku") or "").strip()
                opt_name = str(v.get("value") or "").strip()
                oid = str(v.get("option_id") or "").strip() or await self._find_or_create_property_option(group_id, opt_name)
                if not oid:
                    continue
                option_id_by_sku.setdefault(sku, []).append(oid)
                if oid not in seen_opts:
                    seen_opts.append(oid)
            if seen_opts:
                config_settings.append({"optionIds": seen_opts})

        if config_settings:
            parent["configuratorSettings"] = config_settings
            # parent should list in storefront; children selectable
            parent.setdefault("variantListingConfig", {"displayParent": True, "mainVariantId": None, "configuratorGroupConfig": []})

        # Upsert parent first (without children embedded for safer updates)
        parent_media = parent.pop("media_files", None) or []
        await self.upsert_product_with_media(parent_id, parent, media_files=parent_media if isinstance(parent_media, list) else [])

        child_results = []
        for child in child_payloads:
            cp = dict(child)
            child_number = str(cp.get("productNumber") or cp.get("sku") or "").strip()
            if not child_number:
                continue
            existing_child = await self.find_product_id_by_number(child_number)
            child_id = str(existing_child or cp.get("id") or uuid.uuid4()).replace("-", "")
            cp["id"] = child_id
            cp["parentId"] = parent_id
            opts = option_id_by_sku.get(child_number) or cp.get("optionIds") or []
            if opts:
                cp["options"] = [{"id": oid} for oid in opts]
            cp.setdefault("active", True)
            # children should not create duplicate storefront listings
            cp.pop("variantListingConfig", None)
            cm_media = cp.pop("media_files", None) or []
            res = await self.upsert_product_with_media(child_id, cp, media_files=cm_media if isinstance(cm_media, list) else [])
            child_results.append({"sku": child_number, "id": child_id, "option_ids": opts, **res})

        # Ensure parent has variant listing config referencing first child if needed
        if child_results and config_settings:
            try:
                await self._request("PATCH", f"/api/product/{parent_id}", json_body={"variantListingConfig": {"displayParent": True, "mainVariantId": child_results[0]["id"]}}, use_admin_api=True)
            except Exception:
                pass

        return {"status": "ok", "parent_id": parent_id, "parent_product_number": parent_number, "children": child_results, "configurator_settings_count": len(config_settings)}


    # Shopware Storefront sales-channel type id.
    STOREFRONT_TYPE_ID = "8a243080f92e4c719546314b577cf82b"

    async def _sales_channel_rows(self) -> list[dict[str, Any]]:
        """Fetch all sales-channels via the admin search API."""
        for endpoint, body in (
            ("/api/search/sales-channel", {"limit": 100}),
            ("/api/search/sales-channel", {}),
            ("/api/sales-channel", {}),
        ):
            try:
                response = await self._request("POST" if endpoint.startswith("/api/search") else "GET", endpoint, json_body=body, use_admin_api=True)
                data = response.json() if hasattr(response, "json") else {}
                rows = data.get("data") if isinstance(data, dict) else data
                items = rows if isinstance(rows, list) else []
                if items:
                    return [r for r in items if isinstance(r, dict)]
            except Exception:
                continue
        return []

    async def get_storefront_sales_channel_id(self) -> str | None:
        """Resolve the active Storefront sales channel.

        Priority: explicit ``SHOPWARE_STOREFRONT_SALES_CHANNEL_ID`` env override,
        then active Storefront-typed channel (typeId == ``8a243080f92e4c719546314b577cf82b``),
        preferring a channel whose domain matches the configured storefront URL.
        """
        env_id = (os.getenv("SHOPWARE_STOREFRONT_SALES_CHANNEL_ID") or os.getenv("SHOPWARE_SALES_CHANNEL_ID") or "").strip()
        if env_id:
            return env_id

        items = await self._sales_channel_rows()
        if not items:
            return None

        storefront_url = (os.getenv("SHOPWARE_STOREFRONT_URL") or os.getenv("STOREFRONT_URL") or self.shop_url or "").lower().rstrip("/")
        host_hint = ""
        for token in ("192.168.178.254", "8088", "localhost", "storefront"):
            if token in storefront_url:
                host_hint = token
                break

        def is_active(row: dict[str, Any]) -> bool:
            return row.get("active", True) is not False

        def is_storefront_type(row: dict[str, Any]) -> bool:
            sc_type = str(row.get("typeId") or row.get("type") or row.get("salesChannelType") or "")
            sc_name = str(row.get("name") or "")
            return self.STOREFRONT_TYPE_ID in sc_type or "storefront" in f"{sc_type} {sc_name}".lower()

        def domain_match(row: dict[str, Any]) -> bool:
            if not host_hint:
                return False
            domains = row.get("domains") or []
            hay = json.dumps(domains, ensure_ascii=False).lower()
            if host_hint in hay:
                return True
            for key in ("url", "domain"):
                if host_hint in str(row.get(key) or "").lower():
                    return True
            return False

        candidates = [r for r in items if is_active(r) and is_storefront_type(r)] or [r for r in items if is_active(r)]
        for row in candidates:
            if domain_match(row):
                return str(row.get("id") or "")
        for row in candidates:
            return str(row.get("id") or "")
        return None

    async def get_storefront_context(self) -> dict[str, Any]:
        """Resolve active Storefront context: sales channel + navigation category."""
        ctx: dict[str, Any] = {
            "sales_channel_id": None,
            "navigation_category_id": None,
            "language_id": None,
            "currency_id": None,
        }
        sales_channel_id = await self.get_storefront_sales_channel_id()
        ctx["sales_channel_id"] = sales_channel_id
        if sales_channel_id:
            try:
                resp = await self._request(
                    "POST",
                    "/api/search/sales-channel",
                    json_body={"filter": [{"type": "equals", "field": "id", "value": str(sales_channel_id)}], "limit": 1},
                    use_admin_api=True,
                )
                data = resp.json() if hasattr(resp, "json") else {}
                rows = data.get("data") or [] if isinstance(data, dict) else []
                items = rows if isinstance(rows, list) else []
                if items and isinstance(items[0], dict):
                    ctx["navigation_category_id"] = str(items[0].get("navigationCategoryId") or "") or None
            except Exception:
                pass
        return ctx

    async def sync_storefront_index(self, sales_channel_id: str | None = None) -> dict[str, Any]:
        """Trigger Shopware index/cache refresh for storefront product visibility."""
        result: dict[str, Any] = {"status": "ok", "refreshed": False, "sales_channel_id": sales_channel_id, "errors": []}
        channel_id = str(sales_channel_id or (await self.get_storefront_sales_channel_id()) or "") or None
        if not channel_id:
            result["errors"].append("ERR_STOREFRONT_CHANNEL_MISSING")
            return result
        try:
            # Shopware bulk search indexing endpoint (admin)
            resp = await self._request(
                "POST",
                "/api/_action/indexing",
                json_body={"indexId": "product_search", "forceRefresh": True, "salesChannelId": channel_id},
                use_admin_api=True,
            )
            result["status"] = "ok"
            result["refreshed"] = True
        except Exception as exc:
            result["status"] = "error"
            result["errors"].append(f"ERR_INDEX_REFRESH_FAILED:{str(exc)[:120]}")
        return result

# ── Module-level convenience ──────────────────────────────────────────────

async def create_shopware_connection(
    shop_url: str,
    client_id: str,
    client_secret: str,
    api_version: str = DEFAULT_API_VERSION,
    default_language: str | None = None,
) -> ShopwareConnectionManager:
    """Factory function to create a configured ShopwareConnectionManager."""
    cm = ShopwareConnectionManager(
        shop_url=shop_url,
        client_id=client_id,
        client_secret=client_secret,
        api_version=api_version,
        default_language=default_language,
    )
    await cm.__aenter__()
    return cm