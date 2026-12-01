#!/usr/bin/env python3
"""CLI / Startup-Hook: idempotently provision OmniRoute combos on a server.

Beispiele (pve04 / Production):

    python scripts/provision_omniroute_combos.py \
        --omniroute-url http://192.168.178.254:20128 \
        --credentials-file /root/.omni-enterprise-credentials.txt

    # oder vollständig über Umgebungsvariablen:
    OMNIROUTE_URL=http://192.168.178.254:20128 \
    OMNIROUTE_API_KEY=... python scripts/provision_omniroute_combos.py
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from services.omniroute_provisioner import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
