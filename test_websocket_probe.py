from datetime import datetime
import json
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace

from websocket_probe import FeedProbe, INSTRUMENTS, IST, ProbeLog


class Socket:
    def __init__(self):
        self.sent = []
        self.closed = False

    def send(self, payload):
        self.sent.append(json.loads(payload))

    def close(self):
        self.closed = True


class WebSocketProbeTests(unittest.TestCase):
    def test_authenticates_subscribes_and_merges_incremental_ticks(self):
        client = SimpleNamespace(
            user_id="USER1", account_id="USER1", access_token="SECRET"
        )
        with tempfile.TemporaryDirectory() as directory:
            log = ProbeLog(Path(directory))
            probe = FeedProbe(client, "wss://example.invalid", log)
            socket = Socket()
            probe.on_open(socket)
            self.assertEqual(socket.sent[0]["t"], "a")
            self.assertEqual(socket.sent[0]["accesstoken"], "SECRET")
            probe.on_message(socket, json.dumps({"t": "ak", "s": "Ok"}))
            self.assertEqual(socket.sent[1], {
                "t": "t", "k": "NSE|26000#NSE|26009"
            })
            probe.on_message(socket, json.dumps({
                "t": "tk", "e": "NSE", "tk": "26000", "lp": "26001.10",
                "ft": str(int(datetime.now(IST).timestamp())),
            }))
            probe.on_message(socket, json.dumps({
                "t": "tf", "e": "NSE", "tk": "26000", "lp": "26001.20"
            }))
            probe.on_message(socket, json.dumps({
                "t": "tk", "e": "NSE", "tk": "26009", "lp": "58500.25"
            }))
            summary = probe.build_summary(100)
            self.assertTrue(summary["authenticated"])
            self.assertTrue(summary["both_snapshots_received"])
            self.assertEqual(summary["incremental_updates"], 1)
            self.assertEqual(summary["instruments"]["NIFTY"]["last_ltp"], "26001.20")
            self.assertEqual(set(probe.snapshots), set(INSTRUMENTS))
            self.assertNotIn("SECRET", log.events_path.read_text(encoding="utf-8"))

    def test_authentication_failure_stops_without_subscribing(self):
        client = SimpleNamespace(user_id="U", account_id="U", access_token="S")
        with tempfile.TemporaryDirectory() as directory:
            probe = FeedProbe(client, "wss://example.invalid", ProbeLog(Path(directory)))
            socket = Socket()
            probe.on_message(socket, json.dumps({
                "t": "ak", "s": "Not_Ok", "emsg": "Invalid session"
            }))
            self.assertTrue(socket.closed)
            self.assertFalse(probe.subscribed.is_set())
            self.assertIn("Invalid session", probe.errors)


if __name__ == "__main__":
    unittest.main()
