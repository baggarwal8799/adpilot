"""Run both API mocks in one process: Meta Graph on 127.0.0.1:8781 and Google Ads (+ OAuth) on 127.0.0.1:8782.

    uv run python -m scripts.run_mocks [--meta-port 8781] [--google-port 8782]

Ctrl-C stops both. Mock settings come from MOCK_* environment variables (see mock/meta_graph.py, mock/google_ads.py).
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import re
import sys
from pathlib import Path

import uvicorn

if __package__ in (None, ""):  # run as a file: make the project importable
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mock.common import MockConnectionDropped
from mock.google_ads import API_VERSION as GOOGLE_VERSION
from mock.google_ads import app as google_app
from mock.meta_graph import API_VERSION as META_VERSION
from mock.meta_graph import app as meta_app

HOST = "127.0.0.1"
_TOKEN_IN_QUERY = re.compile(r"(access_token=)[^&\s\"]+")


class _MockLogFilter(logging.Filter):
    """Keep the mock's logs readable and token-free.

    A timeout fault ends by raising MockConnectionDropped, which uvicorn logs with a full traceback; that is the
    fault working as intended, so it becomes one line. Graph GETs carry access_token in the query string, which the
    access log would print; it is redacted.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if record.exc_info and isinstance(record.exc_info[1], MockConnectionDropped):
            record.msg = f"fault: dropped the connection to {record.exc_info[1]}"
            record.args, record.exc_info = None, None
            return True
        if isinstance(record.args, tuple):  # uvicorn's access formatter needs the args tuple intact
            record.args = tuple(_TOKEN_IN_QUERY.sub(r"\1[redacted]", a) if isinstance(a, str) else a
                                for a in record.args)
        return True


async def serve(meta_port: int, google_port: int) -> None:
    servers = [uvicorn.Server(uvicorn.Config(meta_app, host=HOST, port=meta_port, log_level="info")),
               uvicorn.Server(uvicorn.Config(google_app, host=HOST, port=google_port, log_level="info"))]
    for name in ("uvicorn.error", "uvicorn.access"):  # after uvicorn.Config, which (re)configures logging
        logging.getLogger(name).addFilter(_MockLogFilter())
    print(f"META_GRAPH_BASE=http://{HOST}:{meta_port}/{META_VERSION}")
    print(f"GOOGLE_ADS_BASE=http://{HOST}:{google_port}/{GOOGLE_VERSION}")
    print(f"GOOGLE_OAUTH_TOKEN_URL=http://{HOST}:{google_port}/token")
    print(f"admin: http://{HOST}:{meta_port}/__mock__/state  http://{HOST}:{google_port}/__mock__/state", flush=True)
    await asyncio.gather(*(server.serve() for server in servers))


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the Meta and Google Ads API mocks.")
    parser.add_argument("--meta-port", type=int, default=8781)
    parser.add_argument("--google-port", type=int, default=8782)
    args = parser.parse_args()
    with contextlib.suppress(KeyboardInterrupt):  # uvicorn re-raises Ctrl-C after both servers shut down cleanly
        asyncio.run(serve(args.meta_port, args.google_port))


if __name__ == "__main__":
    main()
