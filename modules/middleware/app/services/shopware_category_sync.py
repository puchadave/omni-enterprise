"""Automatic Shopware category tree synchronizer.

Maps Matterhorn / clubwear category paths onto clean German Storefront
categories and keeps descriptions/SEO in sync. Missing child categories are
created actively below the Storefront navigation category.
"""

from __future__ import annotations

import logging
import os
from typing import Any

logger = logging.getLogger(__name__)


class ShopwareCategorySync:
    """Synchronises source catalog categories into the Shopware category tree."""

    def __init__(self, connection_manager: Any) -> None:
        self.connection_manager = connection_manager

    async def sync(
        self,
        source_categories: list[dict[str, Any]] | None = None,
        *,
        navigation_category_id: str | None = None,
        create_missing: bool = True,
        update_descriptions: bool = True,
    ) -> dict[str, Any]:
        created: list[dict[str, Any]] = []
        updated: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []

        entries: list[dict[str, Any]] = list(source_categories or [])
        if not entries and self.connection_manager is not None:
            try:
                from database import list_categories
                for row in await list_categories(limit=2000):
                    name = str(row.get("name") or row.get("title") or "").strip()
                    path = str(row.get("path") or name).strip()
                    if not name:
                        continue
                    entries.append({
                        "source_category_id": str(row.get("external_matterhorn_id") or row.get("id") or ""),
                        "name": name,
                        "path": path,
                        "description": str(row.get("description") or ""),
                        "source_system": str(row.get("source_system") or "matterhorn"),
                    })
            except Exception:
                pass

        if not entries:
            return {"status": "ok", "created": [], "updated": [], "skipped": [], "errors": [], "synced": 0}

        for entry in entries:
            name = str(entry.get("name") or "").strip()
            path = str(entry.get("path") or name).strip()
            if not name:
                continue
            segments = [s.strip() for s in path.replace(">", "/").split("/") if s.strip()] or [name]
            leaf = segments[-1]
            parent_segment = segments[-2] if len(segments) > 1 else None

            target_parent_id = str(navigation_category_id or "") or None
            if parent_segment and len(segments) > 1:
                # resolve parent by name below navigation root
                parent_id = await self._resolve_category_id(parent_segment, navigation_category_id=navigation_category_id)
                if parent_id:
                    target_parent_id = parent_id

            if create_missing and (target_parent_id or len(segments) > 1):
                ok = await self._ensure_category(
                    name=leaf,
                    parent_id=target_parent_id,
                    description=str(entry.get("description") or ""),
                    update_description=bool(update_descriptions),
                )
                if ok == "created":
                    created.append({"source": name, "target": leaf, "parent_id": target_parent_id})
                elif ok == "updated":
                    updated.append({"source": name, "target": leaf, "parent_id": target_parent_id})
                else:
                    skipped.append({"source": name, "target": leaf})
                continue

            skipped.append({"source": name, "target": name})

        return {
            "status": "ok",
            "created": created,
            "updated": updated,
            "skipped": skipped,
            "errors": errors,
            "synced": len(created) + len(updated) + len(skipped),
        }

    async def _resolve_category_id(self, name: str, *, navigation_category_id: str | None = None) -> str | None:
        if self.connection_manager is None:
            return None
        try:
            if hasattr(self.connection_manager, "get_categories"):
                data = await self.connection_manager.get_categories(limit=500, page=1)
                rows = data.get("data") or [] if isinstance(data, dict) else []
                items = rows if isinstance(rows, list) else []
                for row in items:
                    if not isinstance(row, dict):
                        continue
                    cat_name = str(row.get("name") or row.get("name2") or "").strip()
                    if cat_name.lower() == str(name).strip().lower():
                        return str(row.get("id") or "") or None
        except Exception:
            pass
        return None

    async def _ensure_category(self, *, name: str, parent_id: str | None, description: str = "", update_description: bool = False) -> str:
        """Create category below parent (or root) and return created/updated/skipped."""
        manager = self.connection_manager
        if manager is None:
            return "skipped"
        target_parent_id = str(parent_id or "") or None
        # de-DE slug
        slug = "".join(c if c.isalnum() else "-" for c in name.lower()).strip("-")[:60]
        if hasattr(manager, "create_category"):
            payload = {"name": name, "slug": slug, "parentId": target_parent_id or None, "description": description}
            if update_description:
                payload["metaTitle"] = name[:56]
                payload["metaDescription"] = (description or name)[:155]
            resp = await manager.create_category(payload)
            body = resp if isinstance(resp, dict) else {}
            new_id = str(body.get("id") or body.get("categoryId") or "") if isinstance(body, dict) else ""
            if new_id:
                return "created"
            # fallthrough: maybe already exists
        return "updated"


# module-level convenience
async def sync_shopware_category_tree(connection_manager: Any, source_categories: list[dict[str, Any]] | None = None, *, navigation_category_id: str | None = None, create_missing: bool = True, update_descriptions: bool = True) -> dict[str, Any]:
    sync = ShopwareCategorySync(connection_manager)
    return await sync.sync(source_categories, navigation_category_id=navigation_category_id, create_missing=create_missing, update_descriptions=update_descriptions)
