"""Container liveness probe for the EVSE Controller web process.

The app normally binds port 5000, but falls back to 5001 when 5000 is already
in use.  A container healthcheck must therefore try both ports; probing only
5000 would mark a perfectly healthy fallback instance as unhealthy.
"""

from __future__ import annotations

import os
import urllib.request
from typing import Iterable

DEFAULT_PORTS = (5000, 5001)


def ports() -> tuple[int, ...]:
    """Return the ports to probe, optionally overridden by an env var."""
    raw = os.environ.get("EVSE_HEALTH_PORTS", "")
    if not raw.strip():
        return DEFAULT_PORTS
    result = []
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        try:
            port = int(item)
        except ValueError:
            continue
        if 1 <= port <= 65535:
            result.append(port)
    return tuple(result) or DEFAULT_PORTS


def probe(port: int, timeout: float = 3.0) -> bool:
    """Return true when ``/healthz`` on *port* answers with HTTP 200."""
    url = f"http://127.0.0.1:{port}/healthz"
    with urllib.request.urlopen(url, timeout=timeout) as response:
        return int(getattr(response, "status", 0)) == 200


def check(ports_to_try: Iterable[int] | None = None, timeout: float = 3.0) -> bool:
    """Try each candidate port and return true on the first healthy one."""
    for port in ports_to_try or ports():
        try:
            if probe(port, timeout=timeout):
                return True
        except Exception:
            continue
    return False


def main() -> int:
    return 0 if check() else 1


if __name__ == "__main__":  # pragma: no cover - exercised by the container
    raise SystemExit(main())
