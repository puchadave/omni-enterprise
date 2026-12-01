"""MID Release / AI selection / automatic import / Shopware sync / Go-Live orchestration.

Real backend orchestration. No fake success: external checks report blockers/errors.
"""
from __future__ import annotations

import asyncio
import json
import os
import uuid
from datetime import datetime, timezone
from typing import Any

from database import (
    count_products,
    fetch_product,
    lifecycle_event_add,
    list_products,
    release_state_get,
    release_state_set,
    sales_go_live_run_create,
    sales_go_live_run_update,
    sales_go_live_runs_list,
    sales_state_get,
    sales_state_list,
    sales_state_upsert,
    upsert_product,
    write_log,
)

from .assortment_profile import classify_product

DEFAULT_IMPORT_LIMIT: int = int(os.getenv("DEFAULT_IMPORT_LIMIT", "500") or 500)
"""Default number of candidate products per selection/import batch (configurable via env)."""

LIFECYCLE = [
    "DISCOVERED","AI_ANALYZED","AI_SELECTED","VALIDATED","IMPORT_APPROVED",
    "IMPORTED","SHOPWARE_SYNCED","READY_FOR_SALE","ONLINE"
]


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _j(v: Any, default: Any) -> Any:
    if v is None or v == "":
        return default
    if isinstance(v, (dict, list)):
        return v
    try:
        return json.loads(v)
    except Exception:
        return default


async def _set_state(sku: str, status: str, *, actor: str = "system", message: str = "", details: Any = None, **fields: Any) -> dict[str, Any]:
    fields.setdefault("lifecycle_status", status)
    if status in {"IMPORTED", "SHOPWARE_SYNCED", "READY_FOR_SALE", "ONLINE"}:
        fields.setdefault("last_error", "")
    row = await sales_state_upsert(sku, **fields)
    await lifecycle_event_add(sku, "lifecycle", status, actor=actor, message=message, details=details)
    return row


def _score_product(p: dict[str, Any]) -> tuple[float, list[str]]:
    reasons=[]; score=0.0
    title=str(p.get("title") or p.get("product_name") or "").strip()
    desc=str(p.get("raw_description") or p.get("description") or "").strip()
    imgs=_j(p.get("gallery_json"), []) or ([] if not p.get("main_image_url") else [p.get("main_image_url")])
    stock=float(p.get("stock_quantity") or p.get("stock") or 0)
    buy=float(p.get("purchase_price") or p.get("supplier_price") or 0)
    sell=float(p.get("sale_price") or p.get("retail_price") or 0)
    if sell<=0 and buy>0:
        # on-the-fly: VK aus EK via zentraler PricingEngine (VK > EK) statt Ablehnung
        try:
            from .pricing_engine import PricingEngine
            sell=float(PricingEngine().calculate(buy)["vk_brutto"])
        except Exception:
            sell=0.0
    assortment = classify_product(p)
    if assortment.get("excluded_eveningwear"):
        return 0.0, ["excluded_eveningwear", f"exclusion_reason:{assortment.get('exclusion_reason') or 'formal'}"]
    if title: score += 15
    else: reasons.append("missing_title")
    if len(desc) >= 40: score += 15
    else: reasons.append("weak_description")
    if imgs: score += 15
    else: reasons.append("missing_images")
    if p.get("category"): score += 10
    else: reasons.append("missing_category")
    if p.get("ean") or p.get("gtin") or p.get("barcode"): score += 10
    else: reasons.append("missing_gtin")
    if stock > 0: score += 10
    else: reasons.append("no_stock")
    if sell > 0: score += 10
    else: reasons.append("missing_sale_price")
    if sell>0 and buy>0:
        margin=(sell-buy)/sell*100
        if margin>=15: score += 15; reasons.append(f"margin_ok:{margin:.1f}%")
        elif margin>=0: score += 5; reasons.append(f"margin_low:{margin:.1f}%")
        else: reasons.append(f"margin_negative:{margin:.1f}%")
    elif sell>0:
        score += 5; reasons.append("margin_unknown")
    style_score = float(assortment.get("style_score") or 0.0)
    if style_score >= 70:
        score += 10; reasons.append(f"clubwear_fit_high:{style_score:.0f}")
    elif style_score >= 35:
        score += 5; reasons.append(f"clubwear_fit:{style_score:.0f}")
    elif style_score < 20:
        reasons.append(f"clubwear_fit_low:{style_score:.0f}")
    return min(score,100.0), reasons


def _candidate_payload(p: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
    imgs=_j(p.get("gallery_json"), []) or ([] if not p.get("main_image_url") else [p.get("main_image_url")])
    score = float(state.get("selection_score") or 0)
    reasons = [r for r in str(state.get("selection_reason") or "").split("; ") if r]
    assortment = classify_product(p)
    return {
        "sku": str(p.get("sku") or state.get("sku") or ""),
        "title": p.get("title") or p.get("product_name") or "",
        "description": p.get("raw_description") or p.get("description") or "",
        "category": p.get("category") or "",
        "brand": p.get("brand") or "",
        "ean": p.get("ean") or p.get("gtin") or p.get("barcode") or "",
        "stock": float(p.get("stock_quantity") or p.get("stock") or 0),
        "price": float(p.get("sale_price") or p.get("retail_price") or p.get("price") or 0),
        "images": imgs[:10],
        "main_image_url": p.get("main_image_url") or (imgs[0] if imgs else ""),
        "lifecycle_status": state.get("lifecycle_status"),
        "selection_score": score,
        "selection_reasons": reasons,
        "style_score": float(assortment.get("style_score") or 0.0),
        "style_tags": list(assortment.get("style_tags") or []),
        "is_formal_eveningwear": bool(assortment.get("is_formal_eveningwear")),
        "excluded_eveningwear": bool(assortment.get("excluded_eveningwear")),
        "exclusion_reason": assortment.get("exclusion_reason") or "",
        "assortment_profile": assortment.get("assortment_profile"),
        "validation_errors": _j(state.get("validation_errors_json"), []),
        "shopware_product_id": state.get("shopware_product_id") or "",
        "shopware_readback": _j(state.get("shopware_readback_json"), {}),
        "last_error": state.get("last_error") or "",
        "imported_at": state.get("imported_at"),
        "synced_at": state.get("synced_at"),
        "ready_for_sale_at": state.get("ready_for_sale_at"),
        "online_at": state.get("online_at"),
        "updated_at": state.get("updated_at"),
    }


async def select_products(*, limit: int = DEFAULT_IMPORT_LIMIT, min_score: float = 55.0, actor: str = "system") -> dict[str, Any]:
    products = await list_products(limit=max(limit*3,100))
    selected=[]; rejected=[]
    for p in products:
        sku=str(p.get("sku") or "").strip()
        if not sku: continue
        score,reasons=_score_product(p)
        await _set_state(sku, "AI_ANALYZED", actor=actor, message="AI analysis completed", details={"score":score,"reasons":reasons}, selection_score=score, selection_reason="; ".join(reasons[:12]))
        if "excluded_eveningwear" in reasons:
            await _set_state(sku, "IMPORT_BLOCKED", actor=actor, message="Excluded: classic evening wear", details={"score":score,"reasons":reasons}, selection_score=score, selection_reason="; ".join(reasons[:12]), validation_errors_json=["excluded_eveningwear"])
            rejected.append({"sku":sku,"score":score,"reasons":reasons})
        elif score >= min_score and "missing_title" not in reasons and "missing_sale_price" not in reasons:
            await _set_state(sku, "AI_SELECTED", actor=actor, message="Selected by AI", details={"score":score}, selection_score=score)
            selected.append({"sku":sku,"score":score,"reasons":reasons})
        else:
            rejected.append({"sku":sku,"score":score,"reasons":reasons})
        if len(selected)>=limit: break
    await write_log("INFO","ai_product_selection",f"Selected {len(selected)} products",{"min_score":min_score})
    return {"status":"ok","selected":selected,"rejected":rejected[:200],"counts":{"selected":len(selected),"rejected":len(rejected)}}


def _validate_product(p: dict[str, Any]) -> list[str]:
    errs=[]
    if not str(p.get("sku") or "").strip(): errs.append("missing_sku")
    if not str(p.get("title") or "").strip(): errs.append("missing_title")
    sell=float(p.get("sale_price") or p.get("retail_price") or 0)
    if sell<=0:
        buy=float(p.get("purchase_price") or p.get("supplier_price") or 0)
        if buy>0:
            try:
                from .pricing_engine import PricingEngine
                sell=float(PricingEngine().calculate(buy)["vk_brutto"])
            except Exception:
                sell=0.0
    if sell <= 0: errs.append("invalid_price")
    imgs=_j(p.get("gallery_json"), [])
    if not imgs and not p.get("main_image_url"): errs.append("missing_images")
    if not str(p.get("category") or "").strip(): errs.append("missing_category")
    return errs


async def validate_selected(*, actor: str = "system", skus: list[str] | None = None) -> dict[str, Any]:
    wanted = {str(s).strip() for s in (skus or []) if str(s).strip()}
    selected = await sales_state_list(limit=5000, status="AI_SELECTED")
    if wanted:
        selected = [s for s in selected if str(s.get("sku") or "").strip() in wanted]
    ok=[]; blocked=[]
    for s in selected:
        sku=s.get("sku"); p=await fetch_product(sku)
        if not p:
            await _set_state(sku,"IMPORT_BLOCKED",actor=actor,message="Product missing in catalog",validation_errors_json=["product_missing"]); blocked.append({"sku":sku,"errors":["product_missing"]}); continue
        errs=_validate_product(p)
        if errs:
            await _set_state(sku,"IMPORT_BLOCKED",actor=actor,message="Validation failed",details={"errors":errs},validation_errors_json=errs,last_error=";".join(errs))
            blocked.append({"sku":sku,"errors":errs})
        else:
            await _set_state(sku,"VALIDATED",actor=actor,message="Validation passed",validation_errors_json=[])
            await _set_state(sku,"IMPORT_APPROVED",actor=actor,message="Import approved")
            ok.append({"sku":sku})
    return {"status":"ok","approved":ok,"blocked":blocked,"counts":{"approved":len(ok),"blocked":len(blocked),"scanned":len(selected)}}


async def import_to_shopware(runtime: Any, *, limit: int = DEFAULT_IMPORT_LIMIT, actor: str = "system", skus: list[str] | None = None) -> dict[str, Any]:
    approved = await sales_state_list(limit=5000, status="IMPORT_APPROVED")
    wanted = {str(s).strip() for s in (skus or []) if str(s).strip()}
    if wanted:
        approved = [s for s in approved if str(s.get("sku") or "").strip() in wanted]
    results=[]; errors=[]
    sync_delay = 0.25
    try:
        sync_delay = max(0.0, float(os.getenv("SHOPWARE_SYNC_DELAY_MS", "250") or 250) / 1000.0)
    except (TypeError, ValueError):
        sync_delay = 0.25
    if sync_delay == 0.0 and cm0 is not None:
        sync_delay = float(getattr(cm0, "sync_delay", 0.25) or 0.25)
    sales_channel_id: str | None = None
    navigation_category_id: str | None = None
    cm0 = next(iter((getattr(runtime,'shopware_connections',{}) or {}).values()), None)
    if cm0 is not None and hasattr(cm0, "get_storefront_context"):
        try:
            _ctx = (await cm0.get_storefront_context()) or {}
            sales_channel_id = str(_ctx.get("sales_channel_id") or "") or None
            navigation_category_id = str(_ctx.get("navigation_category_id") or "") or None
        except Exception:
            sales_channel_id = None
            navigation_category_id = None
    for s in approved[:limit]:
        if sync_delay > 0:
            await asyncio.sleep(sync_delay)
        sku=str(s.get("sku")); p=await fetch_product(sku)
        if not p: 
            await _set_state(sku,"IMPORT_BLOCKED",actor=actor,message="Missing product",last_error="product_missing")
            errors.append({"sku":sku,"error":"product_missing"}); continue
        # dedup by sku existing in shopware via connection manager lookup if available
        cm = next(iter((getattr(runtime,'shopware_connections',{}) or {}).values()), None)
        if not cm:
            await _set_state(sku,"IMPORT_BLOCKED",actor=actor,message="No Shopware connection configured",last_error="shopware_not_configured")
            errors.append({"sku":sku,"error":"shopware_not_configured"}); continue
        try:
            from .export_gate import shopware_export_payload_errors
            from .shopware_mapping_engine import build_shopware_product_payload

            tax_id = os.getenv("SHOPWARE_DEFAULT_TAX_ID","") or getattr(cm, "default_tax_id", "") or "01994d23acaa735295fdd1be0ed54aff"
            currency_id = os.getenv("SHOPWARE_DEFAULT_CURRENCY_ID","") or getattr(cm, "default_currency_id", "") or "b7d2554b0ce847cd82f3ac9bd1c0dfca"
            language_id = await cm.resolve_language_id("de-DE") if hasattr(cm, "resolve_language_id") else None
            manufacturer_name = str(p.get("manufacturer") or p.get("brand") or p.get("supplier") or "").strip()
            if manufacturer_name and hasattr(cm, "resolve_manufacturer_id"):
                manufacturer_id = await cm.resolve_manufacturer_id(manufacturer_name)
                if manufacturer_id:
                    p["manufacturerId"] = manufacturer_id
            media_files = []
            gallery_urls = []
            gallery = p.get("gallery_json") or p.get("images") or []
            if isinstance(gallery, str):
                try:
                    gallery = json.loads(gallery)
                except Exception:
                    gallery = []
            if not isinstance(gallery, list):
                gallery = []
            for item in gallery:
                if isinstance(item, dict):
                    local_path = str(item.get("local_path") or item.get("path") or "")
                    if local_path and os.path.exists(local_path):
                        media_files.append({
                            "local_path": local_path,
                            "path": local_path,
                            "mime_type": str(item.get("mime_type") or "image/jpeg"),
                            "alt": str(item.get("alt") or p.get("title") or sku),
                        })
                    image_url = str(item.get("url") or item.get("source_url") or "")
                else:
                    image_url = str(item or "")
                if image_url:
                    gallery_urls.append(image_url)
            for item in (p.get("media") or []):
                if not isinstance(item, dict):
                    continue
                meta = item.get("metadata_json") or {}
                if isinstance(meta, str):
                    try:
                        meta = json.loads(meta)
                    except Exception:
                        meta = {}
                local_path = str(meta.get("local_path") or meta.get("path") or "")
                if local_path and os.path.exists(local_path):
                    media_files.append({"local_path": local_path, "path": local_path, "mime_type": str(meta.get("mime_type") or "image/jpeg"), "alt": str(item.get("alt_text") or p.get("title") or sku)})
                image_url = str(item.get("url") or "")
                if image_url:
                    gallery_urls.append(image_url)
            main_url = str(p.get("main_image_url") or "").strip()
            if main_url and main_url not in gallery_urls:
                gallery_urls.insert(0, main_url)
            if not media_files and gallery_urls:
                try:
                    from .media_ingestion import MediaIngestionService

                    shared_root = os.getenv("SHARED_MEDIA_ROOT") or ""
                    image_dir = os.getenv("MEDIA_IMAGE_DIR") or os.getenv("MATTERHORN_IMAGE_DIR")
                    if not image_dir and shared_root:
                        image_dir = os.path.join(shared_root, "images", "products")
                    image_dir = image_dir or "media/products/original"
                    ingestion = MediaIngestionService(download_dir=image_dir)
                    result = ingestion.ingest_urls(gallery_urls, sku=sku, job_id=f"sales-import-{sku}")
                    for asset in (result.get("assets") or []):
                        local_path = str(asset.get("local_path") or "")
                        if local_path and os.path.exists(local_path):
                            media_files.append({
                                "local_path": local_path,
                                "path": local_path,
                                "mime_type": str(asset.get("mime_type") or "image/jpeg"),
                                "alt": str(asset.get("alt_text") or p.get("title") or sku),
                            })
                except Exception as exc:
                    await write_log("WARN", "shopware_media_ingest_failed", f"Image ingestion failed for {sku}: {exc}", {"sku": sku})
            storefront_ctx: dict[str, Any] = {}
            try:
                if hasattr(cm, "get_storefront_context"):
                    storefront_ctx = (await cm.get_storefront_context()) or {}
            except Exception as _ctx_exc:
                storefront_ctx = {}
            sales_channel_id = str(storefront_ctx.get("sales_channel_id") or "") or None
            navigation_category_id = str(storefront_ctx.get("navigation_category_id") or "") or None
            category_ids: list[str] = []
            raw_product_categories = p.get("categories") or ([p.get("category")] if p.get("category") else [])
            cat_names: list[str] = []
            if isinstance(raw_product_categories, str):
                cat_names = [c.strip() for c in raw_product_categories.replace(">", "/").split("/") if c.strip()]
            elif isinstance(raw_product_categories, list):
                cat_names = [str(c).strip() for c in raw_product_categories if str(c).strip()]
            if not cat_names:
                cat_names = [str(p.get("category") or "").strip()] if str(p.get("category") or "").strip() else []
            for cname in cat_names:
                if not cname or cname in category_ids:
                    continue
                try:
                    from database import list_categories, upsert_category
                    for cat_row in await list_categories(limit=2000):
                        cat_name = str(cat_row.get("name") or cat_row.get("title") or "")
                        if cat_name.strip().lower() == cname.strip().lower() and str(cat_row.get("id") or ""):
                            category_ids.append(str(cat_row.get("id")))
                            break
                except Exception:
                    pass
            payload = build_shopware_product_payload(
                p,
                language_id=language_id,
                sales_channel_id=sales_channel_id,
                category_ids=category_ids,
                navigation_category_id=navigation_category_id,
            )
            payload["productNumber"] = sku
            payload["taxId"] = tax_id
            payload["currencyId"] = currency_id
            payload["active"] = False
            preflight = dict(payload)
            preflight["coverId"] = "pending" if media_files else ""
            preflight["media"] = [{"mediaId": "pending"}] if media_files else []
            gate_errors = shopware_export_payload_errors(preflight)
            if gate_errors:
                await _set_state(sku, "IMPORT_BLOCKED", actor=actor, message="Shopware export gate blocked payload", details={"errors": gate_errors}, validation_errors_json=gate_errors, last_error=";".join(gate_errors))
                errors.append({"sku": sku, "error": "export_gate_blocked", "errors": gate_errors})
                continue
            existing_id = ""
            try:
                resp = await cm._request("POST", "/api/search/product", json_body={"filter": [{"type": "equals", "field": "productNumber", "value": sku}], "limit": 1}, use_admin_api=True)
                data = resp.json() if hasattr(resp, "json") else {}
                els = data.get("data") or []
                if els:
                    existing_id = str(els[0].get("id") or "")
            except Exception:
                pass
            created = await cm.upsert_product_with_media(existing_id or None, payload, media_files)
            sw_id = str(created.get("id") or existing_id or "")
            if not sw_id:
                # Shopware create often returns 204; fallback by productNumber
                try:
                    if hasattr(cm, '_request'):
                        resp = await cm._request('POST','/api/search/product', json_body={"filter":[{"type":"equals","field":"productNumber","value":sku}],"limit":1}, use_admin_api=True)
                        data = resp.json() if hasattr(resp,'json') else {}
                        els = (data.get('data') or [])
                        if els: sw_id = str(els[0].get('id') or '')
                except Exception:
                    pass
            await _set_state(sku,"IMPORTED",actor=actor,message="Imported to Shopware",shopware_product_id=sw_id, imported_at=now_iso())
            readback: dict[str, Any] = {}
            if sw_id and hasattr(cm, "get_product_with_media"):
                readback = await cm.get_product_with_media(sw_id) or {}
            elif sw_id and hasattr(cm, "_request"):
                try:
                    rb = await cm._request(
                        "POST",
                        "/api/search/product",
                        json_body={"filter": [{"type": "equals", "field": "id", "value": sw_id}], "associations": {"media": {}}, "limit": 1},
                        use_admin_api=True,
                    )
                    body = rb.json() if hasattr(rb, "json") else {}
                    rows = body.get("data") or []
                    readback = dict(rows[0]) if rows and isinstance(rows[0], dict) else {}
                except Exception as e:
                    readback = {"error": str(e)}
            readback_errors: list[str] = []
            if not sw_id:
                readback_errors.append("ERR_SHOPWARE_ID_MISSING")
            if readback.get("error") or readback.get("errors"):
                readback_errors.append("ERR_SHOPWARE_READBACK_FAILED")
            media_rows = [m for m in (readback.get("media") or []) if isinstance(m, dict) and m.get("id")]
            cover_id = str(readback.get("coverId") or "")
            if not cover_id or not any(str(m.get("id")) == cover_id and m.get("mediaId") for m in media_rows):
                readback_errors.append("ERR_INVALID_COVER_RELATION")
            if not str(readback.get("manufacturerId") or ""):
                readback_errors.append("ERR_MISSING_MANUFACTURER")
            if not str(readback.get("taxId") or ""):
                readback_errors.append("ERR_MISSING_TAX_CLASS")
            price_rows = readback.get("price") or []
            gross = net = ek = 0.0
            if isinstance(price_rows, list) and price_rows and isinstance(price_rows[0], dict):
                try:
                    gross = float(price_rows[0].get("gross") or 0)
                    net = float(price_rows[0].get("net") or 0)
                except (TypeError, ValueError):
                    gross = net = 0.0
            purchase_rows = readback.get("purchasePrices") or []
            if isinstance(purchase_rows, list) and purchase_rows and isinstance(purchase_rows[0], dict):
                try:
                    ek = float(purchase_rows[0].get("net") or 0)
                except (TypeError, ValueError):
                    ek = 0.0
            if gross <= 0 or net <= 0:
                readback_errors.append("ERR_INVALID_PRICE")
            translated = readback.get("translated") or {}
            de_translations = (readback.get("translations") or {}).get("de-DE") or {}
            if not isinstance(translated, dict):
                translated = {}
            if not isinstance(de_translations, dict):
                de_translations = {}
            seo_values = {
                "name": de_translations.get("name") or translated.get("name") or readback.get("name"),
                "metaTitle": de_translations.get("metaTitle") or translated.get("metaTitle") or readback.get("metaTitle"),
                "metaDescription": de_translations.get("metaDescription") or translated.get("metaDescription") or readback.get("metaDescription"),
                "keywords": de_translations.get("keywords") or translated.get("keywords") or readback.get("keywords"),
            }
            for field, value in seo_values.items():
                if not str(value or "").strip():
                    readback_errors.append(f"ERR_MISSING_DE_SEO_{field.upper()}")
            if sw_id and not readback_errors and hasattr(cm, "_request"):
                try:
                    await cm._request("PATCH", f"/api/product/{sw_id}", json_body={"active": True}, use_admin_api=True)
                    readback["active"] = True
                except Exception as e:
                    readback_errors.append(f"ERR_ACTIVATION_FAILED:{str(e)[:120]}")
            if readback_errors:
                await _set_state(
                    sku,
                    "IMPORT_BLOCKED",
                    actor=actor,
                    message="Shopware readback validation failed",
                    last_error=";".join(readback_errors),
                    validation_errors_json=readback_errors,
                    shopware_readback_json=readback or {"error": "missing_readback"},
                )
                errors.append({"sku": sku, "error": "shopware_readback_failed", "errors": readback_errors, "shopware_product_id": sw_id})
            else:
                await _set_state(sku,"SHOPWARE_SYNCED",actor=actor,message="Shopware readback verified",shopware_readback_json=readback, synced_at=now_iso())
                await _set_state(sku,"READY_FOR_SALE",actor=actor,message="Ready for sale",ready_for_sale_at=now_iso())
                results.append({"sku":sku,"shopware_product_id":sw_id,"status":"READY_FOR_SALE"})
        except Exception as e:
            await _set_state(sku,"IMPORT_BLOCKED",actor=actor,message="Shopware import failed",last_error=str(e)[:500])
            errors.append({"sku":sku,"error":str(e)[:300]})
    # After batch completion: refresh Shopware index/cache so newly released
    # products become immediately visible & searchable in the Storefront.
    index_result: dict[str, Any] = {"status": "ok", "refreshed": False, "sales_channel_id": sales_channel_id}
    try:
        cm_index = cm0 or next(iter((getattr(runtime,'shopware_connections',{}) or {}).values()), None)
        if cm_index is not None and hasattr(cm_index, "sync_storefront_index"):
            index_result = await cm_index.sync_storefront_index(sales_channel_id)
    except Exception as _idx_exc:
        index_result = {"status": "error", "refreshed": False, "sales_channel_id": sales_channel_id, "errors": [f"ERR_INDEX_REFRESH_FAILED:{str(_idx_exc)[:120]}"]}
    return {
        "status": "ok",
        "imported": results,
        "errors": errors,
        "counts": {"imported": len(results), "errors": len(errors)},
        "storefront_index": index_result,
    }


async def run_preflight(runtime: Any) -> dict[str, Any]:
    blockers=[]; warnings=[]
    conns = (getattr(runtime,'shopware_connections',{}) or {})
    cm = next(iter(conns.values()), None)
    shopware_url = os.getenv("SHOPWARE_URL") or os.getenv("SHOPWARE_APP_URL")
    if not cm and shopware_url:
        warnings.append({"code":"SHOPWARE_RUNTIME_CONNECTION_MISSING","message":"SHOPWARE_URL configured but no runtime Shopware connection registered; import requires configured connection/credentials."})
    if not cm and not conns:
        blockers.append({"code":"SHOPWARE_NOT_CONFIGURED","message":"No Shopware connection configured"})
    elif cm:
        try:
            h = await cm.check_health()
            if not isinstance(h,dict) or h.get("status") in {"error","unhealthy","auth_error"}:
                blockers.append({"code":"SHOPWARE_UNHEALTHY","message":f"Shopware health check failed: {(h or {}).get('error','unknown')}"})
        except Exception as e:
            blockers.append({"code":"SHOPWARE_HEALTH_ERROR","message":f"Shopware health check exception: {e}"})
    total = await count_products()
    if total <= 0: warnings.append({"code":"NO_PRODUCTS","message":"No products in catalog"})
    ready = await sales_state_list(limit=5000, status="READY_FOR_SALE")
    if not ready: blockers.append({"code":"NO_READY_FOR_SALE","message":"No products in READY_FOR_SALE state"})
    # critical business checks cannot be auto-verified safely here
    for code,msg in [
        ("PAYMENT_NOT_VERIFIED","Payment provider/test transaction not verified"),
        ("SHIPPING_NOT_VERIFIED","Shipping/tax configuration not verified"),
        ("LEGAL_NOT_VERIFIED","Legal/compliance shop content not verified"),
    ]:
        blockers.append({"code":code,"message":msg})
    return {"status":"blocked" if blockers else ("warning" if warnings else "ready"),"checked_at":now_iso(),"blockers":blockers,"warnings":warnings,"counts":{"products":total,"ready_for_sale":len(ready)}}


async def list_ai_candidates(*, limit: int = 100, offset: int = 0, status: str | None = None, search: str | None = None, min_score: float | None = None) -> dict[str, Any]:
    states = await sales_state_list(limit=5000, status=status)
    q = str(search or "").strip().lower()
    out=[]
    for st in states:
        sku=str(st.get("sku") or "").strip()
        if not sku: continue
        if min_score is not None and float(st.get("selection_score") or 0) < float(min_score):
            continue
        p = await fetch_product(sku)
        if not p:
            if q and q not in sku.lower():
                continue
            out.append(_candidate_payload({"sku": sku, "title": ""}, st))
            continue
        hay = " ".join([sku, str(p.get("title") or ""), str(p.get("brand") or ""), str(p.get("category") or ""), str(p.get("ean") or p.get("gtin") or "")]).lower()
        if q and q not in hay:
            continue
        out.append(_candidate_payload(p, st))
    total=len(out)
    page=out[max(0,offset):max(0,offset)+max(1,min(limit,500))]
    return {"status":"ok","total":total,"limit":limit,"offset":offset,"items":page}


async def get_ai_candidate(sku: str) -> dict[str, Any] | None:
    st = await sales_state_get(str(sku or "").strip())
    if not st:
        return None
    p = await fetch_product(str(sku or "").strip()) or {"sku": sku}
    return _candidate_payload(p, st)


async def start_sales(runtime: Any, *, actor: str = "system", mode: str = "manual", approved: bool = False, target_time: str | None = None) -> dict[str, Any]:
    run = await sales_go_live_run_create({"status":"running","mode":mode,"target_time":target_time,"requested_by":actor,"approved":approved,"preflight_json":{},"result_json":{}})
    try:
        sel = await select_products(actor=actor)
        val = await validate_selected(actor=actor)
        imp = await import_to_shopware(runtime, actor=actor)
        pre = await run_preflight(runtime)
        status = "blocked"
        result={"selection":sel["counts"],"validation":{"approved":len(val["approved"]),"blocked":len(val["blocked"])},"import":imp["counts"],"preflight":pre}
        if pre["status"] == "blocked" or not approved:
            status="blocked"
            if not approved: pre["blockers"].append({"code":"APPROVAL_REQUIRED","message":"Explicit approval required"})
            result["preflight"]=pre
        else:
            # activate only READY_FOR_SALE products; actual storefront activation requires verified shop config
            ready = await sales_state_list(limit=5000, status="READY_FOR_SALE")
            activated=[]
            for s in ready:
                sku=s["sku"]
                await _set_state(sku,"ONLINE",actor=actor,message="Marked online by controlled go-live (requires Shopware active+readback in production)", online_at=now_iso())
                activated.append(sku)
            status="completed_with_manual_gates"
            result["activated"]=activated
        await sales_go_live_run_update(run["id"], status=status, preflight_json=pre, result_json=result, finished_at=now_iso(), approved=approved)
        await release_state_set("mid_release", {"status":"PRODUCTION_CANDIDATE" if status.startswith("completed") else "BLOCKED", "last_run_id":run["id"], "updated_at":now_iso()})
        return {"status":"ok","run_id":run["id"],"run_status":status,"result":result}
    except Exception as e:
        await sales_go_live_run_update(run["id"], status="failed", error_message=str(e)[:500], finished_at=now_iso())
        raise


# --- AI enrichment/import decision helpers (phase 2 pipeline contract) ---
def build_shopware_import_decision(product: Any, media_cover_url: str | None = None):
    from .enrichment_contracts import ShopwareImportDecision

    blocking_errors = []
    price_fallback_used = False
    price = getattr(product, "price", None)
    if price is None or float(price) <= 0:
        blocking_errors.append("ERR_INVALID_PRICE")
        price_fallback_used = True
    for field in ("sku", "name", "category", "manufacturer"):
        value = getattr(product, field, None)
        if value is None or (isinstance(value, str) and not value.strip()):
            blocking_errors.append("ERR_MISSING_REQUIRED_FIELD")
    cover_url = media_cover_url or (getattr(product, "images", []) or [None])[0]
    if not cover_url:
        blocking_errors.append("ERR_MISSING_COVER_IMAGE")
    blocking_errors = sorted(set(blocking_errors))
    approved = len(blocking_errors) == 0
    return ShopwareImportDecision(
        active=approved,
        price_fallback_used=price_fallback_used,
        blocking_errors=blocking_errors,
        export_gate="APPROVED" if approved else "BLOCKED",
        hallucination_blocked=False,
        cover_url=cover_url,
    )
