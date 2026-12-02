"""Strategy C: cheap items skipped, faster selling, proven collections kept, Buy List C. A and B are untouched."""
import sqlite3
import time
from types import SimpleNamespace
from unittest.mock import patch

from src.config.settings import StrategyCConfig
from src.simulation.buylist import BuyListStore
from src.simulation.engine import Book
from src.simulation.store import SimStore
from src.simulation.strategy_c import kept_collections, min_item_usd, proven_collections, readiness_c
from tests.test_simulation import FakeMarket, _trader

C = StrategyCConfig(enabled=True)


def _c_trader(tmp_path, market, rate=3000.0, **sim):
    trader, state = _trader(tmp_path, market, **sim)
    trader.config.simulation.strategy_c = StrategyCConfig(enabled=True)
    trader.rate_now = lambda cur: rate  # no CoinGecko in tests
    return trader, state


def _sale(slug, entry, net, how="sold", entry_at=1000, exit_at=2000, currency="ETH"):
    return {"slug": slug, "entry_price": entry, "net": net, "how": how, "entry_at": entry_at, "exit_at": exit_at,
            "currency": currency}


# ----------------------------------------------------------------------
# Pure rules
# ----------------------------------------------------------------------
def test_minimum_price_is_higher_on_ethereum_mainnet():
    assert min_item_usd(C, "ethereum") == 100 and min_item_usd(C, "base") == 25 and min_item_usd(C, None) == 25


def test_proven_needs_two_profitable_sales_worth_the_minimum_and_ten_dollars_a_sale():
    rates = {"ETH": 3000.0}
    chains = {"big": "base", "eth": "ethereum", "cheap": "base", "thin": "base", "loss": "base"}
    sales = [
        ("A", _sale("big", 0.01, 0.005)), ("C", _sale("big", 0.01, 0.004)),          # $30 items, $15 and $12: proven
        ("A", _sale("eth", 0.02, 0.01)), ("A", _sale("eth", 0.02, 0.01)),            # $60 on mainnet: under $100
        ("A", _sale("cheap", 0.005, 0.004)), ("A", _sale("cheap", 0.005, 0.004)),    # $15 items: too cheap
        ("A", _sale("thin", 0.01, 0.001)), ("A", _sale("thin", 0.01, 0.001)),        # $3 a sale: too little
        ("A", _sale("loss", 0.01, 0.01)), ("A", _sale("loss", 0.01, 0.01)),
        ("A", _sale("loss", 0.01, -0.02, how="stoploss")),                           # 2 wins, but $3.3 a sale
        ("A", _sale("big", 0.01, 0.5, how="removed")),                               # a valuation, not a sale
    ]
    out = proven_collections(sales, lambda s, t: rates[t["currency"]], chains.get, C)
    assert list(out) == ["big"]
    assert out["big"]["sales"] == 2 and out["big"]["wins"] == 2 and round(out["big"]["avg_usd"]) == 14


def test_kept_collections_caps_only_the_ones_c_checks_alone():
    proven = {"a1": {"net_usd": 5}, "o1": {"net_usd": 50}, "o2": {"net_usd": 40}, "o3": {"net_usd": 10}}
    assert kept_collections(proven, ["a1"], 2) == ["a1", "o1", "o2"]
    assert kept_collections(proven, ["a1"], 0) == ["a1"]


def test_readiness_c_checklist():
    ready = SimpleNamespace(min_sales_7d=2, risky_chains=["abstract"], risky_collections={})
    r = readiness_c("x", {"chain": "base"}, {"wins": 2, "sales": 2, "avg_usd": 14.0}, {"sales_7d": 3}, 40.0, C, ready)
    assert r["ready"]
    r = readiness_c("x", {"chain": "ethereum"}, None, {"sales_7d": 3}, 40.0, C, ready)
    assert not r["ready"] and [c["key"] for c in r["checks"] if not c["ok"]] == ["price", "proven"]


# ----------------------------------------------------------------------
# The engine
# ----------------------------------------------------------------------
def test_c_makes_no_offer_on_a_cheap_item_and_a_cheap_sale_never_fills(tmp_path):
    m = FakeMarket()  # 0.1088 ETH floor on Ethereum mainnet
    trader, _ = _c_trader(tmp_path, m, rate=500.0)  # about $54: under C's $100 mainnet minimum
    t0 = int(time.time()) - 20000
    trader.tick(now=t0)
    a, c = trader.store.get_position("kongz"), trader.store_c.get_position("kongz")
    assert a["bid"] == 0.05966 and a["bid_state"] == "top"
    assert c["bid"] is None and c["bid_state"] == "too_cheap"
    m.sale(t0 + 100, 0.059)  # fills A's offer, not C's (C had none)
    trader.tick(now=t0 + 300)
    assert trader.store.get_position("kongz")["status"] == "holding"
    c = trader.store_c.get_position("kongz")
    assert c["status"] == "bidding" and c["bid_seconds"] == 0
    assert [e["kind"] for e in reversed(trader.store_c.get_events())] == ["added", "cheap"]  # said once

    trader.rate_now = lambda cur: 3000.0  # the coin rises: about $326, worth an offer now
    trader.tick(now=t0 + 600)
    c = trader.store_c.get_position("kongz")
    assert c["bid"] == 0.05966 and c["bid_state"] == "top"


def test_strategy_a_is_identical_with_c_on_or_off(tmp_path):
    def run(path, with_c):
        m = FakeMarket()
        trader, _ = _c_trader(path, m) if with_c else _trader(path, m)
        t0 = 1_700_000_000
        trader.tick(now=t0)
        m.top = 0.0610
        trader.tick(now=t0 + 300)
        m.sale(t0 + 400, 0.06, token="42")
        trader.tick(now=t0 + 600)
        m.sale(t0 + 700, 0.105)
        trader.tick(now=t0 + 900)
        trader.tick(now=t0 + 4 * 86400)
        strip = lambda rows, drop: [{k: v for k, v in r.items() if k not in drop} for r in rows]
        return (strip(trader.store.get_positions(include_removed=True), {"created_at", "updated_at"}),
                strip(trader.store.get_trades(), {"id"}),
                [(e["kind"], e["message"]) for e in trader.store.get_events()])

    (tmp_path / "off").mkdir()
    (tmp_path / "on").mkdir()
    assert run(tmp_path / "off", False) == run(tmp_path / "on", True)


def test_c_starts_lowering_its_listing_after_two_days(tmp_path):
    m = FakeMarket()
    trader, _ = _c_trader(tmp_path, m)
    assert trader.exit_for(Book("C", trader.store_c)).lower_after_days == 2
    assert trader.exit_for(Book("A", trader.store)).lower_after_days == trader.sim.exit.lower_after_days == 3
    t0 = int(time.time()) - 10 * 86400
    trader.tick(now=t0)
    m.sale(t0 + 100, 0.059)
    trader.tick(now=t0 + 300)
    trader.tick(now=t0 + 600)  # both listed
    m.floor = 0.1088
    trader.tick(now=t0 + 600 + int(2.2 * 86400))
    a, c = trader.store.get_position("kongz"), trader.store_c.get_position("kongz")
    assert a["status"] == c["status"] == "holding"
    assert c["ask"] < a["ask"]  # C lowered its listing on day 2; A waits until day 3


def test_c_rides_along_with_a_checks(tmp_path):
    m = FakeMarket()
    trader, _ = _c_trader(tmp_path, m)
    t0 = int(time.time()) - 20000
    trader.tick(now=t0)
    # C's own position is due, A's isn't: no check (C adds no calls on a collection A checks)
    trader.store_c.set_fields("kongz", last_tick_at=t0 - 99999)
    assert trader.tick(now=t0 + 120, only_due=True) == 0
    trader.store.set_fields("kongz", last_tick_at=t0 - 99999)
    assert trader.tick(now=t0 + 180, only_due=True) == 1


def _passing(state, slugs, failing=()):
    with sqlite3.connect(state.db_path) as conn:
        for s in slugs:
            conn.execute("INSERT OR REPLACE INTO monitored_collections (slug, last_result_pass) VALUES (?, 1)", (s,))
        for s, rule in failing:
            conn.execute("INSERT OR REPLACE INTO monitored_collections (slug, last_result_pass, last_result_rule) "
                         "VALUES (?, 0, ?)", (s, rule))


def _a_sales(store: SimStore, slug, n=2, entry=0.02, net=0.01):
    with sqlite3.connect(store.db_path) as conn:
        for i in range(n):
            conn.execute("INSERT INTO sim_trades (slug, round, currency, entry_price, entry_at, exit_price, exit_at, "
                         "fees, gas, net, roi_pct, times_outbid, how) VALUES (?, ?, 'ETH', ?, ?, 0, ?, 0, 0, ?, 50, 0, 'sold')",
                         (slug, i + 1, entry, 1000 + i, 2000 + i, net))


def test_a_proven_collection_stays_in_c_when_it_fails_the_daily_rules(tmp_path):
    m = FakeMarket()
    trader, state = _c_trader(tmp_path, m, include_candidates=True, collections=[], candidate_grace_hours=0)
    _passing(state, ["good", "plain"])
    t0 = int(time.time())
    trader.seed(t0)
    assert {p["slug"] for p in trader.store_c.get_positions()} == {"good", "plain"}
    _a_sales(trader.store, "good")  # two $60 sales, $30 profit each (base-chain minimum is $25)
    trader._proven = (0, {})
    _passing(state, [], failing=[("good", "trading_frequency"), ("plain", "trading_frequency")])
    trader.seed(t0 + 60)
    assert trader.store.get_position("good")["status"] == "removed"       # A leaves as before
    assert trader.store_c.get_position("good")["status"] == "bidding"     # C keeps the proven one
    assert trader.store_c.get_position("plain")["status"] == "removed"    # and drops the rest, like A
    # Proven collections go on Buy List C automatically
    buy = BuyListStore(trader.store.db_path, table="buy_list_c", meta="buy_meta_c")
    [item] = buy.get_items()
    assert item["slug"] == "good" and item["added_by"] == "auto" and item["settings"]["strategy"] == "C"
    assert item["settings"]["exit"]["lower_after_days"] == 2
    assert BuyListStore(trader.store.db_path).get_items() == []           # the first Buy List is untouched
    # Taken off by hand: not added back
    buy.remove("good")
    buy.dismiss("good")
    trader.seed(t0 + 120)
    assert buy.get_items() == []
    # A serious rule still takes it out of C
    _passing(state, [], failing=[("good", "verification")])
    trader.seed(t0 + 180)
    assert trader.store_c.get_position("good")["status"] == "removed"


def test_proven_collections_a_dropped_are_brought_back_up_to_the_cap(tmp_path):
    m = FakeMarket()
    trader, state = _c_trader(tmp_path, m, include_candidates=True, collections=[])
    trader.config.simulation.strategy_c.max_own_collections = 1
    _a_sales(trader.store, "best", net=0.02)
    _a_sales(trader.store, "second", net=0.01)
    trader.seed(int(time.time()))
    c = {p["slug"]: p for p in trader.store_c.get_positions()}
    assert list(c) == ["best"] and c["best"]["source"] == "proven"
    assert trader.store.get_position("best") is None  # A doesn't follow it


def test_c_never_runs_when_switched_off(tmp_path):
    m = FakeMarket()
    trader, _ = _trader(tmp_path, m)
    trader.tick(now=int(time.time()))
    with sqlite3.connect(trader.store.db_path) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert not any(t.startswith("simc_") or t.startswith("buy_list_c") for t in tables)


# ----------------------------------------------------------------------
# Dashboard
# ----------------------------------------------------------------------
def test_dashboard_strategy_c_page_and_buy_list_c(tmp_path):
    from src.dashboard.server import DashboardRequestHandler
    from tests.test_simulation import _call, _dash_env
    env = _dash_env(tmp_path)
    cfg_path, cfg, store, ev = env
    for attr in ("sim_store", "sim_store_b", "sim_store_c", "buy_store", "buy_store_c"):
        setattr(DashboardRequestHandler, attr, None)
    with patch.object(DashboardRequestHandler, "config", cfg, create=True), \
         patch.object(DashboardRequestHandler, "evaluator", ev, create=True), \
         patch.object(DashboardRequestHandler, "_rate_now", lambda self: (lambda cur: 3000.0)):
        status, r = _call("GET", "/api/strategy_c", env)
        assert status == 200 and r["enabled"] and r["buy"]["items"] == [] and r["settings"]["min_item_usd"] == 25
        assert r["band"]["max_usd"] is None  # valid JSON for the browser (no Infinity)

        # Buttons on the Simulation page apply to C too
        assert _call("POST", "/api/simulation/add", env, {"slug": "smol-brains"})[0] == 200
        sc = SimStore(cfg.general.state_db_path, strategy="C")
        assert sc.get_position("smol-brains")["status"] == "bidding"
        _call("POST", "/api/simulation/stop", env, {"slug": "smol-brains"})
        assert sc.get_position("smol-brains")["status"] == "stopped"

        status, r = _call("POST", "/api/buylist_c/add", env, {"slug": "smol-brains", "note": "test"})
        assert status == 200 and not r["ready"]["ready"]
        assert _call("POST", "/api/buylist_c/add", env, {"slug": "smol-brains"})[0] == 409
        status, r = _call("GET", "/api/strategy_c", env)
        [item] = r["buy"]["items"]
        assert item["slug"] == "smol-brains" and item["settings"]["strategy"] == "C" and item["enabled"]
        assert _call("GET", "/api/buylist", env)[1]["items"] == []  # the first Buy List is separate
        assert _call("POST", "/api/buylist_c/enable", env, {"slug": "smol-brains", "enabled": False})[0] == 200
        assert _call("POST", "/api/buylist_c/pause_all", env, {"paused": True})[1]["paused_all"] is True
        assert _call("POST", "/api/buylist_c/remove", env, {"slug": "smol-brains"})[0] == 200
        buy_c = BuyListStore(cfg.general.state_db_path, table="buy_list_c", meta="buy_meta_c")
        assert buy_c.get_items() == [] and "smol-brains" in buy_c.dismissed()
        assert _call("POST", "/api/buylist_c/nope", env, {"slug": "x"})[0] == 404
