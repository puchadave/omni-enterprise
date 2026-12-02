"""Deterministic grouping of standalone sibling products into variant families.

Non-destructive: never deletes products/SKUs/slugs. Assigns additive
`variant_group_key`/`variant_group_source` used for PLP dedupe and PDP sibling switching.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from typing import Any, Iterable

COLOR_TOKENS = {
    "schwarz","black","weiss","weiß","white","rot","red","blau","blue","gruen","grün","green",
    "gelb","yellow","pink","rosa","rose","lila","purple","violett","violet","orange","grau","grey","gray",
    "beige","braun","brown","nude","gold","silber","silver","khaki","olive","mint","turquoise","tuerkis",
    "petrol","bordeaux","burgundy","creme","cream","ivory","navy","coral","koralle","multi","multicolor",
}
SIZE_TOKENS = {
    "xxs","xs","s","m","l","xl","xxl","xxxl","2xl","3xl","4xl","5xl","onesize","one-size","uni",
    "34","36","38","40","42","44","46","48","50","52","54","56",
}
FINISH_TOKENS = {
    "matt","matte","glanz","glossy","gloss","satin","seide","silk","leder","leather","lack","latex",
    "velvet","samt","denim","jeans","mesh","cotton","baumwolle","linen","leinen","metallic","glitter",
}
VARIANT_ATTR_NAMES = {"color","colour","farbe","size","groesse","größe","length","laenge","länge","finish","material","oberflaeche","oberfläche","variant","variante"}


def _norm_text(value: Any) -> str:
    txt = str(value or "").strip().lower()
    if not txt:
        return ""
    txt = unicodedata.normalize("NFKD", txt)
    txt = "".join(ch for ch in txt if not unicodedata.combining(ch))
    txt = txt.replace("ß", "ss")
    txt = re.sub(r"[^a-z0-9]+", " ", txt)
    return re.sub(r"\s+", " ", txt).strip()


def _tokens(value: Any) -> set[str]:
    n = _norm_text(value)
    return set(n.split()) if n else set()


def _stable_key(prefix: str, *parts: Any) -> str:
    raw = "|".join(_norm_text(p) for p in parts if _norm_text(p))
    digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:24] if raw else hashlib.sha1(prefix.encode()).hexdigest()[:24]
    return f"vg:{prefix}:{digest}"


def extract_variant_axes(product: dict[str, Any]) -> dict[str, str]:
    axes: dict[str, str] = {}
    title_tokens = _tokens(product.get("title")) | _tokens(product.get("ai_title")) | _tokens(product.get("short_description"))
    sku_norm = _norm_text(product.get("sku"))

    def _set(axis: str, val: str) -> None:
        v = _norm_text(val)
        if v and axis not in axes:
            axes[axis] = v

    for tok in title_tokens:
        if tok in COLOR_TOKENS:
            _set("color", tok)
        if tok in SIZE_TOKENS:
            _set("size", tok)
        if tok in FINISH_TOKENS:
            _set("finish", tok)

    # attribute/variant records from DB/API shape
    for attr in (product.get("attributes") or []):
        if not isinstance(attr, dict):
            continue
        name = _norm_text(attr.get("name") or attr.get("key") or attr.get("attribute"))
        val = _norm_text(attr.get("value") or attr.get("val"))
        if not name or not val:
            continue
        if name in {"color", "colour", "farbe"} or "color" in name or "farb" in name:
            for t in _tokens(val):
                if t in COLOR_TOKENS:
                    _set("color", t)
                    break
            _set("color", val)
        if name in {"size", "groesse", "grosse"} or "size" in name or "groess" in name:
            for t in _tokens(val):
                if t in SIZE_TOKENS:
                    _set("size", t)
                    break
            _set("size", val)
        if name in {"finish", "material", "oberflaeche", "oberflache"} or "finish" in name or "material" in name:
            for t in _tokens(val):
                if t in FINISH_TOKENS:
                    _set("finish", t)
                    break

    for v in (product.get("variants") or []):
        if not isinstance(v, dict):
            continue
        attrs = v.get("attributes_json") or v.get("attributes") or {}
        if isinstance(attrs, dict):
            for k, av in attrs.items():
                nk, nv = _norm_text(k), _norm_text(av)
                if not nk or not nv:
                    continue
                if nk in {"color", "colour", "farbe"}:
                    _set("color", nv)
                elif nk in {"size", "groesse", "grosse"}:
                    _set("size", nv)
                elif nk in {"finish", "material"}:
                    _set("finish", nv)

    # SKU suffix hint: ABC-123-RED / ABC123_BLK
    if sku_norm:
        tail = re.split(r"[\s\-_]+", sku_norm)
        for t in reversed(tail[-3:]):
            if t in COLOR_TOKENS:
                _set("color", t)
            if t in SIZE_TOKENS:
                _set("size", t)
            if t in FINISH_TOKENS:
                _set("finish", t)
    return axes


def base_title(title: Any, axes: dict[str, str] | None = None) -> str:
    n = _norm_text(title)
    if not n:
        return ""
    toks = n.split()
    remove = set(COLOR_TOKENS) | set(SIZE_TOKENS) | set(FINISH_TOKENS)
    if axes:
        for v in axes.values():
            remove |= set(_tokens(v))
    out = [t for t in toks if t not in remove and not re.fullmatch(r"[0-9]{1,3}", t)]
    base = " ".join(out).strip()
    base = re.sub(r"\b(variante|variant|farbe|color|size|groesse|grosse)\b", " ", base)
    base = re.sub(r"\s+", " ", base).strip(" -_/")
    return base or n


def sku_base(sku: Any) -> str:
    n = _norm_text(sku)
    if not n:
        return ""
    # remove common variant tails
    n = re.sub(r"\b(" + "|".join(map(re.escape, sorted(COLOR_TOKENS | SIZE_TOKENS | FINISH_TOKENS, key=len, reverse=True))) + r")\b", " ", n)
    n = re.sub(r"\s+", " ", n).strip()
    parts = [p for p in re.split(r"[\s]+", n) if p]
    if not parts:
        return ""
    # keep leading stable stem; drop short trailing variant-like token
    if len(parts) > 1 and len(parts[-1]) <= 4:
        parts = parts[:-1]
    stem = " ".join(parts).strip(" -_")
    return stem


def compute_variant_group(product: dict[str, Any], candidates: Iterable[dict[str, Any]] | None = None) -> tuple[str, str]:
    """Return (variant_group_key, variant_group_source). Deterministic, non-destructive."""
    sku = str(product.get("sku") or "").strip()
    if not sku:
        return ("vg:ungrouped:unknown", "fallback")

    existing = str(product.get("variant_group_key") or "").strip()
    parent = str(product.get("parent_sku") or "").strip()
    if parent:
        return (_stable_key("parent", parent), "parent_sku")
    if existing and not existing.startswith("vg:ungrouped:"):
        return (existing, str(product.get("variant_group_source") or "existing"))

    axes = extract_variant_axes(product)
    btitle = base_title(product.get("title") or product.get("ai_title"), axes)
    brand = _norm_text(product.get("brand") or product.get("manufacturer"))
    category = _norm_text(product.get("category"))
    sbase = sku_base(sku)

    # strong evidence from explicit shared stem with other candidates
    if candidates:
        sibs = []
        for c in candidates:
            if str(c.get("sku") or "") == sku:
                continue
            c_axes = extract_variant_axes(c)
            c_base = base_title(c.get("title") or c.get("ai_title"), c_axes)
            same_brand = _norm_text(c.get("brand") or c.get("manufacturer")) == brand
            same_cat = _norm_text(c.get("category")) == category
            title_sim = bool(btitle and c_base and (btitle == c_base or btitle in c_base or c_base in btitle))
            sku_sim = bool(sbase and sku_base(c.get("sku")) == sbase)
            if same_brand and same_cat and (title_sim or sku_sim):
                sibs.append(c)
        if sibs:
            axis_hint = "color" if any("color" in extract_variant_axes(c) or "color" in axes for c in sibs) else "size" if any("size" in extract_variant_axes(c) or "size" in axes for c in sibs) else "variant"
            stem = btitle or sbase or sku
            return (_stable_key(axis_hint, brand, category, stem), "heuristic")

    # conservative fallback: stable singleton key
    stem = btitle or sbase or sku
    has_axis = bool(axes)
    if has_axis and (brand or category) and stem:
        return (_stable_key("single", brand, category, stem), "heuristic-single")
    return (f"vg:ungrouped:{_norm_text(sku).replace(' ', '-')}", "singleton")


def group_products(products: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for p in products:
        key, src = compute_variant_group(p, products)
        p["variant_group_key"] = key
        p["variant_group_source"] = src
        grouped.setdefault(key, []).append(p)
    # second pass: collapse singleton heuristic groups that ended up alone into stable ungrouped key
    for key, items in list(grouped.items()):
        if len(items) == 1 and items[0].get("variant_group_source") == "heuristic-single":
            sku = str(items[0].get("sku") or "unknown")
            nk = f"vg:ungrouped:{_norm_text(sku).replace(' ', '-')}"
            if nk != key:
                items[0]["variant_group_key"] = nk
                items[0]["variant_group_source"] = "singleton"
                grouped[nk] = items
                del grouped[key]
    return grouped


def representative_sku(items: list[dict[str, Any]]) -> str:
    if not items:
        return ""
    def score(p: dict[str, Any]) -> tuple[int, int, str]:
        img = 1 if str(p.get("main_image_url") or "").strip() else 0
        stock = int(p.get("stock_quantity") or p.get("stock") or 0)
        return (img, stock, str(p.get("sku") or ""))
    return str(sorted(items, key=score, reverse=True)[0].get("sku") or "")
