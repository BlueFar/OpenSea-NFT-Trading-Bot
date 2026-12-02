"""Strategy C (Buy List 2): its own list, stricter counting, several items on fast sellers, and A/B untouched."""
import sqlite3
import time

import pytest

from src.simulation.engine import Costs, max_bid_for_gap, round_down
from src.simulation.strategy_c import (STATE_LEFT, STATE_PROVEN, STATE_TRIAL, allowed_items, collection_of, lane_key,
                                       reference_price, same_coin)
from tests.test_simulation import FakeMarket, _trader

ETH_USD = 2000.0


def _c_trader(tmp_path, m, **sim):
    trader, state = _trader(tmp_path, m, **sim)
    trader.config.simulation.strategy_c.enabled = True
    trader.usd = lambda cur: 1.0 if (cur or "").upper().startswith("USD") else ETH_USD
    trader.clist.set_meta("seeded", "1")  # tests choose the list themselves
    return trader, state


def _on_list(trader, slug="kongz", state=STATE_PROVEN, now=None):
    trader.clist.add(slug, state, "test", int(now or time.time()) - 10, "ethereum", 120.0)


def _tables(path):
    with sqlite3.connect(path) as c:
        return {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def test_lane_keys():
    assert lane_key("kongz", 1) == "kongz" and lane_key("kongz", 3) == "kongz~3"
    assert collection_of("kongz~2") == "kongz" and collection_of("kongz") == "kongz"


def test_switched_off_creates_nothing(tmp_path):
    m = FakeMarket()
    trader, _ = _trader(tmp_path, m)
    trader.tick(now=int(time.time()) - 1000)
    assert [b.strategy for b in trader.books()] == ["A"]
    assert not any(t.startswith("simc_") or t.startswith("buy_list_c") for t in _tables(trader.store.db_path))


def test_reference_price_uses_real_sales_under_the_floor():
    class Cfg:
        real_sale_min_pct, min_sales_for_price = 70.0, 3
    sales = [{"price": p, "currency": "ETH"} for p in (0.09, 0.095, 0.10, 0.05, 0.30)]  # an offer and a rare one
    r = reference_price(0.1088, sales, "WETH", same_coin, Cfg, 115.0)
    assert r["basis"] == "sales" and r["price"] == pytest.approx(0.095) and r["sales"] == 3
    # Too few sales: the floor
    assert reference_price(0.1088, sales[:2], "ETH", same_coin, Cfg, 115.0)["price"] == 0.1088
    # Sales above the floor never raise it
    above = [{"price": 0.11, "currency": "ETH"}] * 3
    assert reference_price(0.1088, above, "ETH", same_coin, Cfg, 115.0)["price"] == 0.1088


def test_allowed_items_grows_with_fast_profitable_sales():
    class Cfg:
        max_items, fast_sale_days = 3, 3.0
    fast = {"how": "sold", "net": 0.01, "entry_at": 0, "exit_at": 86400}
    slow = {"how": "sold", "net": 0.01, "entry_at": 0, "exit_at": 5 * 86400}
    loss = {"how": "sold", "net": -0.01, "entry_at": 0, "exit_at": 3600}
    assert allowed_items([], Cfg) == 1
    assert allowed_items([slow, loss], Cfg) == 1
    assert allowed_items([fast], Cfg) == 2
    assert allowed_items([fast] * 5, Cfg) == 3


def test_fill_only_on_an_accepted_collection_offer_while_ours_was_best(tmp_path):
    m = FakeMarket()
    trader, _ = _c_trader(tmp_path, m)
    _on_list(trader)
    s = trader.store_c
    t0 = int(time.time()) - 20000
    trader.tick(now=t0)
    p = s.get_position("kongz")
    assert (p["status"], p["bid"], p["bid_state"]) == ("bidding", 0.05966, "top")

    m.sale(t0 + 100, 0.0590, order_hash="0xlist")       # under our offer, but someone bought a listing
    m.orders["0xlist"] = {"kind": "listing", "offer_type": None}
    m.sale(t0 + 150, 0.0590, order_hash="0xitem")       # an offer on one particular item
    m.orders["0xitem"] = {"kind": "offer", "offer_type": "item"}
    trader.tick(now=t0 + 300)
    assert s.get_position("kongz")["status"] == "bidding"
    a = trader.store.get_position("kongz")
    assert a["status"] == "holding"  # strategy A, more generous, counted the first one

    m.sale(t0 + 400, 0.0595, order_hash="0xcoll")       # a seller accepted a collection offer under ours
    m.orders["0xcoll"] = {"kind": "offer", "offer_type": "collection"}
    trader.tick(now=t0 + 600)
    p = s.get_position("kongz")
    assert (p["status"], p["entry_price"], p["entry_at"]) == ("holding", 0.05966, t0 + 400)
    assert '"usd_rate": 2000.0' in p["entry_metrics"]


def test_no_fill_while_someone_else_held_the_best_offer(tmp_path):
    m = FakeMarket()
    trader, _ = _c_trader(tmp_path, m)
    _on_list(trader)
    t0 = int(time.time()) - 20000
    m.top = 0.09                                          # above our limit: we sit capped under it
    trader.tick(now=t0)
    p = trader.store_c.get_position("kongz")
    assert p["bid_state"] == "capped" and p["bid"] < 0.09
    m.sale(t0 + 100, p["bid"] * 0.99, order_hash="0xc")   # a collection offer taken, under ours
    m.orders["0xc"] = {"kind": "offer", "offer_type": "collection"}
    trader.tick(now=t0 + 300)
    assert trader.store_c.get_position("kongz")["status"] == "bidding"


def _fill_c(trader, m, t0, token="1", h="0xf"):
    m.sale(t0, 0.0595, token=token, order_hash=h)
    m.orders[h] = {"kind": "offer", "offer_type": "collection"}


def test_sale_counts_only_while_ours_was_the_cheapest_listing(tmp_path):
    m = FakeMarket()
    trader, _ = _c_trader(tmp_path, m)
    _on_list(trader)
    s = trader.store_c
    t0 = int(time.time()) - 20000
    trader.tick(now=t0)
    _fill_c(trader, m, t0 + 100)
    trader.tick(now=t0 + 300)
    p = s.get_position("kongz")
    assert p["status"] == "holding" and p["ask"] == 0.1034

    # The floor drops under our listing, then a buyer pays our price: someone else's cheaper item went first
    m.floor = 0.1030
    m.sale(t0 + 400, 0.1040, order_hash="0xb1")
    m.orders["0xb1"] = {"kind": "listing", "offer_type": None}
    trader.tick(now=t0 + 600)
    assert s.get_position("kongz")["status"] == "holding"

    m.floor = 0.1200
    trader.tick(now=t0 + 900)
    ask = s.get_position("kongz")["ask"]
    m.sale(t0 + 1000, ask, order_hash="0xb2")
    m.orders["0xb2"] = {"kind": "listing", "offer_type": None}
    trader.tick(now=t0 + 1200)
    p = s.get_position("kongz")
    assert p["status"] == "bidding" and p["round"] == 2
    [t] = s.get_trades()
    assert t["how"] == "sold" and t["exit_price"] == ask


def test_fast_seller_gets_a_second_item_and_one_sale_fills_only_one(tmp_path):
    m = FakeMarket()
    trader, _ = _c_trader(tmp_path, m)
    _on_list(trader)
    s = trader.store_c
    t0 = int(time.time()) - 20000
    trader.tick(now=t0)
    _fill_c(trader, m, t0 + 100)
    trader.tick(now=t0 + 300)
    ask = s.get_position("kongz")["ask"]
    m.sale(t0 + 400, ask, order_hash="0xs")
    m.orders["0xs"] = {"kind": "listing", "offer_type": None}
    trader.tick(now=t0 + 600)                            # sold within hours at a profit
    assert len(s.get_trades()) == 1
    trader.tick(now=t0 + 900)                            # seeding opens a second item
    keys = {p["slug"]: p for p in s.get_positions()}
    assert set(keys) == {"kongz", "kongz~2"} and keys["kongz~2"]["status"] == "bidding"
    trader.tick(now=t0 + 1200)
    assert all(p["bid"] == 0.05966 for p in s.get_positions())

    _fill_c(trader, m, t0 + 1300, token="9", h="0xone")  # one seller, one item
    trader.tick(now=t0 + 1500)
    held = [p for p in s.get_positions() if p["status"] == "holding"]
    assert len(held) == 1 and held[0]["entry_token"] == "9"

    _fill_c(trader, m, t0 + 1600, token="10", h="0xtwo")  # a second seller fills the other
    trader.tick(now=t0 + 1800)
    assert sorted(p["entry_token"] for p in s.get_positions()) == ["10", "9"]


def test_no_offer_outside_the_dollar_range(tmp_path):
    m = FakeMarket()
    trader, _ = _c_trader(tmp_path, m)
    trader.usd = lambda cur: 300.0                        # the offer would be worth about $18
    _on_list(trader)
    t0 = int(time.time()) - 20000
    trader.tick(now=t0)
    p = trader.store_c.get_position("kongz")
    assert p["bid"] is None and p["bid_state"] == "out_of_range"
    _fill_c(trader, m, t0 + 100)
    trader.tick(now=t0 + 300)
    assert trader.store_c.get_position("kongz")["status"] == "bidding"
    trader.usd = lambda cur: 2000.0
    trader.tick(now=t0 + 600)
    assert trader.store_c.get_position("kongz")["bid"] == 0.05966
    # No coin price at all: no offer
    trader.usd = lambda cur: None
    trader.tick(now=t0 + 900)
    assert trader.store_c.get_position("kongz")["bid_state"] == "out_of_range"


def test_limit_measured_against_real_sales(tmp_path):
    m = FakeMarket()
    m.top = 0.07
    trader, _ = _c_trader(tmp_path, m)
    _on_list(trader)
    t0 = int(time.time()) - 20000
    trader.tick(now=t0)
    for i, pr in enumerate((0.095, 0.096, 0.094)):        # listings bought for less than the 0.1088 floor
        m.sale(t0 + 10 + i, pr, token=str(i), order_hash=f"0xr{i}")
        m.orders[f"0xr{i}"] = {"kind": "listing", "offer_type": None}
    trader.tick(now=t0 + 300)
    pc, pa = trader.store_c.get_position("kongz"), trader.store.get_position("kongz")
    costs = Costs(1.0, 5.0, 0.005, 5.0)
    assert pc["max_bid"] == pytest.approx(max_bid_for_gap(0.095, costs, 40.0))
    assert pa["max_bid"] == pytest.approx(max_bid_for_gap(0.1088, costs, 40.0))
    assert pc["bid"] == round_down(pc["max_bid"]) < pa["bid"]
    assert pc["floor"] == 0.1088


def test_first_list_comes_from_strategy_a_quick_profits(tmp_path):
    m = FakeMarket()
    trader, _ = _trader(tmp_path, m)
    t0 = int(time.time()) - 20000
    trader.tick(now=t0)
    m.sale(t0 + 100, 0.0596)
    trader.tick(now=t0 + 300)
    m.sale(t0 + 400, 0.11)
    trader.tick(now=t0 + 600)
    assert len(trader.store.get_trades()) == 1           # A: bought and sold within minutes, at a profit

    trader.config.simulation.strategy_c.enabled = True
    trader.usd = lambda cur: ETH_USD
    trader.tick(now=t0 + 900)
    [item] = trader.clist.items()
    assert (item["slug"], item["state"]) == ("kongz", STATE_PROVEN)
    assert trader.store_c.get_position("kongz")["status"] == "bidding"


def test_first_list_skips_small_items(tmp_path):
    m = FakeMarket()
    trader, _ = _trader(tmp_path, m)
    t0 = int(time.time()) - 20000
    trader.tick(now=t0)
    m.sale(t0 + 100, 0.0596)
    trader.tick(now=t0 + 300)
    m.sale(t0 + 400, 0.11)
    trader.tick(now=t0 + 600)
    trader.config.simulation.strategy_c.enabled = True
    trader.usd = lambda cur: 500.0                       # about $30: under Ethereum's $50
    trader.tick(now=t0 + 900)
    assert trader.clist.items() == []


def test_candidates_join_on_trial_and_leave_when_the_trial_fails(tmp_path):
    m = FakeMarket()
    trader, _ = _c_trader(tmp_path, m)
    now = int(time.time())
    trader.tick(now=now - 1000)                          # A bids on kongz
    trader.store.passing_candidates = lambda: ["kongz"]
    trader.seed(now)
    item = trader.clist.get("kongz")
    assert item["state"] == STATE_TRIAL
    trader.seed(now + 15 * 86400)                        # 14 days, no profitable round
    item = trader.clist.get("kongz")
    assert item["state"] == STATE_LEFT and "Trial over" in item["left_why"]
    assert trader.store_c.get_position("kongz") is None or \
        trader.store_c.get_position("kongz")["status"] in ("removed", "holding")
    # It may come back only after a pause
    trader.seed(now + 16 * 86400)
    assert trader.clist.get("kongz")["state"] == STATE_LEFT
    trader.seed(now + 30 * 86400)
    assert trader.clist.get("kongz")["state"] == STATE_TRIAL


def test_leaves_on_lost_blue_tick_and_on_losing_rounds(tmp_path):
    m = FakeMarket()
    trader, _ = _c_trader(tmp_path, m)
    now = int(time.time())
    _on_list(trader, now=now)
    trader.seed(now)
    trader.store.failing_rules = lambda: {"kongz": "verification"}
    trader.seed(now + 60)
    item = trader.clist.get("kongz")
    assert item["state"] == STATE_LEFT and "verified" in item["left_why"]
    assert trader.store_c.get_position("kongz")["status"] == "removed"

    (tmp_path / "b").mkdir()
    trader2, _ = _c_trader(tmp_path / "b", FakeMarket())
    _on_list(trader2, now=now)
    trader2.seed(now)
    with sqlite3.connect(trader2.store_c.db_path) as c:
        for i in range(2):
            c.execute("INSERT INTO simc_trades (slug, round, currency, entry_price, entry_at, exit_price, exit_at, "
                      "net, how) VALUES ('kongz', ?, 'ETH', 0.06, ?, 0.05, ?, -0.01, 'stoploss')",
                      (i + 1, now + i * 100, now + i * 100 + 50))
    trader2.seed(now + 400)
    assert "losing rounds" in trader2.clist.get("kongz")["left_why"]


def test_idle_collection_leaves_but_a_held_item_is_sold_first(tmp_path):
    m = FakeMarket()
    trader, _ = _c_trader(tmp_path, m)
    t0 = int(time.time()) - 30 * 86400
    trader.clist.add("kongz", STATE_PROVEN, "test", t0, "ethereum", 120.0)
    trader.tick(now=t0 + 10)
    _fill_c(trader, m, t0 + 100)
    trader.tick(now=t0 + 300)
    assert trader.store_c.get_position("kongz")["status"] == "holding"
    trader.seed(t0 + 25 * 86400)                         # holding: not idle
    assert trader.clist.get("kongz")["state"] == STATE_PROVEN


def test_a_and_b_results_are_identical_with_c_on(tmp_path):
    t0 = int(time.time()) - 20000

    def run(path, c_on):
        m = FakeMarket()
        trader, _ = _trader(path, m)
        trader.config.simulation.strategy_b.enabled = True
        if c_on:
            trader.config.simulation.strategy_c.enabled = True
            trader.usd = lambda cur: ETH_USD
            trader.clist.set_meta("seeded", "1")
            _on_list(trader)
        script = [(0, None), (300, ("top", 0.061)), (600, ("top", 0.09)), (700, ("sale", 0.09, "0xa")),
                  (900, ("top", 0.06)), (1000, ("sale", 0.06, "0xb")), (1300, ("sale", 0.105, "0xc")),
                  (1500, None), (1800, ("sale", 0.0599, "0xd")), (2100, None), (2400, None)]
        m.orders = {"0xa": {"kind": "offer", "offer_type": "collection"},
                    "0xb": {"kind": "offer", "offer_type": "collection"},
                    "0xc": {"kind": "listing", "offer_type": None},
                    "0xd": {"kind": "offer", "offer_type": "collection"}}
        for dt, act in script:
            if act and act[0] == "top":
                m.top = act[1]
            elif act:
                m.sale(t0 + dt - 50, act[1], order_hash=act[2])
            trader.tick(now=t0 + dt)
        out = {}
        for name, st in (("A", trader.store), ("B", trader.store_b)):
            pos = [{k: v for k, v in p.items() if k not in ("updated_at", "created_at")} for p in st.get_positions()]
            trades = [{k: v for k, v in t.items() if k != "id"} for t in st.get_trades()]
            events = [(None if e["kind"] == "added" else e["ts"], e["kind"], e["message"])  # "added" uses the wall clock
                      for e in st.get_events(1000)]
            out[name] = (pos, trades, events)
        return out, trader

    (tmp_path / "off").mkdir()
    (tmp_path / "on").mkdir()
    off, _ = run(tmp_path / "off", False)
    on, t_on = run(tmp_path / "on", True)
    assert len(off["A"][1]) >= 1 and len(off["B"][1]) >= 1 and len(off["A"][2]) > 5  # A and B really traded
    assert off == on
    assert t_on.store_c.get_positions()                  # and C did run beside them


def test_an_error_in_c_never_stops_a(tmp_path):
    m = FakeMarket()
    trader, _ = _c_trader(tmp_path, m)
    _on_list(trader)

    def boom(*a, **k):
        raise RuntimeError("broken")
    trader._update_bid_c = boom
    trader._seed_c = boom
    t0 = int(time.time()) - 20000
    trader.tick(now=t0)
    assert trader.store.get_position("kongz")["bid"] == 0.05966
    m.top = 0.061
    trader.tick(now=t0 + 300)
    assert trader.store.get_position("kongz")["bid"] == 0.06107


def test_c_being_due_does_not_check_a_early(tmp_path):
    m = FakeMarket()
    trader, _ = _c_trader(tmp_path, m)
    _on_list(trader)
    t0 = int(time.time()) - 20000
    trader.tick(now=t0)
    a_last = trader.store.get_position("kongz")["last_tick_at"]
    trader.store_c.set_fields("kongz", last_tick_at=t0 - 10_000)  # C overdue, A not
    trader.tick(now=t0 + 120, only_due=True)
    assert trader.store.get_position("kongz")["last_tick_at"] == a_last
    assert trader.store_c.get_position("kongz")["last_tick_at"] == t0 + 120


def test_c_order_look_ups_never_reach_the_shared_cache(tmp_path):
    m = FakeMarket()
    trader, state = _c_trader(tmp_path, m)
    _on_list(trader)
    t0 = int(time.time()) - 20000
    trader.tick(now=t0)
    m.sale(t0 + 100, 0.0590, order_hash="0xnot-yet")    # OpenSea can't read the order yet
    trader.tick(now=t0 + 300)
    assert trader.state_store.get_sale_orders(["0xnot-yet"]) == {}
    m.orders["0xc"] = {"kind": "offer", "offer_type": "collection"}
    m.sale(t0 + 400, 0.0595, order_hash="0xc")
    trader.tick(now=t0 + 600)
    assert trader.state_store.get_sale_orders(["0xc"]) == {}  # C keeps its answers to itself


def test_a_rejoined_collection_starts_with_a_clean_record(tmp_path):
    m = FakeMarket()
    trader, _ = _c_trader(tmp_path, m)
    now = int(time.time())
    with sqlite3.connect(trader.store_c.db_path) as c:  # two losing rounds from an earlier stint
        for i in range(2):
            c.execute("INSERT INTO simc_trades (slug, round, currency, entry_price, entry_at, exit_price, exit_at, "
                      "net, how) VALUES ('kongz', ?, 'ETH', 0.06, ?, 0.05, ?, -0.01, 'stoploss')",
                      (i + 1, now - 900 + i * 100, now - 850 + i * 100))
    _on_list(trader, now=now)                            # added back after them
    trader.seed(now + 60)
    assert trader.clist.get("kongz")["state"] == STATE_PROVEN


def test_a_trial_with_a_profitable_round_passes_even_if_noticed_late(tmp_path):
    m = FakeMarket()
    trader, _ = _c_trader(tmp_path, m)
    now = int(time.time())
    _on_list(trader, state=STATE_TRIAL, now=now)
    with sqlite3.connect(trader.store_c.db_path) as c:
        c.execute("INSERT INTO simc_trades (slug, round, currency, entry_price, entry_at, exit_price, exit_at, "
                  "net, how) VALUES ('kongz', 1, 'ETH', 0.06, ?, 0.1, ?, 0.03, 'sold')", (now, now + 100))
    trader.seed(now + 15 * 86400)
    assert trader.clist.get("kongz")["state"] == STATE_PROVEN


def test_first_list_keeps_your_own_changes(tmp_path):
    m = FakeMarket()
    trader, _ = _trader(tmp_path, m)
    t0 = int(time.time()) - 20000
    trader.tick(now=t0)
    m.sale(t0 + 100, 0.0596)
    trader.tick(now=t0 + 300)
    m.sale(t0 + 400, 0.11)
    trader.tick(now=t0 + 600)
    trader.config.simulation.strategy_c.enabled = True
    trader.usd = lambda cur: ETH_USD
    trader.clist.add("kongz", STATE_LEFT, "x", t0)
    trader.clist.set_state("kongz", STATE_LEFT, "Removed by you", t0)
    trader.tick(now=t0 + 900)
    assert trader.clist.get("kongz")["state"] == STATE_LEFT


def test_first_list_waits_for_dollar_prices(tmp_path):
    m = FakeMarket()
    trader, _ = _trader(tmp_path, m)
    t0 = int(time.time()) - 20000
    trader.tick(now=t0)
    m.sale(t0 + 100, 0.0596)
    trader.tick(now=t0 + 300)
    m.sale(t0 + 400, 0.11)
    trader.tick(now=t0 + 600)
    trader.config.simulation.strategy_c.enabled = True
    trader.usd = lambda cur: None                        # just restarted: no coin prices known yet
    trader.seed(t0 + 900)
    assert trader.clist.items() == [] and trader.clist.meta("seeded") is None
    trader.usd = lambda cur: ETH_USD                     # prices learnt at the next check
    trader.seed(t0 + 1200)
    assert [i["slug"] for i in trader.clist.items()] == ["kongz"]
    assert trader.clist.meta("seeded") == str(t0 + 900)


def test_dollar_prices_never_wait_and_fall_back_to_saved_rates(tmp_path):
    import threading
    m = FakeMarket()
    trader, _ = _trader(tmp_path, m)
    t0 = int(time.time()) - 20000
    trader.tick(now=t0)                                  # A has a kongz position, priced in ETH
    release, calls = threading.Event(), []

    def slow(symbols):
        calls.append(1)
        release.wait(5)
        return {"ETH": 2100.0}
    trader._rate_fetcher = slow
    assert trader._usd_rate("USDC") == 1.0 and trader._usd_rate("USDG") == 1.0
    started = time.time()
    assert trader._usd_rate("WETH") is None              # nothing known yet, and no waiting for the fetch
    assert time.time() - started < 1
    with sqlite3.connect(trader.store.db_path) as c:     # the dashboard saved a rate when A bought
        c.execute("CREATE TABLE IF NOT EXISTS usd_at_entry (key TEXT PRIMARY KEY, rate REAL, at INTEGER)")
        c.execute("INSERT INTO usd_at_entry VALUES (?, 1900.0, ?)", (f"A:kongz:{t0}", t0))
    trader._saved_cache = (({}, {}), 0.0)
    assert trader._usd_rate("ETH") == 1900.0
    release.set()
    for _ in range(50):
        if trader._live_rates:
            break
        time.sleep(0.05)
    assert trader._usd_rate("ETH") == 2100.0 and calls == [1]
