"""Run only the local dashboard with temporary state and no outbound sockets."""

import argparse
import os
import signal
import sys
from pathlib import Path
from tempfile import TemporaryDirectory


def block_outbound_connections(event, args):
    if event in {"socket.connect", "socket.sendto"} or (
        event == "socket.getaddrinfo" and args[0] != "127.0.0.1"
    ):
        raise PermissionError("Outbound networking is disabled in the local dashboard")


def stop_server(_signum, _frame):
    raise SystemExit(0)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=5050)
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, stop_server)

    with TemporaryDirectory(prefix="trading-paper-dashboard-") as state:
        os.environ.clear()
        os.environ.update(
            TRADINGBOT_STATE_DIR=state,
            ALPACA_PAPER="true",
            TRADINGBOT_PAPER_ONLY="true",
            SAXO_SIM_ENABLED="false",
        )
        sys.addaudithook(block_outbound_connections)
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

        from control_server import app
        from waitress import serve

        def read_only(environ, start_response):
            if environ["REQUEST_METHOD"] not in {"GET", "HEAD"}:
                start_response("405 Method Not Allowed", [("Allow", "GET, HEAD")])
                return [b"Local dashboard is read-only"]
            return app(environ, start_response)

        serve(read_only, host="127.0.0.1", port=args.port, clear_untrusted_proxy_headers=True)


if __name__ == "__main__":
    main()
