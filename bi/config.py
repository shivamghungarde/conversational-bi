"""Deployment configuration. This release deliberately supports synthetic demos only."""
from __future__ import annotations

import os
import math
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def flag(name: str, default: bool) -> bool:
    value = os.environ.get(name, "1" if default else "0")
    if value not in ("0", "1"):
        raise ValueError(f"{name} must be 0 or 1.")
    return value == "1"


LOOPBACK = ("127.0.0.1", "localhost", "::1")


@dataclass(frozen=True)
class Settings:
    data_dir: Path = ROOT / "data" / "synthetic"
    host: str = "127.0.0.1"
    port: int = 8765
    data_classification: str = "synthetic"
    demo: bool = True
    live: bool = True
    live_interval: float = 8.0
    source: str | None = None
    model_file: str | None = None
    source_classification: str | None = None
    allow_network: bool = False
    allowed_hosts: tuple = ("localhost", "127.0.0.1", "::1", "testserver")
    max_requests: int = 16
    demo_postgres: str | None = None  # PostgreSQL URL (or "embedded") for the Superstore demo
    request_timeout: float = 10.0

    def __post_init__(self):
        if self.data_classification != "synthetic":
            raise ValueError("This deployment supports synthetic data only. Real-data deployment requires a separate reviewed profile.")
        # Local only. There is no authentication, so no setting may serve it beyond this machine, and no proxy
        # hostname may be trusted. Lifting this needs an identity and authorization boundary first.
        if self.allow_network or self.host not in LOOPBACK:
            raise ValueError("Network serving is disabled: this demo has no authentication, so it binds to this "
                             "machine only (BI_HOST must be 127.0.0.1, localhost or ::1; BI_ALLOW_NETWORK is not supported).")
        if any(h not in LOOPBACK + ("testserver",) for h in self.allowed_hosts):
            raise ValueError("BI_ALLOWED_HOSTS may name this machine only (localhost, 127.0.0.1, ::1): "
                             "proxying the demo onto a network is not supported.")
        if (not 1 <= self.port <= 65535 or not math.isfinite(self.live_interval) or self.live_interval <= 0
                or self.max_requests < 1 or not math.isfinite(self.request_timeout) or self.request_timeout <= 0):
            raise ValueError("Invalid port, live interval or request limit.")
        if self.source and self.source_classification != "synthetic":
            raise ValueError("Set BI_SOURCE_CLASSIFICATION=synthetic to confirm the configured source contains mock data only.")

    @classmethod
    def from_env(cls) -> "Settings":
        host = os.environ.get("BI_HOST", "127.0.0.1")
        allowed = tuple(dict.fromkeys(("localhost", "127.0.0.1", "::1", "testserver", host)
                       + tuple(filter(None, os.environ.get("BI_ALLOWED_HOSTS", "").split(",")))))
        return cls(data_dir=Path(os.environ.get("BI_DATA_DIR", ROOT / "data" / "synthetic")), host=host,
                   port=int(os.environ.get("PORT", "8765")), data_classification=os.environ.get("BI_DATA_CLASSIFICATION", "synthetic"),
                   demo=flag("BI_DEMO", True), live=flag("BI_LIVE", True),
                   live_interval=float(os.environ.get("BI_LIVE_INTERVAL", "8")), source=os.environ.get("BI_SOURCE"),
                   model_file=os.environ.get("BI_MODEL_FILE"), source_classification=os.environ.get("BI_SOURCE_CLASSIFICATION"),
                   allow_network=flag("BI_ALLOW_NETWORK", False), allowed_hosts=allowed,
                   demo_postgres=os.environ.get("BI_DEMO_POSTGRES_URL") or None)
