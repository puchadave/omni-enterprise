"""Pricing-Backfill für bestehende Middleware-Produkte (VK > EK).

Führt die zentrale :class:`PricingEngine` für alle Produkte mit ``purchase_price > 0``
(oder ``supplier_price > 0`` / Matterhorn-Rohdaten) aus und persistiert ``sale_price``
(= ``vk_gross``/``vk_brutto`` > ``ek``), sowie ``vk_net``, ``margin_eur``, ``margin_pct``
(``raw_source_data_json.pricing`` + Ergebnis). Idempotent; ruft ``upsert_product`` auf.
"""
from __future__ import annotations

from typing import Any

from database import count_products, list_products, upsert_product
from services.pricing_engine import PricingEngine

_PAGE = 500


def _ek(p: dict[str, Any]) -> float:
    for key in ("purchase_price", "ek_price", "supplier_price", "cost", "ek", "purchasePrices"):
        v = p.get(key)
        if isinstance(v, str):
            try:
                v = float(v.replace(",", "."))
            except ValueError:
                v = 0.0
        try:
            f = float(v or 0.0)
        except (TypeError, ValueError):
            f = 0.0
        if f > 0:
            return f
    # Matterhorn rohdaten
    raw = p.get("raw_source_data_json") or p.get("raw_data") or {}
    if isinstance(raw, str):
        import json
        try:
            raw = json.loads(raw)
        except Exception:
            raw = {}
    if isinstance(raw, dict):
        for key in ("purchase_price", "ek", "supplier_price", "cost", "net_purchase_price"):
            try:
                f = float(raw.get(key) or 0.0)
            except (TypeError, ValueError):
                f = 0.0
            if f > 0:
                return f
    return 0.0


def _merged_raw(p: dict[str, Any], pricing: dict[str, Any]) -> Any:
    import json
    raw = p.get("raw_source_data_json") or p.get("raw_data") or {}
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:
            raw = {}
    if not isinstance(raw, dict):
        raw = {}
    return {**raw, "pricing": pricing}


async def recalculate_all_pricing(
    *,
    engine: PricingEngine | None = None,
    only_missing_sale_price: bool = False,
    limit: int | None = None,
) -> dict[str, Any]:
    eng = engine or PricingEngine()
    try:
        total = await count_products()
    except Exception:
        total = 0

    updated = 0
    skipped_no_ek = 0
    already_priced = 0
    errors = 0
    processed = 0
    items: list[dict[str, Any]] = []
    max_items = limit if limit else None

    offset = 0
    while True:
        batch = await list_products(limit=_PAGE, offset=offset)
        if not batch:
            break
        for p in batch:
            processed += 1
            if max_items and processed > max_items:
                break
            sku = str(p.get("sku") or "").strip()
            if not sku:
                skipped_no_ek += 1
                continue
            ek = _ek(p)
            if ek <= 0:
                skipped_no_ek += 1
                continue
            try:
                existing_sell = float(p.get("sale_price") or p.get("retail_price") or 0.0)
            except (TypeError, ValueError):
                existing_sell = 0.0
            if only_missing_sale_price and existing_sell > 0:
                already_priced += 1
                continue

            calc = eng.calculate(ek)
            sale_price = float(calc["vk_brutto"])
            pricing = {
                "ek_net": calc["ek_net"],
                "sale_price": sale_price,
                "vk_gross": calc["vk_brutto"],
                "vk_net": calc["vk_net"],
                "margin_eur": calc["margin_abs"],
                "margin_pct": calc["margin_pct"],
                "tax_rate": calc["tax_rate"],
                "rounding": calc["rounding"],
                "target_margin_pct": calc.get("target_margin_pct"),
                "min_margin_pct": calc.get("min_margin_pct"),
                "min_margin_eur": calc.get("min_margin_eur"),
                "invariant": "vk_gross > ek" if sale_price > ek else "EK_VK_VIOLATION",
            }
            try:
                await upsert_product(
                    sku=sku,
                    title=str(p.get("title") or p.get("product_name") or sku),
                    category=str(p.get("category") or ""),
                    supplier_price=float(p.get("supplier_price") or ek),
                    stock=int(p.get("stock") or p.get("stock_quantity") or 0),
                    source_hash=str(p.get("source_hash") or ""),
                    raw_description=str(p.get("raw_description") or p.get("description") or ""),
                    status=str(p.get("status") or "active"),
                    purchase_price=ek,
                    sale_price=sale_price,
                    force_update=True,
                    raw_source_data_json=_merged_raw(p, pricing),
                )
                updated += 1
                items.append({"sku": sku, "ek_net": calc["ek_net"], "sale_price": sale_price,
                              "vk_gross": calc["vk_brutto"], "vk_net": calc["vk_net"],
                              "margin_eur": calc["margin_abs"], "margin_pct": calc["margin_pct"],
                              "vk_gt_ek": sale_price > ek})
            except Exception:
                errors += 1
        if max_items and processed >= max_items:
            break
        if len(batch) < _PAGE:
            break
        offset += len(batch)

    return {
        "status": "ok",
        "total_products": total,
        "processed": processed,
        "updated": updated,
        "already_priced": already_priced,
        "skipped_no_ek": skipped_no_ek,
        "errors": errors,
        "vk_gt_ek": all(i["vk_gt_ek"] for i in items) if items else True,
        "sample": items[:10],
    }
