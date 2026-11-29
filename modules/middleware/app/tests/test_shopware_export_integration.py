import pytest

from services import media_ingestion
from services import sales_release_orchestrator as sro
from services.export_gate import shopware_export_payload_errors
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

    async def resolve_language_id(self, locale):
        return LANGUAGE_ID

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
    ready = dict(payload)
    ready["coverId"] = "cover-1"
    ready["media"] = [{"mediaId": "cover-1", "position": 0}]
    assert shopware_export_payload_errors(ready) == []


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
    german = cm.payload["translations"]["de-DE"]
    assert german["name"] == "Clubwear Party Kleid"
    assert len(german["metaTitle"]) <= 56
    assert len(german["metaDescription"]) <= 155
    assert german["keywords"] == "party, mesh, bodycon"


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
