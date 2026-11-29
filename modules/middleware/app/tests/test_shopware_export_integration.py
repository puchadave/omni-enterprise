import pytest

from services import media_ingestion
from services import sales_release_orchestrator as sro
from services.export_gate import shopware_export_payload_errors
from services.shopware_connection_manager import ShopwareConnectionManager
from services.shopware_mapping_engine import build_shopware_product_payload

LANGUAGE_ID = "01994d239970718a8f44e92089b804dd"


class _Response:
    def __init__(self, data):
        self._data = data

    def json(self):
        return self._data


class FakeShopwareConnection:
    def __init__(self, cover_id="cover-1"):
        self.cover_id = cover_id
        self.payload = None
        self.media_files = None
        self.upsert_calls = 0
        self.active_patches = []

    async def resolve_language_id(self, locale):
        return LANGUAGE_ID

    async def resolve_manufacturer_id(self, name):
        return "manufacturer-1"

    async def get_product_with_media(self, product_id):
        return {
            "id": product_id,
            "name": "Clubwear Party Kleid",
            "metaTitle": "Clubwear Party Kleid",
            "metaDescription": "Clubwear Party Kleid",
            "keywords": "party, mesh, bodycon",
            "manufacturerId": "manufacturer-1",
            "taxId": "tax-1",
            "coverId": "pm-1",
            "media": [{"id": "pm-1", "mediaId": "media-0", "position": 0}],
            "price": [{"gross": 29.9, "net": 25.13}],
            "purchasePrices": [{"net": 10.0}],
            "translations": {LANGUAGE_ID: {"metaTitle": "SEO", "name": "Clubwear Party Kleid", "metaDescription": "Clubwear Party Kleid", "keywords": "party, mesh, bodycon"}},
        }

    async def upsert_product_with_media(self, product_id, payload, media_files):
        self.upsert_calls += 1
        sent = dict(payload)
        sent["id"] = product_id or "sw-new"
        if media_files:
            sent["media"] = [{"mediaId": f"media-{i}", "position": i} for i, _ in enumerate(media_files)]
            sent["coverId"] = "media-0"
        self.payload = sent
        self.media_files = media_files
        return {"id": sent["id"], "coverId": sent.get("coverId"), "media_count": len(media_files or [])}

    async def _request(self, method, endpoint, **kwargs):
        if method == "POST" and endpoint == "/api/search/product":
            return _Response({"data": []})
        if method in ("PATCH", "POST") and endpoint.startswith("/api/product/"):
            body = kwargs.get("json_body") or {}
            if "active" in body:
                self.active_patches.append(body["active"])
            return _Response({"data": {"id": endpoint.rsplit("/", 1)[-1], "coverId": self.cover_id, "translations": {LANGUAGE_ID: {"metaTitle": "SEO"}}}})
        if method == "GET" and endpoint.startswith("/api/product/"):
            return _Response({"data": {"id": "sw-new", "coverId": self.cover_id, "translations": {LANGUAGE_ID: {"metaTitle": "SEO"}}}})
        return _Response({"status": "ok"})


def _product(tmp_path=None, *, with_media=True):
    gallery = []
    if with_media:
        if tmp_path is None:
            image_path = "/tmp/omni-test-cover.png"
        else:
            image = tmp_path / "cover.png"
            image.write_bytes(b"\x89PNG\r\n\x1a\n")
            image_path = str(image)
        gallery = [{"local_path": image_path, "path": image_path, "mime_type": "image/png"}]
    return {
        "sku": "CW-IMPORT-TEST",
        "title": "<b>Clubwear</b>   Party  Kleid",
        "brand": "Testbrand",
        "manufacturer": "Testbrand",
        "manufacturerId": "manufacturer-1",
        "taxId": "tax-1",
        "seo_title": "X" * 80,
        "meta_description": "Y" * 200,
        "keywords": "party, mesh, bodycon",
        "sale_price": 29.9,
        "purchase_price": 10.0,
        "stock_quantity": 4,
        "gallery_json": gallery,
        "main_image_url": "https://example.invalid/cover.png",
    }


def test_payload_contains_german_translation_and_length_limits():
    payload = build_shopware_product_payload(_product(), language_id=LANGUAGE_ID)
    german = payload["translations"]["de-DE"]
    assert german["name"] == "Clubwear Party Kleid"
    assert len(german["metaTitle"]) == 56
    assert len(german["metaDescription"]) == 155
    assert german["keywords"] == "party, mesh, bodycon"
    assert payload["translations"][LANGUAGE_ID] == german
    assert payload["manufacturerId"] == "manufacturer-1"
    ready = dict(payload)
    ready["coverId"] = "cover-1"
    ready["media"] = [{"mediaId": "cover-1", "position": 0}]
    assert shopware_export_payload_errors(ready) == []


def test_payload_removes_model_number_and_brand_from_title_and_seo():
    product = _product()
    product.update({
        "sku": "233186",
        "title": "Sexy Set model 233186 Avanua",
        "brand": "Avanua",
        "manufacturer": "",
        "manufacturerId": "",
        "seo_title": "",
        "meta_description": "",
        "keywords": ["Sexy", "Set", "model", "233186", "Avanua"],
    })
    payload = build_shopware_product_payload(product, language_id=LANGUAGE_ID)
    german = payload["translations"]["de-DE"]
    assert german["name"] == "Sexy Set"
    assert german["metaTitle"] == "Sexy Set | Avanua"
    assert "233186" not in german["keywords"]
    assert "model" not in german["keywords"].lower()


def test_export_gate_requires_manufacturer_tax_and_valid_price():
    payload = build_shopware_product_payload(_product(), language_id=LANGUAGE_ID)
    payload["coverId"] = "cover-1"
    payload["media"] = [{"mediaId": "cover-1", "position": 0}]
    payload.pop("manufacturerId")
    payload["taxId"] = ""
    payload["price"][0]["net"] = payload["purchasePrices"][0]["net"]
    errors = shopware_export_payload_errors(payload)
    assert "ERR_MISSING_MANUFACTURER" in errors
    assert "ERR_MISSING_TAX_CLASS" in errors
    assert "ERR_MARGIN_NOT_POSITIVE" not in errors


@pytest.mark.asyncio
async def test_upsert_uses_product_media_id_as_cover(monkeypatch):
    calls = []

    async def fake_request(self, method, endpoint, **kwargs):
        calls.append((method, endpoint, kwargs))
        if method == "POST" and endpoint == "/api/search/product":
            return _Response({"data": [{
                "id": "p1",
                "media": [
                    {"id": "pm-1", "mediaId": "media-1", "position": 0},
                    {"id": "pm-2", "mediaId": "media-2", "position": 1},
                ],
            }]})
        return _Response({"data": {}})

    async def fake_upload(self, **kwargs):
        return "media-3"

    monkeypatch.setattr(ShopwareConnectionManager, "_request", fake_request)
    monkeypatch.setattr(ShopwareConnectionManager, "upload_product_media", fake_upload)
    cm = object.__new__(ShopwareConnectionManager)
    result = await cm.upsert_product_with_media("p1", {"name": "Produkt", "coverId": "media-2"}, [])
    assert result["coverId"] == "pm-2"
    cover_patches = [kwargs["json_body"] for method, endpoint, kwargs in calls if endpoint == "/api/product/p1" and kwargs.get("json_body", {}).get("coverId")]
    assert cover_patches and cover_patches[-1] == {"coverId": "pm-2"}


@pytest.mark.asyncio
async def test_resolve_manufacturer_reuses_existing_id(monkeypatch):
    async def fake_request(self, method, endpoint, **kwargs):
        assert endpoint == "/api/search/product-manufacturer"
        return _Response({"data": [{"id": "mfr-existing"}]})

    monkeypatch.setattr(ShopwareConnectionManager, "_request", fake_request)
    cm = object.__new__(ShopwareConnectionManager)
    assert await cm.resolve_manufacturer_id("Avanua") == "mfr-existing"


@pytest.mark.asyncio
async def test_resolve_manufacturer_create_skips_language_header(monkeypatch):
    calls = []

    async def fake_request(self, method, endpoint, **kwargs):
        calls.append((method, endpoint, kwargs))
        if endpoint == "/api/search/product-manufacturer":
            return _Response({"data": []})
        return _Response({})

    monkeypatch.setattr(ShopwareConnectionManager, "_request", fake_request)
    cm = object.__new__(ShopwareConnectionManager)
    manufacturer_id = await cm.resolve_manufacturer_id("Avanua")
    assert manufacturer_id
    create_call = next(call for call in calls if call[1] == "/api/product-manufacturer")
    assert create_call[2]["use_admin_api"] is False


@pytest.mark.asyncio
async def test_import_to_shopware_sends_media_and_german_seo(tmp_path, monkeypatch):
    product = _product(tmp_path)
    cm = FakeShopwareConnection()
    runtime = type("Runtime", (), {"shopware_connections": {"c": cm}})()

    async def fake_states(*args, **kwargs):
        return [{"sku": product["sku"], "status": "IMPORT_APPROVED"}]

    async def fake_fetch(sku):
        return product

    async def fake_set_state(*args, **kwargs):
        return {}

    monkeypatch.setattr(sro, "sales_state_list", fake_states)
    monkeypatch.setattr(sro, "fetch_product", fake_fetch)
    monkeypatch.setattr(sro, "_set_state", fake_set_state)

    result = await sro.import_to_shopware(runtime, actor="test", skus=[product["sku"]])

    assert result["counts"]["imported"] == 1
    assert cm.upsert_calls == 1
    assert cm.media_files and len(cm.media_files) == 1
    assert cm.payload["coverId"]
    assert cm.payload["media"][0]["mediaId"]
    assert cm.payload["manufacturerId"] == "manufacturer-1"
    german = cm.payload["translations"]["de-DE"]
    assert german["name"] == "Clubwear Party Kleid"
    assert len(german["metaTitle"]) <= 56
    assert len(german["metaDescription"]) <= 155
    assert german["keywords"] == "party, mesh, bodycon"
    assert cm.active_patches == [True]


@pytest.mark.asyncio
async def test_import_to_shopware_downloads_remote_images(tmp_path, monkeypatch):
    image = tmp_path / "downloaded.jpg"
    image.write_bytes(b"\xff\xd8\xff\xd9")
    product = _product(tmp_path, with_media=False)
    product["gallery_json"] = ["https://srv0.matterhorn-moda.de/pics_source/1142282.jpg"]
    product["main_image_url"] = product["gallery_json"][0]
    cm = FakeShopwareConnection()
    runtime = type("Runtime", (), {"shopware_connections": {"c": cm}})()

    class FakeIngestion:
        def __init__(self, download_dir):
            self.download_dir = download_dir

        def ingest_urls(self, urls, *, sku, job_id):
            assert urls and urls[0].startswith("https://")
            return {"cover_url": urls[0], "image_urls": urls, "errors": [], "assets": [{"local_path": str(image), "mime_type": "image/jpeg"}]}

    async def fake_states(*args, **kwargs):
        return [{"sku": product["sku"], "status": "IMPORT_APPROVED"}]

    async def fake_fetch(sku):
        return product

    async def fake_set_state(*args, **kwargs):
        return {}

    monkeypatch.setattr(media_ingestion, "MediaIngestionService", FakeIngestion)
    monkeypatch.setattr(sro, "sales_state_list", fake_states)
    monkeypatch.setattr(sro, "fetch_product", fake_fetch)
    monkeypatch.setattr(sro, "_set_state", fake_set_state)

    result = await sro.import_to_shopware(runtime, actor="test", skus=[product["sku"]])

    assert result["counts"]["imported"] == 1
    assert cm.upsert_calls == 1
    assert cm.media_files[0]["local_path"] == str(image)
    assert cm.payload["coverId"]


@pytest.mark.asyncio
async def test_import_to_shopware_blocks_without_cover(tmp_path, monkeypatch):
    product = _product(tmp_path, with_media=False)
    product["gallery_json"] = []
    cm = FakeShopwareConnection()
    runtime = type("Runtime", (), {"shopware_connections": {"c": cm}})()

    async def fake_states(*args, **kwargs):
        return [{"sku": product["sku"], "status": "IMPORT_APPROVED"}]

    async def fake_fetch(sku):
        return product

    async def fake_set_state(*args, **kwargs):
        return {}

    monkeypatch.setattr(sro, "sales_state_list", fake_states)
    monkeypatch.setattr(sro, "fetch_product", fake_fetch)
    monkeypatch.setattr(sro, "_set_state", fake_set_state)

    result = await sro.import_to_shopware(runtime, actor="test", skus=[product["sku"]])

    assert result["counts"]["imported"] == 0
    assert result["errors"][0]["error"] == "export_gate_blocked"
    assert "ERR_MISSING_COVER_IMAGE" in result["errors"][0]["errors"]
    assert cm.upsert_calls == 0
