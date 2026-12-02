"""
Strategy C: a third set of virtual offers on the same market data, built on what strategy A's first seven weeks
showed. Almost all of A's profit came from items worth $25 or more, and from items that sold within three days.

- No offer while an item is worth less than min_item_usd (min_item_usd_ethereum on Ethereum mainnet, where gas
  alone is about $10 a trade). Items bought before that keep selling as normal.
- Selling starts lowering the listing after lower_after_days (2) instead of A's 3.
- A "proven" collection (proven_min_sales profitable sales averaging proven_min_avg_usd or more, from items at or
  above the minimum price, in strategy A or C) is kept in C even on days it fails the bot's daily rules, unless
  it fails a serious one (lost its blue tick, a listings jump, a big 1-day floor drop). Up to max_own_collections
  of them that strategy A no longer watches are checked by C alone; those are the only extra OpenSea calls.
- Buy List C: proven collections are put on it automatically. Taken off by hand, they stay off until added back.

Everything else (the offer limit, outbid step, stop-loss) is strategy A's.
"""
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from .store import SALE_KINDS

ETHEREUM_CHAINS = {"ethereum", "eth", "mainnet"}


def min_item_usd(cfg_c, chain: Optional[str]) -> float:
    """The smallest item, in dollars, strategy C makes an offer on."""
    if (chain or "").lower() in ETHEREUM_CHAINS:
        return float(cfg_c.min_item_usd_ethereum)
    return float(cfg_c.min_item_usd)


def proven_collections(sales: Iterable[Tuple[str, Dict[str, Any]]], rate_for: Callable[[str, Dict[str, Any]], Optional[float]],
                       chain_of: Callable[[str], Optional[str]], cfg_c) -> Dict[str, Dict[str, Any]]:
    """
    sales: (strategy, trade) pairs from strategies A and C. rate_for(strategy, trade) -> dollar rate of the coin
    when the item was bought (or None). Only real sales of items bought at or above C's minimum price count.
    Returns slug -> {"sales", "wins", "net_usd", "avg_usd", "last_exit"} for every proven collection.
    """
    agg: Dict[str, Dict[str, Any]] = {}
    for strategy, t in sales:
        if t.get("how") not in SALE_KINDS or not t.get("entry_price"):
            continue
        rate = rate_for(strategy, t)
        if not rate:
            continue
        if t["entry_price"] * rate < min_item_usd(cfg_c, chain_of(t["slug"])):
            continue
        net_usd = (t.get("net") or 0.0) * rate
        a = agg.setdefault(t["slug"], {"sales": 0, "wins": 0, "net_usd": 0.0, "last_exit": 0})
        a["sales"] += 1
        a["wins"] += 1 if net_usd > 0 else 0
        a["net_usd"] += net_usd
        a["last_exit"] = max(a["last_exit"], t.get("exit_at") or 0)
    out = {}
    for slug, a in agg.items():
        a["avg_usd"] = a["net_usd"] / a["sales"]
        if a["wins"] >= cfg_c.proven_min_sales and a["avg_usd"] >= cfg_c.proven_min_avg_usd:
            out[slug] = a
    return out


def kept_collections(proven: Dict[str, Dict[str, Any]], a_active: Iterable[str], cap: int) -> List[str]:
    """
    The proven collections C keeps: all those strategy A still checks (no extra calls), plus the best `cap` by
    dollar profit that only C would check.
    """
    a_active = set(a_active)
    shared = [s for s in proven if s in a_active]
    own = sorted((s for s in proven if s not in a_active), key=lambda s: -proven[s]["net_usd"])[:max(0, cap)]
    return shared + own


def c_settings(sim_cfg, exit_discount_pct: float) -> Dict[str, Any]:
    """The trading settings saved with a Buy List C row."""
    c = sim_cfg.strategy_c
    ex = sim_cfg.exit.model_dump(exclude={"own_wallets"})
    ex["lower_after_days"] = c.lower_after_days
    return {
        "strategy": "C",
        "min_profit_gap_pct": sim_cfg.min_profit_gap_pct,
        "outbid_step_pct": sim_cfg.outbid_step_pct,
        "exit_discount_pct": exit_discount_pct,
        "repeat": sim_cfg.repeat,
        "min_item_usd": c.min_item_usd,
        "min_item_usd_ethereum": c.min_item_usd_ethereum,
        "exit": ex,
    }


def readiness_c(slug: str, pos: Optional[Dict[str, Any]], proven: Optional[Dict[str, Any]],
                facts: Optional[Dict[str, Any]], item_usd: Optional[float], cfg_c, ready_cfg) -> Dict[str, Any]:
    """Buy List C's checklist: worth enough, a proven record, buyers this week, and no known chain risk."""
    chain = (pos or {}).get("chain")
    checks = []
    least = min_item_usd(cfg_c, chain)
    checks.append({"key": "price", "label": f"Item worth at least ${least:,.0f}"
                                             + (" (Ethereum mainnet)" if least == cfg_c.min_item_usd_ethereum
                                                and least != cfg_c.min_item_usd else ""),
                   "ok": None if item_usd is None else item_usd >= least,
                   "detail": f"${item_usd:,.0f}" if item_usd is not None else "no dollar price yet"})
    if proven:
        detail = (f"{proven['wins']} profitable of {proven['sales']} sales, ${proven['avg_usd']:,.0f} a sale on "
                  f"average")
    else:
        detail = "not yet"
    checks.append({"key": "proven", "label": f"Proven: {cfg_c.proven_min_sales}+ profitable sales averaging "
                                             f"${cfg_c.proven_min_avg_usd:,.0f}+ (strategy A or C)",
                   "ok": bool(proven), "detail": detail})
    s7 = (facts or {}).get("sales_7d")
    checks.append({"key": "sales", "label": f"At least {ready_cfg.min_sales_7d} sales in the last 7 days",
                   "ok": None if s7 is None else s7 >= ready_cfg.min_sales_7d,
                   "detail": "not checked yet" if s7 is None else f"{s7} in 7 days"})
    risky_chain = (chain or "").lower() in {c.lower() for c in ready_cfg.risky_chains}
    why = ready_cfg.risky_collections.get(slug)
    checks.append({"key": "chain", "label": "No known shutdown or chain risk", "ok": not (risky_chain or why),
                   "detail": why or (f"{chain} is on the risky chains list" if risky_chain else None)})
    return {"ready": all(c["ok"] is True for c in checks), "checks": checks,
            "failing": [c["label"] for c in checks if c["ok"] is not True]}


def compute_proven(store_a, store_c, entry_rates: Callable, rate_now: Callable, cfg_c) -> Dict[str, Dict[str, Any]]:
    """
    Proven collections from strategy A's and C's sales. entry_rates(pairs) -> fixed dollar rates by
    "strategy:slug:entry_at" (BuyListStore.entry_rates: today's rate is saved for a key seen the first time).
    """
    sales = [("A", t) for t in store_a.get_trades(limit=100000)] + [("C", t) for t in store_c.get_trades(limit=100000)]
    sales = [(s, t) for s, t in sales if t.get("how") in SALE_KINDS and t.get("entry_at")]

    def key(s, t):
        return f"{s}:{t['slug']}:{int(t['entry_at'])}"

    rates = entry_rates([(key(s, t), rate_now(t.get("currency"))) for s, t in sales])
    chains = {p["slug"]: p.get("chain") for p in store_a.get_positions(include_removed=True)}
    chains.update({p["slug"]: p.get("chain") for p in store_c.get_positions(include_removed=True) if p.get("chain")})
    return proven_collections(sales, lambda s, t: rates.get(key(s, t)), chains.get, cfg_c)
