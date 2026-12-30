import contextlib
import datetime
import io
import json
import os
import tempfile
import unittest

from _load import load

auto = load("trader-autopilot", "autopilot")
check = load("trader-risk", "check")

ORDER = {"symbol": "TSLA", "side": "buy", "qty": "8", "type": "market", "time_in_force": "day",
         "order_class": "bracket", "take_profit_limit_price": "370.04", "stop_loss_stop_price": "358.32",
         "why": "opening-range breakout", "plan": {"entry": 364.18, "stop": 358.32, "target": 370.04}}
CFG = {"budget": 5000, "max_loss_per_trade_usd": 50, "max_daily_loss_usd": 150, "max_order_usd": 4000,
       "max_position_pct": 75, "cash_buffer_pct": 10, "paper": True}


class Fake:
    """Stands in for Alpaca."""
    def __init__(self, equity="5000", is_open=True, positions=(), orders=(), held=0):
        self.calls, self.equity, self.is_open = [], equity, is_open
        self.positions, self.orders, self.held = list(positions), list(orders), held

    def __call__(self, method, path, body=None):
        self.calls.append((method, path, body))
        if path == "/v2/clock":
            return {"timestamp": "2026-10-19T10:15:00.0-04:00", "is_open": self.is_open}
        if path == "/v2/account":
            return {"cash": "5000", "equity": self.equity, "last_equity": "5000"}
        if path == "/v2/positions":
            return self.positions
        if method == "GET":
            return self.orders
        if method == "DELETE" and path.startswith("/v2/positions/"):
            if self.held:
                self.held -= 1
                raise auto.ApiError(403, "insufficient qty available")
            return {"id": "close-1", "side": "sell"}
        if method == "DELETE":
            return None
        return {"id": "order-1", "status": "accepted"}

    def posts(self):
        return [b for m, p, b in self.calls if m == "POST"]


class Autopilot(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(setattr, auto, "api", auto.api)

    def path(self, name):
        return os.path.join(self.tmp.name, name)

    def args(self, *cmd):
        out = []
        for flag, name in (("orders", "orders.json"), ("config", "config.json"), ("risk", "risk.json"),
                           ("state", "broker.json"), ("portfolio", "portfolio.json"), ("halt", "HALT")):
            out += ["--" + flag, self.path(name)]
        return out + list(cmd)

    def go(self, fake, *cmd):
        auto.api = fake
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = auto.main(self.args(*cmd))
        return code, out.getvalue()

    def prepare(self, order=ORDER, cfg=CFG, minutes_old=0):
        """Writes the files the way trader-budget and trader-risk leave them."""
        auto.write_json(self.path("orders.json"), {"orders": [order]})
        auto.write_json(self.path("config.json"), cfg)
        res = check.check([order], cfg, None, {}, None, "2026-10-19", check.parse_now("2026-10-19 10:15"), {})
        at = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=minutes_old)
        res["checked_at"] = at.strftime("%Y-%m-%dT%H:%M:%SZ")
        auto.write_json(self.path("risk.json"), res)
        return res

    def test_a_passed_order_is_sent_with_no_approval_step(self):
        self.assertEqual(self.prepare()["pass"], 1)
        f = Fake()
        code, out = self.go(f, "run")
        self.assertEqual(code, 0, out)
        body = f.posts()[0]
        self.assertEqual(body["take_profit"], {"limit_price": "370.04"})
        self.assertEqual(body["stop_loss"], {"stop_price": "358.32"})
        self.assertEqual(body["order_class"], "bracket")
        self.assertNotIn("why", body)

    def test_the_record_counts_toward_trader_risk_limits(self):
        self.prepare()
        self.go(Fake(), "run")
        with open(self.path("broker.json")) as fh:
            state = json.load(fh)
        done = check.placed_today(state, "2026-10-19")
        self.assertEqual(len(done), 1)
        self.assertTrue(check.rec_is_entry(done[0]))
        self.assertAlmostEqual(done[0]["max_loss"], 46.88)

    def test_the_same_order_is_not_sent_twice(self):
        self.prepare()
        self.go(Fake(), "run")
        f = Fake()
        code, out = self.go(f, "run")
        self.assertEqual((code, f.posts()), (1, []))
        self.assertIn("already sent", out)

    def test_blocked_edited_and_stale_orders_are_not_sent(self):
        self.assertEqual(self.prepare(dict(ORDER, qty="9"))["block"], 1)
        f = Fake()
        self.assertIn("blocked by trader-risk", self.go(f, "run")[1])
        self.prepare()
        auto.write_json(self.path("orders.json"), {"orders": [dict(ORDER, qty="80")]})
        self.assertIn("not in the last risk check", self.go(f, "run")[1])
        self.prepare(minutes_old=11)
        self.assertIn("run check.py again", self.go(f, "run")[1])
        self.assertEqual(f.posts(), [])

    def test_daily_loss_halt_and_closed_market_stop_entries(self):
        self.prepare()
        for f, word in ((Fake(equity="4850"), "daily limit"), (Fake(is_open=False), "market is closed")):
            self.assertIn(word, self.go(f, "run")[1])
            self.assertEqual(f.posts(), [])
        open(self.path("HALT"), "w").close()
        f = Fake()
        self.assertIn("HALT", self.go(f, "run")[1])
        self.assertEqual(f.posts(), [])

    def test_only_the_paper_account(self):
        self.assertEqual(auto.BASE, "https://paper-api.alpaca.markets")
        self.prepare(cfg=dict(CFG, paper=False))
        f = Fake()
        code, out = self.go(f, "run")
        self.assertEqual((code, f.calls), (1, []))

    def test_dry_run_sends_nothing(self):
        self.prepare()
        f = Fake()
        code, out = self.go(f, "run", "--dry-run")
        self.assertEqual((code, f.posts()), (0, []))
        self.assertIn("WOULD SEND", out)

    def test_flatten_cancels_the_legs_first_and_works_while_halted(self):
        open(self.path("HALT"), "w").close()
        f = Fake(positions=[{"symbol": "TSLA", "qty": "8"}, {"symbol": "KO", "qty": "1"}],
                 orders=[{"id": "leg", "symbol": "TSLA"}], held=2)
        code, out = self.go(f, "flatten", "--symbol", "tsla", "--wait", "0")
        self.assertEqual(code, 0, out)
        gone = [p for m, p, b in f.calls if m == "DELETE"]
        self.assertEqual(gone, ["/v2/orders/leg"] + ["/v2/positions/TSLA"] * 3)

    def test_flatten_leaves_positions_it_did_not_open(self):
        def fake():
            return Fake(positions=[{"symbol": "TSLA", "qty": "8"}, {"symbol": "CMG", "qty": "104"}],
                        orders=[{"id": "mine", "symbol": "TSLA", "client_order_id": "autopilot-2026-10-19-abc"},
                                {"id": "theirs", "symbol": "CMG", "client_order_id": "2b17e32b"}])
        f = fake()
        code, out = self.go(f, "flatten", "--wait", "0")
        self.assertEqual(code, 0, out)
        self.assertEqual([p for m, p, b in f.calls if m == "DELETE"], ["/v2/orders/mine", "/v2/positions/TSLA"])
        self.assertIn("LEFT ALONE 104 CMG", out)
        f = fake()
        self.go(f, "flatten", "--all", "--wait", "0")
        self.assertEqual([p for m, p, b in f.calls if m == "DELETE"],
                         ["/v2/orders/mine", "/v2/orders/theirs", "/v2/positions/TSLA", "/v2/positions/CMG"])

    def test_sync_writes_a_portfolio_trader_risk_can_read(self):
        f = Fake(positions=[{"symbol": "TSLA", "qty": "8", "cost_basis": "2913.44"}])
        self.assertEqual(self.go(f, "sync")[0], 0)
        with open(self.path("portfolio.json")) as fh:
            acct, _ = check.account({}, json.load(fh), {})
        self.assertEqual((acct["shares"]["TSLA"], acct["values"]["TSLA"]), (8.0, 2913.44))


if __name__ == "__main__":
    unittest.main()
