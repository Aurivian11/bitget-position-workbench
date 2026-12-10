import json
import sqlite3
import sys
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest import mock

APP_DIR = Path(__file__).resolve().parents[1] / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import aggregate_board
from aggregate_board import AggregateTradeMessageBoard
from telegram_transport import Telegram, TelegramError
from trade_messages import UncertainDelivery


def make_position(ctime=1796842493027, symbol="BTCUSDT", side="short"):
    return {
        "productType": "USDT-FUTURES",
        "symbol": symbol,
        "holdSide": side,
        "marginCoin": "USDT",
        "cTime": str(ctime),
        "total": "0.01",
    }


class AggregateBoardRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.execute("CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT)")
        self.sent = []
        self.edited = []
        self.deleted = []
        self.fail_send = None

    def tearDown(self):
        self.db.close()

    def _board(self):
        def send(payload):
            if self.fail_send is not None:
                err = self.fail_send
                self.fail_send = None
                raise err
            mid = str(100 + len(self.sent) + 1)
            self.sent.append((mid, payload))
            return mid

        return AggregateTradeMessageBoard(
            lambda: nullcontext(self.db),
            "telegram",
            send,
            lambda mid, payload: self.edited.append((str(mid), payload)),
            lambda err: False,
            lambda err: isinstance(err, TelegramError) and not err.delivery_unknown,
            lambda pos: f"LIVE:{len(pos)}",
            lambda item: f"CLOSED:{item['symbol']}",
            lambda mid: self.deleted.append(str(mid)),
        )

    def test_flat_sync_clears_stale_sending_lock_for_next_trade(self):
        board = self._board()
        pos1 = make_position(1796842493027)
        self.fail_send = TelegramError("timeout", delivery_unknown=True)
        with self.assertRaises(TelegramError):
            board.sync({"k1": pos1})

        row = board._aggregate_row()
        self.assertEqual(row["sending"], 1)
        self.assertIsNone(row["message_id"])

        # Position closes -> account flat -> stale sending lock must be cleared.
        board.sync({})
        row = board._aggregate_row()
        self.assertEqual(row["sending"], 0)
        self.assertIsNone(row["message_id"])

        # Next trade opens -> fresh board sends cleanly.
        pos2 = make_position(1796842999000)
        board.sync({"k2": pos2})
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(board._aggregate_row()["message_id"], "101")
        self.assertEqual(board._aggregate_row()["sending"], 0)

    def test_same_trade_sending_lock_recovers_after_cooldown(self):
        board = self._board()
        pos1 = make_position(1796842493027)
        now = [1000.0]
        with mock.patch.object(aggregate_board.time, "time", side_effect=lambda: now[0]):
            self.fail_send = TelegramError("timeout", delivery_unknown=True)
            with self.assertRaises(TelegramError):
                board.sync({"k1": pos1})

            # Immediately retrying within cooldown still guards against duplicate send.
            now[0] = 1005.0
            with self.assertRaises(UncertainDelivery):
                board.sync({"k1": pos1})
            self.assertEqual(len(self.sent), 0)

            # After cooldown elapses, board recovers and sends cleanly.
            now[0] = 1030.0
            board.sync({"k1": pos1})
            self.assertEqual(len(self.sent), 1)
            self.assertEqual(board._aggregate_row()["message_id"], "101")
            self.assertEqual(board._aggregate_row()["sending"], 0)

    def test_legacy_sending_lock_without_timestamp_recovers_immediately(self):
        board = self._board()
        with self.db:
            self.db.execute(
                "INSERT INTO trade_message_delivery(channel,trade_key,snapshot,message_id,phase,sending) VALUES(?,?,?,?,?,?)",
                ("telegram:aggregate", "all", json.dumps({"positions": {}}), None, "live", 1),
            )
        pos = make_position(1796842493027)
        board.sync({"k1": pos})
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(board._aggregate_row()["sending"], 0)

    def test_connect_failure_is_definitely_unsent(self):
        tg = Telegram("123:ABC", "999", 8)
        with mock.patch("telegram_transport._IPv4HTTPSConnection.connect", side_effect=OSError("Temporary failure in name resolution")):
            with self.assertRaises(TelegramError) as ctx:
                tg.send("hello")
        self.assertFalse(ctx.exception.delivery_unknown)

        # Verify board clears sending=0 immediately when connect fails before send.
        board = self._board()
        pos = make_position(1796842493027)
        self.fail_send = TelegramError("Telegram connection failed before sending", delivery_unknown=False)
        with self.assertRaises(TelegramError):
            board.sync({"k1": pos})
        self.assertEqual(board._aggregate_row()["sending"], 0)
        board.sync({"k1": pos})
        self.assertEqual(len(self.sent), 1)


if __name__ == "__main__":
    unittest.main()
