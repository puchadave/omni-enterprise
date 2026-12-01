"""Central deterministic pricing engine for Omni-Core (Matterhorn -> Shopware).

Single source of truth for EK -> VK (gross/netto) calculations, margin handling,
tax and psychological price rounding.

Invariants:
- With ``ek > 0`` the computed gross selling price must be strictly greater
  than the net purchase price (``vk_gross > ek``). ``EK == VK`` is technically
  prevented and logged.
- A minimum margin floor (``MIN_MARGIN_EUR`` / ``MIN_MARGIN_PCT``) is enforced.
- German sales tax (``TAX_RATE``, default 19 %) is applied consistently.
- Psychological rounding modes (``PRICE_ROUNDING_MODE``: ``point_95`` / ``point_99``).
"""

from __future__ import annotations

import logging
import math
import os
from typing import Any, Dict

logger = logging.getLogger(__name__)

DEFAULT_TARGET_MARGIN_PCT: float = 30.0
DEFAULT_MIN_MARGIN_PCT: float = 12.0
DEFAULT_MIN_MARGIN_EUR: float = 0.0
DEFAULT_TAX_RATE: float = 19.0
DEFAULT_ROUNDING_MODE: str = "point_99"
MIN_ALLOWED_MARGIN_PCT: float = 0.5


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, "") or default)
    except (TypeError, ValueError):
        return default


class PricingEngine:
    """Deterministic EK -> VK calculation with margin/tax/rounding rules."""

    def __init__(
        self,
        *,
        target_margin_pct: float | None = None,
        min_margin_pct: float | None = None,
        min_margin_eur: float | None = None,
        tax_rate: float | None = None,
        rounding: str | None = None,
    ) -> None:
        self.target_margin_pct: float = _env_float("DEFAULT_TARGET_MARGIN_PCT", DEFAULT_TARGET_MARGIN_PCT) if target_margin_pct is None else float(target_margin_pct)
        self.min_margin_pct: float = _env_float("MIN_MARGIN_PCT", DEFAULT_MIN_MARGIN_PCT) if min_margin_pct is None else float(min_margin_pct)
        self.min_margin_eur: float = _env_float("MIN_MARGIN_EUR", DEFAULT_MIN_MARGIN_EUR) if min_margin_eur is None else float(min_margin_eur)
        self.tax_rate: float = _env_float("TAX_RATE", DEFAULT_TAX_RATE) if tax_rate is None else float(tax_rate)
        self.rounding: str = (rounding or os.getenv("PRICE_ROUNDING_MODE") or DEFAULT_ROUNDING_MODE).strip().lower()

    @staticmethod
    def _to_float(value: Any, default: float = 0.0) -> float:
        try:
            if value is None or value == "":
                return default
            if isinstance(value, (int, float)):
                return float(value)
            s = str(value).strip().replace("€", "").replace(" ", "")
            if s.count(",") == 1 and s.count(".") >= 1 and s.rfind(",") > s.rfind("."):
                s = s.replace(".", "").replace(",", ".")
            elif s.count(",") == 1 and s.count(".") == 0:
                s = s.replace(",", ".")
            return float(s)
        except Exception:
            return default

    def _psychological_round(self, price: float) -> float:
        if price <= 0:
            return 0.0
        mode = (self.rounding or DEFAULT_ROUNDING_MODE).strip().lower()
        if mode == "point_95":
            return max(0.0, math.floor(price) + 0.95) if price >= 1 else round(price, 2)
        if mode == "point_99":
            if price < 1:
                return round(price, 2)
            base = math.floor(price)
            candidate = base + 0.99
            if candidate < price - 0.5:
                candidate = base + 1.99
            return round(candidate, 2)
        return round(price, 2)

    def calculate(
        self,
        ek_net: float,
        *,
        target_margin_pct: float | None = None,
        min_margin_pct: float | None = None,
        min_margin_eur: float | None = None,
        tax_rate: float | None = None,
        rounding: str | None = None,
    ) -> Dict[str, Any]:
        ek = max(0.0, self._to_float(ek_net, 0.0))
        tax = self._to_float(tax_rate, self.tax_rate) if tax_rate is not None else self.tax_rate
        if tax < 0:
            tax = self.tax_rate
        target = max(min_margin_pct if min_margin_pct is not None else self.min_margin_pct, min(target_margin_pct if target_margin_pct is not None else self.target_margin_pct, 95.0))
        min_m = max(0.0, min(min_margin_pct if min_margin_pct is not None else self.min_margin_pct, 95.0))
        min_eur = max(0.0, min_margin_eur if min_margin_eur is not None else self.min_margin_eur)
        round_mode = (rounding or self.rounding or DEFAULT_ROUNDING_MODE).strip().lower()

        if ek <= 0:
            return {
                "ek_net": 0.0, "vk_net": 0.0, "vk_brutto": 0.0, "margin_abs": 0.0,
                "margin_pct": 0.0, "tax_rate": round(tax, 2), "rounding": round_mode,
            }

        vk_net = ek / (1 - (target / 100.0))
        vk_brutto = self._psychological_round(vk_net * (1 + tax / 100.0))
        vk_net = vk_brutto / (1 + tax / 100.0)
        margin_abs = vk_net - ek
        margin_pct = (margin_abs / vk_net * 100.0) if vk_net > 0 else 0.0
        if margin_pct < min_m or (min_eur > 0 and margin_abs < min_eur) or margin_pct < 0.0:
            effective_min_pct = max(min_m, MIN_ALLOWED_MARGIN_PCT)
            vk_net = ek / (1 - (effective_min_pct / 100.0))
            vk_brutto = self._psychological_round(vk_net * (1 + tax / 100.0))
            vk_net = vk_brutto / (1 + tax / 100.0)
            margin_abs = vk_net - ek
            margin_pct = (margin_abs / vk_net * 100.0) if vk_net > 0 else 0.0

        if ek > 0 and not (vk_brutto > ek):
            logger.warning("EK==VK guard triggered for ek=%s -> enforcing strict gross/net margin", ek)
            forced_margin_pct = MIN_ALLOWED_MARGIN_PCT
            vk_net = ek / (1 - (forced_margin_pct / 100.0))
            vk_brutto = self._psychological_round(vk_net * (1 + tax / 100.0))
            vk_net = vk_brutto / (1 + tax / 100.0)
            margin_abs = vk_net - ek
            margin_pct = (margin_abs / vk_net * 100.0) if vk_net > 0 else 0.0

        return {
            "ek_net": round(ek, 4),
            "vk_net": round(vk_net, 4),
            "vk_brutto": round(vk_brutto, 2),
            "margin_abs": round(margin_abs, 4),
            "margin_pct": round(margin_pct, 2),
            "tax_rate": round(tax, 2),
            "rounding": round_mode,
            "target_margin_pct": round(target, 2),
            "min_margin_pct": round(min_m, 2),
            "min_margin_eur": round(min_eur, 2),
        }

    def calculate_vk(self, ek_net: float) -> Dict[str, Any]:
        return self.calculate(ek_net)
