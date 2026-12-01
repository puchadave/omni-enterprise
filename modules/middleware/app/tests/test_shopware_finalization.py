"""Finalization tests: import limits, storefront payload, EK -> VK separation."""

from __future__ import annotations

import inspect
import os

from services.matterhorn_importer import MatterhornUniversalImporter, calculate_vk_from_ek
from services.pricing_engine import PricingEngine
from services.shopware_mapping_engine import build_shopware_product_payload


def test_default_import_limit_is_500(monkeypatch):
    monkeypatch.setenv("DEFAULT_IMPORT_LIMIT", "500")
    import services.sales_release_orchestrator as orch
    import services.matterhorn_importer as mi

    assert orch.DEFAULT_IMPORT_LIMIT == 500
    assert int(os.getenv("DEFAULT_IMPORT_LIMIT", "500") or 500) == 500
    assert inspect.signature(orch.select_products).parameters["limit"].default == 500
    assert inspect.signature(orch.import_to_shopware).parameters["limit"].default == 500
    assert inspect.signature(mi.MatterhornUniversalImporter.preview_products).parameters["limit"].default is None
    assert int(os.getenv("DEFAULT_IMPORT_LIMIT", "500") or 500) == 500


def test_pricing_engine_enforces_vk_greater_than_ek():
    engine = PricingEngine()
    result = engine.calculate(10.0, target_margin_pct=30.0, min_margin_pct=12.0, tax_rate=19.0, rounding="point_99")
    assert result["ek_net"] == 10.0
    assert result["vk_brutto"] > result["ek_net"]
    assert result["vk_net"] > result["ek_net"]
    assert result["margin_pct"] >= 12.0


def test_calculate_vk_from_ek_keeps_ek_below_vk():
    result = calculate_vk_from_ek(10.0, tax_rate=19.0, target_margin_pct=30.0, min_margin_pct=12.0, rounding="point_99")
    assert result["ek_net"] == 10.0
    assert result["vk_brutto"] > result["ek_net"]
    assert result["margin_abs"] > 0
    assert result["margin_pct"] >= 12.0


def _payload_product(**overrides):
    base = {
        "sku": "CLUB-001",
        "title": "Clubwear Bodycon Dress",
        "description": "Figurbetonter Clubwear-Bodycon mit Mesh-Ausschnitten.",
        "short_description": "K\u00f6rperbetonte Clubwear",
        "raw_description": "Figurbetonter Clubwear-Bodycon mit Mesh-Ausschnitten.",
        "categories": ["Clubwear"],
        "category": "Clubwear",
        "purchase_price": 10.0,
        "supplier_price": 10.0,
        "sale_price": 17.99,
        "retail_price": 17.99,
        "tax_rate": 19.0,
        "stock_quantity": 5,
        "stock": 5,
        "ean": "4006381333931",
        "keywords": "clubwear, bodycon, party",
        "meta_description": "Figurbetonter Clubwear Bodycon Dress f\u00fcr Party & Nightlife.",
        "seo_title": "Clubwear Bodycon Dress",
        "language_id": "de-DE",
    }
    base.update(overrides)
    return base


def test_build_shopware_payload_storefront_fields():
    payload = build_shopware_product_payload(
        _payload_product(),
        media_ids=["media-1"],
        cover_id="media-1",
        language_id="de-DE",
        sales_channel_id="sc-storefront-1",
        category_ids=["cat-1"],
        navigation_category_id="cat-root",
    )
    assert payload["visibilities"] == [{"salesChannelId": "sc-storefront-1", "visibility": 30}]
    assert payload["categories"] == ["cat-1"]
    assert payload["coverId"] == "media-1"
    assert payload["media"][0]["mediaId"] == "media-1"
    assert "de-DE" in payload["translations"]
    assert payload["translations"]["de-DE"]["metaTitle"]
    assert payload["translations"]["de-DE"]["metaDescription"]
    assert len(payload["translations"]["de-DE"]["metaTitle"]) <= 56
    assert len(payload["translations"]["de-DE"]["metaDescription"]) <= 155
    assert payload["taxId"]
    assert payload["active"] is True
    price_rows = payload["price"]
    purchase_rows = payload["purchasePrices"]
    assert price_rows and purchase_rows
    assert float(price_rows[0]["gross"]) > float(purchase_rows[0]["net"])
    assert float(price_rows[0]["net"]) > float(purchase_rows[0]["net"])


def test_build_shopware_payload_enforces_vk_above_ek():
    payload = build_shopware_product_payload(
        _payload_product(sale_price=10.0, purchase_price=10.0, retail_price=10.0),
        media_ids=["media-1"],
        cover_id="media-1",
        sales_channel_id="sc-storefront-1",
        category_ids=["cat-1"],
    )
    assert float(payload["price"][0]["gross"]) > float(payload["purchasePrices"][0]["net"])
