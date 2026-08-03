"""Select Execution-plane Cadence backend from env."""

from __future__ import annotations

import os

from zta.execution.bridge.protocol import BridgeBackend
from zta.execution.bridge.stub_backend import StubBackend


def get_backend(name: str | None = None) -> BridgeBackend:
    """Return bridge backend.

    ``ZTA_BRIDGE_BACKEND``: ``stub`` (default) | ``virtuoso_bridge``
    """
    choice = (name or os.environ.get("ZTA_BRIDGE_BACKEND") or "stub").strip().lower()
    if choice in ("stub", "mock", "ci"):
        return StubBackend()
    if choice in ("virtuoso_bridge", "vbl", "virtuoso-bridge-lite", "bridge"):
        try:
            from zta.execution.bridge.virtuoso_backend import VirtuosoBridgeBackend

            return VirtuosoBridgeBackend()
        except ImportError as exc:
            raise ImportError(
                "ZTA_BRIDGE_BACKEND=virtuoso_bridge requires the virtuoso-bridge "
                "package (https://github.com/Arcadia-1/virtuoso-bridge-lite). "
                "Install it or use ZTA_BRIDGE_BACKEND=stub."
            ) from exc
    raise ValueError(f"Unknown ZTA_BRIDGE_BACKEND={choice!r}; use stub|virtuoso_bridge")
