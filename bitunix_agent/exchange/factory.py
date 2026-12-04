"""Build the REST + WebSocket clients for the exchange chosen by the EXCHANGE setting (bitunix default | toobit)."""
from __future__ import annotations

from typing import Any


def make_clients(settings) -> tuple[Any, Any]:
    if getattr(settings, "exchange", "bitunix") == "toobit":
        from .toobit import ToobitREST, ToobitWS
        rest = ToobitREST(settings.toobit_api_key, settings.toobit_api_secret, base_url=settings.toobit_rest_url,
                          dry_run=settings.dry_run, recv_window=settings.toobit_recv_window,
                          default_stop_type=settings.toobit_tpsl_stop_type, proxy=settings.toobit_proxy)
        ws = ToobitWS(settings.toobit_api_key, settings.toobit_api_secret, rest=rest, url=settings.toobit_ws_url,
                      listen_key_keepalive_sec=max(60.0, float(settings.toobit_listenkey_keepalive_min) * 60),
                      proxy=settings.toobit_proxy)
        return rest, ws
    from .rest import BitunixREST
    from .ws import BitunixWS
    rest = BitunixREST(settings.bitunix_api_key, settings.bitunix_secret_key, base_url=settings.bitunix_rest_url,
                       dry_run=settings.dry_run, proxy=settings.http_proxy)
    ws = BitunixWS(settings.bitunix_api_key, settings.bitunix_secret_key, public_url=settings.bitunix_ws_public,
                   private_url=settings.bitunix_ws_private)
    return rest, ws


def exchange_name(rest) -> str:
    return "Toobit" if getattr(rest, "exchange", "") == "toobit" else "Bitunix"
