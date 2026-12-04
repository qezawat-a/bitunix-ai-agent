"""Build the Toobit REST + WebSocket clients from the settings (J-Rock is Toobit-only)."""
from __future__ import annotations

from typing import Any


def make_clients(settings) -> tuple[Any, Any]:
    from .toobit import ToobitREST, ToobitWS
    rest = ToobitREST(settings.toobit_api_key, settings.toobit_api_secret, base_url=settings.toobit_rest_url,
                      dry_run=settings.dry_run, recv_window=settings.toobit_recv_window,
                      default_stop_type=settings.toobit_tpsl_stop_type, proxy=settings.toobit_proxy)
    ws = ToobitWS(settings.toobit_api_key, settings.toobit_api_secret, rest=rest, url=settings.toobit_ws_url,
                  listen_key_keepalive_sec=max(60.0, float(settings.toobit_listenkey_keepalive_min) * 60),
                  proxy=settings.toobit_proxy)
    return rest, ws


def exchange_name(rest=None) -> str:
    return "Toobit"
