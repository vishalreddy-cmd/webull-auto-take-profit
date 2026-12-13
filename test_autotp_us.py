import tempfile
import unittest
from decimal import Decimal as D
from pathlib import Path

import autotp_us as A


def buy(oid="B1", sym="SPY", qty=40, px="3.50", strike="728", typ="PUT"):
    return A.OptionBuy(oid, sym, strike, "2026-12-04", typ, qty, D(px))


class FakeBroker:
    def __init__(self, buys=None, refuse_first=0):
        self.buys = buys or []
        self.sent = []
        self.refuse_first = refuse_first

    def list_recent_buys(self):
        return list(self.buys)

    def place_sell(self, order):
        if self.refuse_first > 0:
            self.refuse_first -= 1
            return False, "tick refused"
        self.sent.append(order)
        return True, "ok"


def make(broker, mode="live", **kw):
    s = A.Settings(mode=mode, **kw)
    return A.Engine(broker, s, A.Ledger()), s


class Pricing(unittest.TestCase):
    def test_spy_penny(self):
        s = A.Settings()
        self.assertEqual(A.target_price("SPY", D("3.50"), s), D("3.60"))

    def test_other_nickel_over_3(self):
        s = A.Settings()
        self.assertEqual(A.target_price("NVDA", D("3.52"), s), D("3.65"))

    def test_other_penny_under_3(self):
        self.assertEqual(A.target_price("NVDA", D("1.52"), A.Settings()), D("1.62"))

    def test_index_coarse(self):
        self.assertEqual(A.target_price("SPXW", D("2.93"), A.Settings()), D("3.10"))

    def test_never_at_or_below_fill_nearest(self):
        s = A.Settings(rounding="nearest", tp_per_contract=D(1))
        self.assertGreater(A.target_price("NVDA", D("3.50"), s), D("3.50"))

    def test_retry_goes_coarser_but_not_for_penny_names(self):
        s = A.Settings()
        self.assertEqual(A.target_price("NVDA", D("3.52"), s, coarser=2), D("3.70"))
        self.assertEqual(A.target_price("SPY", D("3.50"), s, coarser=2), D("3.60"))


class Parsing(unittest.TestCase):
    def order(self, **over):
        o = {"client_order_id": "B1", "instrument_type": "OPTION", "side": "BUY",
             "symbol": "SPY", "option_strategy": "SINGLE", "filled_quantity": "40",
             "filled_price": "3.50",
             "legs": [{"strike_price": "728", "option_expire_date": "2026-12-04",
                       "option_type": "PUT"}]}
        o.update(over)
        return o

    def test_single_leg_buy(self):
        p = {"data": [{"combo_type": "NORMAL", "orders": [self.order()]}]}
        b = A.parse_buys(p)
        self.assertEqual((b[0].filled_qty, b[0].avg_price), (40, D("3.50")))

    def test_ignores_sell_stock_spread_unfilled_and_brackets(self):
        groups = [
            {"combo_type": "NORMAL", "orders": [self.order(side="SELL")]},
            {"combo_type": "NORMAL", "orders": [self.order(instrument_type="EQUITY")]},
            {"combo_type": "NORMAL", "orders": [self.order(legs=[{}, {}])]},
            {"combo_type": "NORMAL", "orders": [self.order(filled_quantity="0")]},
            {"combo_type": "OTOCO", "orders": [self.order()]},
        ]
        self.assertEqual(A.parse_buys(groups), [])

    def test_sell_order_shape(self):
        o = A.build_sell(buy(), 40, D("3.60"), "x")
        self.assertEqual(o["position_intent"], "SELL_TO_CLOSE")
        self.assertEqual(o["time_in_force"], "DAY")
        self.assertEqual(o["limit_price"], "3.60")
        self.assertEqual(o["legs"][0]["side"], "SELL")

    def test_sell_id_stable_and_short(self):
        a, b = A.sell_id("B1", 40), A.sell_id("B1", 40)
        self.assertEqual(a, b)
        self.assertLessEqual(len(A.sell_id("B1", 40, 3)), 32)
        self.assertNotEqual(a, A.sell_id("B1", 55))


class EngineTests(unittest.TestCase):
    def test_live_fill_places_one_sell(self):
        br = FakeBroker([buy()])
        e, _ = make(br)
        e.tick(); e.tick()  # same fill seen twice
        self.assertEqual(len(br.sent), 1)
        self.assertEqual(br.sent[0]["limit_price"], "3.60")
        self.assertEqual(br.sent[0]["quantity"], "40")

    def test_dry_run_places_nothing(self):
        br = FakeBroker([buy()])
        e, _ = make(br, mode="dry-run")
        e.tick()
        self.assertEqual(br.sent, [])
        self.assertEqual(e.stats["dry"], 1)

    def test_partial_fills_one_sell_per_batch_priced_from_batch(self):
        br = FakeBroker([buy(qty=15, px="3.40")])
        e, _ = make(br)
        e.tick()
        br.buys = [buy(qty=40, px="3.4375")]   # 25 more at 3.46 -> avg 3.4375
        e.tick()
        self.assertEqual([o["quantity"] for o in br.sent], ["15", "25"])
        self.assertEqual(br.sent[1]["limit_price"], "3.56")

    def test_baseline_skips_existing_fills(self):
        br = FakeBroker([buy()])
        e, _ = make(br)
        e.baseline(); e.tick()
        self.assertEqual(br.sent, [])
        br.buys = [buy(qty=60)]               # 20 more after start
        e.tick()
        self.assertEqual(br.sent[0]["quantity"], "20")

    def test_symbols_filter(self):
        br = FakeBroker([buy(sym="NVDA")])
        e, _ = make(br, symbols=("SPY",))
        e.tick()
        self.assertEqual(br.sent, [])

    def test_pause_skips_not_queues(self):
        br = FakeBroker([buy()])
        e, _ = make(br)
        e.paused = True; e.tick(); e.paused = False; e.tick()
        self.assertEqual(br.sent, [])

    def test_refusal_retries_coarser_then_succeeds(self):
        br = FakeBroker([buy(sym="NVDA", px="3.52")], refuse_first=1)
        e, _ = make(br)
        e.tick()
        self.assertEqual(len(br.sent), 1)
        self.assertEqual(br.sent[0]["limit_price"], "3.65")  # nickel->nickel first retry

    def test_gives_up_after_four(self):
        br = FakeBroker([buy()], refuse_first=99)
        e, _ = make(br)
        e.tick()
        self.assertEqual((len(br.sent), e.stats["failed"]), (0, 1))

    def test_unclear_error_is_not_resent(self):
        class Boom(FakeBroker):
            def place_sell(self, order):
                raise TimeoutError("timeout")
        br = Boom([buy()])
        e, _ = make(br)
        e.tick(); e.tick()
        self.assertEqual(e.stats["failed"], 1)

    def test_ledger_persists(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "l.json"
            A.Ledger(p).record("B1", 40, D("140"))
            self.assertEqual(A.Ledger(p).covered("B1"), (40, D("140")))


if __name__ == "__main__":
    unittest.main()
