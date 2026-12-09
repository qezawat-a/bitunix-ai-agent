"""python -m bitunix_mcp   -> standalone Bitunix MCP server on $PORT (default 8080), path /mcp"""
import logging
import os

import uvicorn

from .server import build_app

if __name__ == "__main__":
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
    port = int((os.getenv("PORT") or os.getenv("MCP_PORT") or "8080").strip())
    uvicorn.run(build_app(), host=os.getenv("MCP_HOST", "0.0.0.0"), port=port)
