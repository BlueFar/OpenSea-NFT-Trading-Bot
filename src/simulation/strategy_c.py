"""
Strategy C and Buy List 2: a third set of virtual offers, judged on the same market data as A and B but on its own
list of collections. It never reads or changes A's or B's offers, trades or lists.

How it differs from A:
- Only items worth min_item_usd..max_item_usd (a higher minimum on Ethereum, where gas is dearer).
- Collections are picked by track record: at the start, those where strategy A made a quick profit at that size;
  after that, new candidates of that size join on trial and stay only if they make a profitable round. A
  collection stays on days it fails the bot's daily check, and leaves only for a real reason (floor collapse, lost
  blue tick, losing rounds in a row, no buy for weeks, a failed trial).
- The 40% spread is measured against what items really sold for in the last week (sales at about the floor),
  or the floor, whichever is lower.
- Up to max_items at a time on collections that sell fast: each extra item is its own position, keyed
  "<slug>~2", "<slug>~3". One real sale can fill, or sell, only one of them.
- A buy counts only when OpenSea shows a collection offer accepted at or under our price, while ours was the best
  offer at the last check. A sale counts only while our listing was the cheapest at both checks around it.
"""
import json
import sqlite3
import statistics
import time
from typing import Any, Dict, Iterable, List, Optional

from ..utils.prices import canonical

DAY = 86400
LANE_SEP = "~"

# How a collection got onto Buy List 2 / why it left (shown on the page)
STATE_PROVEN, STATE_TRIAL, STATE_LEFT = "proven", "trial", "left"
REMOVED_BY_YOU = "Removed by you"  # never comes back on its own
DOLLAR_COINS = {"USDG"}  # dollar coins Buy List 2 counts as $1 beyond the dashboard's own stablecoin list


def lane_key(collection: str, n: int) -> str:
    return collection if n <= 1 else f"{collection}{LANE_SEP}{n}"


def collection_of(key: str) -> str:
    return (key or "").split(LANE_SEP, 1)[0]


def lane_no(key: str) -> int:
    parts = (key or "").split(LANE_SEP, 1)
    try:
        return int(parts[1]) if len(parts) == 2 else 1
    except ValueError:
        return 1


def min_item_usd(chain: Optional[str], cfg) -> float:
    return cfg.min_item_usd_ethereum if (chain or "").lower() == "ethereum" else cfg.min_item_usd


def in_range(usd: Optional[float], chain: Optional[str], cfg) -> bool:
    return usd is not None and min_item_usd(chain, cfg) <= usd <= cfg.max_item_usd


def reference_price(floor: Optional[float], sales: Iterable[Dict[str, Any]], currency: str, same_coin,
                    cfg, max_pct: float) -> Dict[str, Any]:
    """
    The price the spread is measured against: the median of recent real sales at about the floor (between
    real_sale_min_pct and max_pct of today's floor, so accepted offers and rare items are left out), or the floor,
    whichever is lower. With fewer than min_sales_for_price such sales, the floor alone.
    """
    if not floor or floor <= 0:
        return {"price": None, "basis": "no_floor", "sales": 0, "median": None}
    lo, hi = floor * cfg.real_sale_min_pct / 100.0, floor * max_pct / 100.0
    prices = [s["price"] for s in sales
              if s.get("price") and same_coin(s.get("currency"), currency) and lo <= s["price"] <= hi]
    if len(prices) < cfg.min_sales_for_price:
        return {"price": floor, "basis": "floor", "sales": len(prices), "median": None}
    med = statistics.median(prices)
    if med < floor:
        return {"price": med, "basis": "sales", "sales": len(prices), "median": med}
    return {"price": floor, "basis": "floor", "sales": len(prices), "median": med}


def allowed_items(trades: List[Dict[str, Any]], cfg) -> int:
    """1 item, plus one per profitable sale within fast_sale_days, up to max_items."""
    fast = sum(1 for t in trades if t.get("how") == "sold" and (t.get("net") or 0) > 0
               and (t.get("exit_at") or 0) - (t.get("entry_at") or 0) <= cfg.fast_sale_days * DAY)
    return max(1, min(cfg.max_items, 1 + fast))


def usd_of(trade_or_pos: Dict[str, Any]) -> Optional[float]:
    """The dollar rate saved with a strategy C fill (in its entry_metrics), if any."""
    try:
        m = json.loads(trade_or_pos.get("entry_metrics") or "{}")
    except ValueError:
        return None
    r = m.get("usd_rate")
    return float(r) if isinstance(r, (int, float)) and r > 0 else None


class CListStore:
    """Buy List 2's collections, in the bot's own SQLite file (table buy_list_c)."""

    COLS = ("slug", "added_at", "state", "why", "trial_started_at", "left_at", "left_why", "chain", "item_usd")

    def __init__(self, db_path: str):
        self.db_path = db_path
        with self._conn() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS buy_list_c (
                    slug TEXT PRIMARY KEY, added_at INTEGER,
                    state TEXT,              -- proven, trial or left
                    why TEXT,                -- how it got on the list
                    trial_started_at INTEGER, left_at INTEGER, left_why TEXT,
                    chain TEXT, item_usd REAL
                )
            """)
            conn.execute("CREATE TABLE IF NOT EXISTS buy_list_c_meta (key TEXT PRIMARY KEY, value TEXT)")
            conn.commit()

    def _conn(self) -> sqlite3.Connection:
        return sqlite3.connect(self.db_path, timeout=10.0)

    def items(self, include_left: bool = True) -> List[Dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(f"SELECT {', '.join(self.COLS)} FROM buy_list_c ORDER BY added_at, slug").fetchall()
        out = [dict(zip(self.COLS, r)) for r in rows]
        return out if include_left else [r for r in out if r["state"] != STATE_LEFT]

    def get(self, slug: str) -> Optional[Dict[str, Any]]:
        with self._conn() as conn:
            r = conn.execute(f"SELECT {', '.join(self.COLS)} FROM buy_list_c WHERE slug=?", (slug,)).fetchone()
        return dict(zip(self.COLS, r)) if r else None

    def active(self) -> List[Dict[str, Any]]:
        return self.items(include_left=False)

    def add(self, slug: str, state: str, why: str, now: int, chain: Optional[str] = None,
            item_usd: Optional[float] = None) -> None:
        with self._conn() as conn:
            conn.execute("INSERT OR REPLACE INTO buy_list_c (slug, added_at, state, why, trial_started_at, left_at, "
                         "left_why, chain, item_usd) VALUES (?, ?, ?, ?, ?, NULL, NULL, ?, ?)",
                         (slug, now, state, why, now if state == STATE_TRIAL else None, chain, item_usd))
            conn.commit()

    def set_state(self, slug: str, state: str, why: Optional[str] = None, now: Optional[int] = None) -> None:
        now = int(now if now is not None else time.time())
        with self._conn() as conn:
            if state == STATE_LEFT:
                conn.execute("UPDATE buy_list_c SET state=?, left_at=?, left_why=? WHERE slug=?", (state, now, why, slug))
            else:
                conn.execute("UPDATE buy_list_c SET state=?, why=COALESCE(?, why) WHERE slug=?", (state, why, slug))
            conn.commit()

    def meta(self, key: str) -> Optional[str]:
        with self._conn() as conn:
            r = conn.execute("SELECT value FROM buy_list_c_meta WHERE key=?", (key,)).fetchone()
        return r[0] if r else None

    def set_meta(self, key: str, value: str) -> None:
        with self._conn() as conn:
            conn.execute("INSERT OR REPLACE INTO buy_list_c_meta (key, value) VALUES (?, ?)", (key, value))
            conn.commit()


def same_coin(a: Optional[str], b: Optional[str]) -> bool:
    return canonical(a) == canonical(b)
