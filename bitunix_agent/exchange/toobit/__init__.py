"""Toobit USDT-M perpetual futures client (REST + WebSocket) for J-Rock.

The REST client exposes the same method names and returns the same data shapes as the Bitunix client, so the
trading engine, tools and monitor work unchanged; quantities are converted between base coin (what J-Rock uses)
and Toobit contracts (what the Toobit API uses) inside the client.
Docs: https://api-docs.toobit.com/api/introduction.html
"""
from .rest import ToobitREST, ToobitAPIError  # noqa: F401
from .symbols import from_toobit, to_toobit  # noqa: F401
from .ws import ToobitWS  # noqa: F401
