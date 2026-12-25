import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import traffic_meter as tm

DEV = """Inter-|   Receive                                                |  Transmit
 face |bytes    packets errs drop fifo frame compressed multicast|bytes    packets errs drop fifo colls carrier compressed
    lo: 500 1 0 0 0 0 0 0 500 1 0 0 0 0 0 0
  eth0: {rx} 10 0 0 0 0 0 0 {tx} 10 0 0 0 0 0 0
"""


class MeterTests(unittest.TestCase):
    def test_hook_and_line(self):
        tm._HTTP.clear(); tm._LAST_HTTP.clear(); tm._LAST_NET = None
        d = Path(tempfile.mkdtemp()) / "dev"
        d.write_text(DEV.format(rx=1048576, tx=0))
        tm.line(now=0, net_path=str(d))
        req = SimpleNamespace(url="https://data.alpaca.markets/v2/stocks/bars?x=1", headers={"A": "b"}, body=None)
        resp = SimpleNamespace(request=req, content=b"x" * 2048, headers={"C": "d"})
        self.assertIs(tm.hook(resp), resp)
        d.write_text(DEV.format(rx=3 * 1048576, tx=1048576))
        out = json.loads(tm.line(now=3600, net_path=str(d)).split(" ", 1)[1])
        self.assertEqual(out["net_rx_mb"], 2.0)
        self.assertEqual(out["net_tx_mb"], 1.0)
        row = out["alpaca_http"]["data.alpaca.markets/v2/stocks/bars"]
        self.assertEqual(row["calls"], 1)
        self.assertGreaterEqual(row["recv_kb"], 2.0)

    def test_hook_never_raises(self):
        tm.hook(object())


if __name__ == "__main__":
    unittest.main()
