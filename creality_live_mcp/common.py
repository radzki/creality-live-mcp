"""Settings and helpers shared by the server and the platform modules."""
from __future__ import annotations

import os
import urllib.request

PORT = int(os.environ.get("CREALITY_LIVE_INSPECTOR_PORT", "9230"))
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
