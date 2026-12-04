import os
import json
import threading
from datetime import timedelta
from typing import Dict, Any, Optional, List
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs

import yaml

from ..config.settings import load_config, BotConfig, overrides_path_for, deep_merge, reload_env
from ..config.chains import CHAINS, ALL_CHAIN_IDS
from ..storage.state_store import StateStore
from ..providers.opensea.client import OpenSeaClient, OpenSeaNetworkError
from ..providers.opensea.provider import OpenSeaProvider
from ..collectors.orchestrator import CollectionEvaluator
from ..collectors.chain_volume import summarize as summarize_chain_volume
from ..runtime import control, launchd
from ..simulation.engine import check_interval, closing_trade, describe_position
from ..simulation.buylist import (BuyListStore, bot_settings, build_band, buy_warnings, entry_key, held_value,
                                  market_facts, readiness)
from ..simulation.record import track_record
from ..simulation.store import SALE_KINDS, SimStore
from ..simulation.strategy_c import (DOLLAR_COINS, REMOVED_BY_YOU, STATE_LEFT, STATE_PROVEN, CListStore, collection_of, lane_no,
                                     min_item_usd, reference_price, same_coin, usd_of)
from ..runtime.control import BotProcessManager, PID_FILE, LOG_FILE, WORKSPACE_ROOT  # noqa: F401 (re-exported)
from ..utils.logging import setup_logger
from ..utils.net import use_ipv4_only
from ..utils.prices import PriceBook, WRAPPED_TO_NATIVE, usd_rate
from ..utils.time import now_local

logger = setup_logger("dashboard_server")

STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")
STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/static/app.css": ("app.css", "text/css; charset=utf-8"),
    "/static/app.js": ("app.js", "application/javascript; charset=utf-8"),
    "/static/sim.js": ("sim.js", "application/javascript; charset=utf-8"),
    "/static/band.js": ("band.js", "application/javascript; charset=utf-8"),
    "/static/buy2.js": ("buy2.js", "application/javascript; charset=utf-8"),
}

# Rule key -> (config attribute holding the limit, or None for yes/no rules)
RULE_LIMIT_FIELDS = {
    "verification": None,
    "project_age": "min_age_days",
    "listed_items": "max_listed_pct",
    "trading_frequency": "max_threshold",
    "floor_change_1d": "max_change_pct",
    "floor_change_7d": "max_change_pct",
    "offer_to_floor": "min_ratio_pct",
    "net_profit": "min_net_roi_pct",
}


def _telemetry_value(telemetry: Dict[str, Any], key: str) -> Any:
    raw = (telemetry.get(key) or {}).get("value")
    if raw is None:
        return None
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return raw


def _leaf_paths(d: Dict[str, Any], prefix=()) -> List[tuple]:
    out = []
    for k, v in d.items():
        p = prefix + (k,)
        if isinstance(v, dict) and k != "chain_gas":
            out.extend(_leaf_paths(v, p))
        else:
            out.append(p)
    return out


def _delete_path(d: Dict[str, Any], keys: tuple) -> None:
    for k in keys[:-1]:
        d = d.get(k)
        if not isinstance(d, dict):
            return
    d.pop(keys[-1], None)


def _prune_same(new: Dict[str, Any], base: Dict[str, Any]) -> Dict[str, Any]:
    """Keeps only values that differ from base. chain_gas is compared per chain."""
    out: Dict[str, Any] = {}
    for k, v in new.items():
        b = base.get(k) if isinstance(base, dict) else None
        if isinstance(v, dict):
            sub = _prune_same(v, b if isinstance(b, dict) else {})
            if sub:
                out[k] = sub
        elif isinstance(v, float) and isinstance(b, (int, float)) and abs(v - b) < 1e-12:
            continue
        elif v != b:
            out[k] = v
    return out


def _drop_empty(d: Dict[str, Any]) -> None:
    for k in list(d.keys()):
        if isinstance(d[k], dict):
            _drop_empty(d[k])
            if not d[k]:
                del d[k]


class DashboardRequestHandler(BaseHTTPRequestHandler):
    """HTTP Request Handler providing REST endpoints and serving static UI assets."""

    config: BotConfig
    state_store: StateStore
    evaluator: CollectionEvaluator
    config_path: str = "config/config.yaml"
    price_book: Optional[PriceBook] = None

    def log_message(self, format, *args):
        # Suppress verbose standard HTTP server logging in production
        return

    # ------------------------------------------------------------------
    # Plumbing
    # ------------------------------------------------------------------
    def _send_json(self, data: Any, status: int = 200):
        body = json.dumps(data, indent=2, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_text(self, text: str, content_type: str = "text/plain", status: int = 200):
        body = text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, filepath: str, content_type: str):
        if not os.path.exists(filepath):
            self._send_text("Not Found", status=404)
            return
        with open(filepath, "rb") as f:
            data = f.read()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(data)

    def _read_json_body(self) -> Dict[str, Any]:
        length = int(self.headers.get("Content-Length", 0) or 0)
        if length <= 0:
            return {}
        try:
            return json.loads(self.rfile.read(length).decode("utf-8")) or {}
        except (ValueError, UnicodeDecodeError):
            return {}

    def _today(self) -> str:
        return now_local(self.config.general.bot_timezone).strftime("%Y-%m-%d")

    def _days_ago(self, n: int) -> str:
        return (now_local(self.config.general.bot_timezone).date() - timedelta(days=n)).strftime("%Y-%m-%d")

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)

        routes = {
            "/api/status": lambda: self._handle_get_status(),
            "/api/overview": lambda: self._handle_get_overview(),
            "/api/collections": lambda: self._handle_get_collections(query),
            "/api/candidates": lambda: self._handle_get_candidates(query),
            "/api/candidate": lambda: self._handle_get_candidate(query),
            "/api/candidate/dossier": lambda: self._handle_get_candidate_dossier(query),
            "/api/near-misses": lambda: self._handle_get_near_misses(),
            "/api/inspect": lambda: self._handle_inspect_collection(query),
            "/api/settings": lambda: self._handle_get_settings(),
            "/api/logs": lambda: self._handle_get_logs(query),
            "/api/prices": lambda: self._handle_get_prices(),
            "/api/chains": lambda: self._handle_get_chains(),
            "/api/simulation": lambda: self._handle_get_simulation(),
            "/api/final": lambda: self._handle_get_final(),
            "/api/band": lambda: self._handle_get_band(query),
            "/api/buylist": lambda: self._handle_get_buylist(),
            "/api/buylist2": lambda: self._handle_get_buylist2(),
        }
        if path in routes:
            routes[path]()
        elif path in STATIC_FILES:
            name, ctype = STATIC_FILES[path]
            self._send_file(os.path.join(STATIC_DIR, name), ctype)
        else:
            self._send_text("Not Found", status=404)

    def do_POST(self):
        path = urlparse(self.path).path
        if path == "/api/bot/start":
            self._handle_start_bot()
        elif path == "/api/bot/stop":
            self._handle_stop_bot()
        elif path == "/api/settings":
            self._handle_save_settings()
        elif path == "/api/simulation/settings":
            self._handle_simulation_settings()
        elif path.startswith("/api/simulation/"):
            self._handle_simulation_action(path.rsplit("/", 1)[-1])
        elif path.startswith("/api/final/"):
            self._handle_final_action(path.rsplit("/", 1)[-1])
        elif path.startswith("/api/buylist/"):
            self._handle_buylist_action(path.rsplit("/", 1)[-1])
        elif path.startswith("/api/buylist2/"):
            self._handle_buylist2_action(path.rsplit("/", 1)[-1])
        else:
            self._send_text("Not Found", status=404)

    # ------------------------------------------------------------------
    # Status & overview
    # ------------------------------------------------------------------
    def _run_state(self, summary: Dict[str, Any]) -> Dict[str, Any]:
        pid = BotProcessManager.get_running_pid()
        desired = control.read_desired_state()
        telemetry = summary.get("telemetry", {})
        status = _telemetry_value(telemetry, "bot_status")
        if pid is not None:
            state = "paused" if status == "PAUSED_OFFLINE" else "running"
        elif desired["run"]:
            state = "starting"
        else:
            state = "stopped"
        return {"state": state, "pid": pid, "desired_run": desired["run"], "dry_run": desired["dry_run"],
                "desired_updated_at": desired["updated_at"]}

    def _handle_get_status(self):
        summary = self.state_store.get_status_summary()
        run = self._run_state(summary)
        pid = run["pid"]
        uptime_seconds = None
        if pid and os.path.exists(PID_FILE):
            try:
                import time
                uptime_seconds = int(time.time() - os.path.getmtime(PID_FILE))
            except Exception:
                pass
        self._send_json({
            "is_running": pid is not None,
            "status": "RUNNING" if pid else "STOPPED",
            "state": run["state"],
            "pid": pid,
            "uptime_seconds": uptime_seconds,
            "total_candidates": summary.get("total_candidates_found", 0),
            "total_monitored": summary.get("total_monitored_collections", 0),
            "checkpoints": summary.get("checkpoints", {}),
            "telemetry": summary.get("telemetry", {}),
            "bot_timezone": self.config.general.bot_timezone,
        })

    def _handle_get_overview(self):
        import time
        store, cfg = self.state_store, self.config
        summary = store.get_status_summary()
        telemetry = summary.get("telemetry", {})
        run = self._run_state(summary)
        since7 = self._days_ago(6)

        oldest = store.get_oldest_floor_snapshot_ts()
        history_days = max(0.0, (time.time() - oldest) / 86400.0) if oldest else 0.0
        ready_on = None
        if history_days < 7:
            base = oldest or time.time()
            ready_on = time.strftime("%Y-%m-%d", time.localtime(base + 7 * 86400))

        recent = store.get_results_since(self._days_ago(0), limit=25)
        passes7 = store.get_results_since(since7, passes_only=True)
        verification = cfg.filters.verification
        self._send_json({
            **run,
            "started_at": _telemetry_value(telemetry, "started_at"),
            "last_check_at": _telemetry_value(telemetry, "last_evaluation_time"),
            "offline_since": _telemetry_value(telemetry, "offline_since"),
            "checked_today": store.count_results_on(self._today()),
            "shortlisted": store.count_shortlisted(),
            "candidates_7d": self._still_passing(passes7),
            "passed_7d": len({r["slug"] for r in passes7}),
            "dossiers_7d": self._count_info_files(since7),
            "universe": summary.get("total_monitored_collections", 0),
            "skipped_unverified": store.count_skipped_unverified(verification.required_status)
            if cfg.discovery.skip_unverified and verification.enabled else 0,
            "chains_enabled": len(cfg.discovery.chains),
            "chain_counts": store.count_by_chain(),
            "floor_history": {"days": round(history_days, 2), "ready": history_days >= 7, "ready_on": ready_on,
                              "provider_fallback": bool(cfg.floor_history.use_provider_endpoint)},
            "funnel": store.get_rejection_funnel(since7),
            "events": store.get_recent_events(20),
            "recent_results": recent,
            "rules_enabled": {k: bool(getattr(getattr(cfg.filters, k), "enabled", True)) for k in RULE_LIMIT_FIELDS},
            "limits": self._limits(),
            "timezone": cfg.general.bot_timezone,
            "autostart_installed": launchd.is_installed(),
        })

    def _limits(self) -> Dict[str, Any]:
        out = {}
        for key, field in RULE_LIMIT_FIELDS.items():
            out[key] = getattr(getattr(self.config.filters, key), field) if field else None
        return out

    # ------------------------------------------------------------------
    # Bot control
    # ------------------------------------------------------------------
    def _handle_start_bot(self):
        payload = self._read_json_body()
        dry_run = bool(payload.get("dry_run", False))
        control.write_desired_state(True, dry_run=dry_run)
        result = BotProcessManager.start_bot(config_path=self.config_path, dry_run=dry_run)
        if not result.get("success") and result.get("pid"):
            result = {"success": True, "pid": result["pid"], "message": "Bot was already running"}
        self._send_json(result, status=200 if result.get("success") else 400)

    def _handle_stop_bot(self):
        control.write_desired_state(False)
        result = BotProcessManager.stop_bot()
        self._send_json(result, status=200 if result.get("success") else 500)

    # ------------------------------------------------------------------
    # Collections, candidates, near misses
    # ------------------------------------------------------------------
    def _handle_get_collections(self, query):
        search = query.get("q", [None])[0]
        limit = int(query.get("limit", [100])[0])
        collections = self.state_store.get_all_monitored_collections(search=search, limit=limit)
        self._send_json({"collections": collections, "count": len(collections)})

    def _count_info_files(self, since_date_str: str) -> int:
        """Info.md files on disk in day folders from since_date_str on (one per collection per day it passed)."""
        root = os.path.abspath(self.config.general.data_root)
        if not os.path.isdir(root):
            return 0
        n = 0
        for day in os.listdir(root):
            day_path = os.path.join(root, day)
            if len(day) != 10 or day < since_date_str or not os.path.isdir(day_path):
                continue
            n += sum(1 for proj in os.listdir(day_path) if os.path.isfile(os.path.join(day_path, proj, "Info.md")))
        return n

    def _still_passing(self, passes) -> int:
        """Collections that passed in the period and haven't failed a later check."""
        newest: Dict[str, str] = {}
        for r in passes:
            if r["created_at"] and r["created_at"] > newest.get(r["slug"], ""):
                newest[r["slug"]] = r["created_at"]
        latest = self.state_store.get_latest_results(newest)
        return sum(1 for slug, found in newest.items()
                   if not (latest.get(slug, {}).get("pass") is False and (latest[slug].get("at") or "") > found))

    def _handle_get_candidates(self, query):
        """Candidates from the bot's records (with details) plus Info.md folders found on disk."""
        days = max(1, min(90, int(query.get("days", [7])[0])))
        items = self.state_store.get_results_since(self._days_ago(days - 1), passes_only=True)

        data_root = os.path.abspath(self.config.general.data_root)
        candidates = []
        if os.path.exists(data_root):
            for day in sorted(os.listdir(data_root), reverse=True):
                day_path = os.path.join(data_root, day)
                if not os.path.isdir(day_path) or day.startswith("."):
                    continue
                for proj in sorted(os.listdir(day_path)):
                    proj_path = os.path.join(day_path, proj)
                    info_path = os.path.join(proj_path, "Info.md")
                    if os.path.isdir(proj_path) and os.path.exists(info_path):
                        candidates.append({
                            "date": day,
                            "project_name": proj.replace("-", " "),
                            "folder_name": proj,
                            "info_path": info_path,
                            "file_size": os.path.getsize(info_path),
                            "modified_at": os.path.getmtime(info_path),
                        })

        self._send_json({
            "items": items,
            "latest": self.state_store.get_latest_results(i["slug"] for i in items),
            "candidates": candidates,
            "count": len(candidates),
            "history": self.state_store.get_all_candidates_history(limit=50),
        })

    def _safe_info_md(self, path: Optional[str]) -> Optional[str]:
        """Reads an Info.md only if it lives inside the data folder."""
        if not path:
            return None
        root = os.path.realpath(self.config.general.data_root)
        real = os.path.realpath(path)
        if not real.startswith(root + os.sep) or os.path.basename(real) != "Info.md" or not os.path.exists(real):
            return None
        with open(real, "r", encoding="utf-8") as f:
            return f.read()

    def _handle_get_candidate(self, query):
        slug = (query.get("slug", [""])[0] or "").strip()
        date_str = query.get("date", [None])[0]
        if not slug:
            self._send_json({"error": "Missing 'slug'"}, status=400)
            return
        result = self.state_store.get_result(slug, date_str)
        if not result:
            self._send_json({"error": "Not found"}, status=404)
            return
        result["info_md_content"] = self._safe_info_md((result.get("details") or {}).get("info_md"))
        self._send_json(result)

    def _handle_get_candidate_dossier(self, query):
        date_str = query.get("date", [None])[0]
        folder_name = query.get("project", [None])[0]

        if not date_str or not folder_name:
            self._send_json({"error": "Missing 'date' or 'project' query parameters"}, status=400)
            return

        # Security check: prevent directory traversal
        if ".." in date_str or ".." in folder_name or "/" in date_str or "/" in folder_name:
            self._send_json({"error": "Invalid file path"}, status=400)
            return

        info_path = os.path.join(self.config.general.data_root, date_str, folder_name, "Info.md")
        if not os.path.exists(info_path):
            self._send_json({"error": "Dossier not found"}, status=404)
            return

        with open(info_path, "r", encoding="utf-8") as f:
            content = f.read()

        self._send_json({"date": date_str, "project": folder_name, "content": content})

    def _handle_get_near_misses(self):
        """
        Near misses: the latest result per collection in the last 7 days that failed a numeric rule
        (switched on) by at most 50% of its limit, closest first. Early exits stop at the first failed
        rule, so later rules were not checked for those.
        """
        rows = self.state_store.get_results_since(self._days_ago(6))
        seen, near, waiting = set(), [], []
        enabled = {k: bool(getattr(getattr(self.config.filters, k), "enabled", True)) for k in RULE_LIMIT_FIELDS}
        for r in rows:  # newest first
            if r["slug"] in seen:
                continue
            seen.add(r["slug"])
            if r["is_pass"]:
                continue
            d = r.get("details") or {}
            rule = r.get("reject_filter") or d.get("rule")
            if rule and rule.startswith("floor_history"):
                waiting.append(r)
                continue
            value, limit, kind = d.get("value"), d.get("limit"), d.get("kind")
            if rule not in enabled or not enabled[rule] or kind not in ("max", "min"):
                continue
            if not isinstance(value, (int, float)) or not isinstance(limit, (int, float)) or limit <= 0:
                continue
            closeness = abs(value - limit) / limit
            if closeness <= 0.5:
                r["closeness"] = closeness
                near.append(r)
        near.sort(key=lambda r: r["closeness"])
        self._send_json({"near": near[:40], "waiting": waiting[:40]})

    def _handle_inspect_collection(self, query):
        slug = query.get("slug", [None])[0]
        if not slug:
            self._send_json({"error": "Missing 'slug' parameter"}, status=400)
            return

        slug = slug.strip()
        if "opensea.io/collection/" in slug:
            slug = slug.split("opensea.io/collection/")[-1]
        slug = slug.split("?")[0].split("#")[0].strip("/ ").lower()

        # Use the current key from .env, even if it changed after the dashboard started
        client = getattr(getattr(self.evaluator, "provider", None), "client", None)
        if client is not None and hasattr(client, "set_api_key"):
            key = reload_env()
            if key and key != client.api_key:
                client.set_api_key(key)

        try:
            self.evaluator.last_details = None
            report = self.evaluator.evaluate_collection(slug=slug, dry_run=True, stop_on_first_failure=False)
            if not report:
                self._send_json({
                    "slug": slug,
                    "evaluated": False,
                    "error": f"Could not find '{slug}' on OpenSea.",
                }, status=404)
                return

            criteria_data = {}
            for name, crit in report.criteria.items():
                criteria_data[name] = {
                    "name": name,
                    "threshold": crit.threshold,
                    "actual_value": str(crit.actual_value),
                    "unit": crit.unit,
                    "result": crit.result.value,
                    "formula": crit.formula,
                    "notes": crit.notes,
                    "data_quality": crit.data_quality.value,
                    "enabled": self.evaluator.filter_engine.is_enabled(name),
                }

            details = self.evaluator.last_details if isinstance(getattr(self.evaluator, "last_details", None), dict) else None
            self._send_json({
                "slug": slug,
                "evaluated": True,
                "is_overall_pass": report.is_overall_pass,
                "rejection_reasons": report.rejection_reasons,
                "criteria": criteria_data,
                "details": details,
            })
        except OpenSeaNetworkError:
            self._send_json({"slug": slug, "evaluated": False, "error": "OpenSea can't be reached. Check the internet connection."}, status=503)
        except Exception as e:
            logger.error("Error inspecting collection %s: %s", slug, e)
            self._send_json({"slug": slug, "evaluated": False, "error": str(e)}, status=500)

    # ------------------------------------------------------------------
    # Settings (saved to config/overrides.yaml; config.yaml keeps its comments)
    # ------------------------------------------------------------------
    def _settings_payload(self) -> Dict[str, Any]:
        cfg = self.config
        rules = {}
        for key, field in RULE_LIMIT_FIELDS.items():
            rc = getattr(cfg.filters, key)
            rules[key] = {"enabled": bool(getattr(rc, "enabled", True)), "value": getattr(rc, field) if field else None}
        tf = cfg.filters.trading_frequency
        rules["trading_frequency"].update({"min_sales_7d": tf.min_sales_7d, "min_floor_sales_7d": tf.min_floor_sales_7d,
                                           "floor_sale_min_pct": tf.floor_sale_min_pct,
                                           "floor_sale_max_pct": tf.floor_sale_max_pct,
                                           "min_offer_sales_14d": tf.min_offer_sales_14d,
                                           "rare_item_pct": tf.rare_item_pct})
        tm = cfg.trade_model
        enabled = set(cfg.discovery.chains)
        chains = []
        for c in CHAINS:
            default_gas = tm.gas_estimate_eth if c.id == "ethereum" else c.gas
            chains.append({
                "id": c.id, "name": c.name, "coin": c.native, "kind": c.kind,
                "enabled": c.id in enabled,
                "gas": tm.chain_gas.get(c.id, default_gas), "default_gas": default_gas,
            })
        return {
            "rules": rules,
            "trade": {"bid": tm.entry_offer_premium_pct, "sell": tm.target_sale_discount_from_floor_pct,
                      "fee": tm.marketplace_fee_pct},
            "chains": chains,
            "skip_unverified": cfg.discovery.skip_unverified,
            "runtime": {
                "wait_for_internet": cfg.runtime.wait_for_internet,
                "notify_new_candidates": cfg.runtime.notify_new_candidates,
                "notification_sound": cfg.runtime.notification_sound,
            },
            "autostart": {"installed": launchd.is_installed()},
        }

    def _handle_get_prices(self):
        book = getattr(type(self), "price_book", None)
        if book is None:
            book = type(self).price_book = PriceBook(self.state_store)
        self._send_json({"prices": book.prices(), "aliases": WRAPPED_TO_NATIVE})

    def _handle_get_chains(self):
        book = getattr(type(self), "price_book", None)
        if book is None:
            book = type(self).price_book = PriceBook(self.state_store)
        prices = {k: v["usd"] for k, v in book.prices().items() if isinstance(v.get("usd"), (int, float))}
        enabled = set(self.config.discovery.chains)
        chains = [{"id": c.id, "name": c.name, "enabled": c.id in enabled} for c in CHAINS]
        llama = self.state_store.get_telemetry("defillama_nft_volume")
        try:
            llama = json.loads(llama) if llama else None
        except (TypeError, ValueError):
            llama = None
        out = summarize_chain_volume(self.state_store.get_chain_volume(), prices, chains, llama)
        out["interval_hours"] = self.config.scheduler.chain_volume_interval_seconds / 3600.0
        self._send_json(out)

    def _handle_get_settings(self):
        self._send_json(self._settings_payload())

    @staticmethod
    def _number(v: Any, name: str) -> float:
        try:
            f = float(v)
        except (TypeError, ValueError):
            raise ValueError(f"{name} must be a number")
        if f != f or f in (float("inf"), float("-inf")):
            raise ValueError(f"{name} must be a number")
        if f < 0:
            raise ValueError(f"{name} can't be negative")
        return f

    def _overrides_from_payload(self, p: Dict[str, Any]) -> Dict[str, Any]:
        out: Dict[str, Any] = {}
        filters: Dict[str, Any] = {}
        for key, rule in (p.get("rules") or {}).items():
            if key not in RULE_LIMIT_FIELDS:
                raise ValueError(f"Unknown rule '{key}'")
            entry: Dict[str, Any] = {}
            if "enabled" in rule:
                entry["enabled"] = bool(rule["enabled"])
            field = RULE_LIMIT_FIELDS[key]
            if field and rule.get("value") is not None:
                entry[field] = self._number(rule["value"], key)
            if key == "trading_frequency":
                for name, label in (("min_sales_7d", "sales in 7 days"), ("min_floor_sales_7d", "sales at floor price"),
                                    ("min_offer_sales_14d", "offer sales in 14 days")):
                    if rule.get(name) is not None:
                        entry[name] = int(self._number(rule[name], label))
                if rule.get("rare_item_pct") is not None:
                    pct = self._number(rule["rare_item_pct"], "rarest items")
                    if pct > 100:
                        raise ValueError("Rarest items must be between 0 and 100%")
                    entry["rare_item_pct"] = pct
            filters[key] = entry
        if filters:
            out["filters"] = filters

        trade = p.get("trade") or {}
        tm: Dict[str, Any] = {}
        for src, dst in (("bid", "entry_offer_premium_pct"), ("sell", "target_sale_discount_from_floor_pct"),
                         ("fee", "marketplace_fee_pct")):
            if trade.get(src) is not None:
                tm[dst] = self._number(trade[src], src)

        chains = p.get("chains")
        if chains is not None:
            ids = [c["id"] for c in chains if c.get("enabled")]
            unknown = [i for i in ids if i not in ALL_CHAIN_IDS]
            if unknown:
                raise ValueError(f"Unknown chain(s): {', '.join(unknown)}")
            out.setdefault("discovery", {})["chains"] = ids
            gas = {c["id"]: self._number(c["gas"], f"gas for {c['id']}") for c in chains
                   if c.get("gas") is not None and c["id"] in ALL_CHAIN_IDS}
            if gas:
                tm["chain_gas"] = gas
                if "ethereum" in gas:
                    tm["gas_estimate_eth"] = gas["ethereum"]
        if tm:
            out["trade_model"] = tm
        if p.get("skip_unverified") is not None:
            out.setdefault("discovery", {})["skip_unverified"] = bool(p["skip_unverified"])

        rt = p.get("runtime") or {}
        rto = {k: bool(rt[k]) for k in ("wait_for_internet", "notify_new_candidates", "notification_sound") if k in rt}
        if rto:
            out["runtime"] = rto
        return out

    def _base_values(self) -> Dict[str, Any]:
        """config.yaml without dashboard overrides, with each chain's effective default gas filled in."""
        base = load_config(self.config_path, use_overrides=False)
        d = base.model_dump()
        gas = dict(base.trade_model.chain_gas)
        for c in CHAINS:
            gas.setdefault(c.id, base.trade_model.gas_estimate_eth if c.id == "ethereum" else c.gas)
        d["trade_model"]["chain_gas"] = gas
        return d

    def _handle_save_settings(self):
        payload = self._read_json_body()
        try:
            new_overrides = self._overrides_from_payload(payload)
        except (ValueError, KeyError, TypeError) as e:
            self._send_json({"success": False, "error": str(e)}, status=400)
            return

        path = overrides_path_for(self.config_path)
        previous = None
        current: Dict[str, Any] = {}
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                previous = f.read()
            current = yaml.safe_load(previous) or {}
        # Settings sent now replace what was saved before for the same keys; values equal to
        # config.yaml are left out, so later edits to config.yaml (or new defaults) still apply.
        for keys in _leaf_paths(new_overrides):
            _delete_path(current, keys)
        merged = deep_merge(current, _prune_same(new_overrides, self._base_values()))
        _drop_empty(merged)

        header = "# Saved by the dashboard's Settings page. Values here override config.yaml.\n"
        if merged:
            control.atomic_write(path, header + yaml.safe_dump(merged, sort_keys=True))
        elif os.path.exists(path):
            os.remove(path)
        try:
            new_cfg = load_config(self.config_path)
        except Exception as e:
            if previous is None:
                if os.path.exists(path):
                    os.remove(path)
            else:
                control.atomic_write(path, previous)
            self._send_json({"success": False, "error": f"Settings not saved: {e}"}, status=400)
            return

        cls = type(self)
        cls.config = new_cfg
        cls.evaluator = CollectionEvaluator(self.evaluator.provider, self.state_store, new_cfg)
        self.config, self.evaluator = new_cfg, cls.evaluator
        self.state_store.log_event("settings", "Settings saved from the dashboard.")
        self._send_json({"success": True, "settings": self._settings_payload()})

    # ------------------------------------------------------------------
    # Simulation (paper trading; the bot does the checking)
    # ------------------------------------------------------------------
    def _sim_store(self) -> SimStore:
        store = getattr(type(self), "sim_store", None)
        if store is None or store.db_path != self.state_store.db_path:
            store = type(self).sim_store = SimStore(self.state_store.db_path)
        return store

    def _sim_store_b(self) -> SimStore:
        """Strategy B's positions (the stepped-down limit), kept beside strategy A's."""
        store = getattr(type(self), "sim_store_b", None)
        if store is None or store.db_path != self.state_store.db_path:
            store = type(self).sim_store_b = SimStore(self.state_store.db_path, strategy="B")
        return store

    def _sim_store_c(self) -> SimStore:
        """Strategy C's positions (Buy List 2), kept beside A's and B's."""
        store = getattr(type(self), "sim_store_c", None)
        if store is None or store.db_path != self.state_store.db_path:
            store = type(self).sim_store_c = SimStore(self.state_store.db_path, strategy="C")
        return store

    def _clist(self) -> CListStore:
        store = getattr(type(self), "clist_store", None)
        if store is None or store.db_path != self.state_store.db_path:
            store = type(self).clist_store = CListStore(self.state_store.db_path)
        return store

    def _sim_config(self) -> BotConfig:
        try:
            return load_config(self.config_path)
        except Exception:
            return self.config

    def _handle_get_simulation(self):
        import time
        cfg = self._sim_config()
        store, store_b = self._sim_store(), self._sim_store_b()
        discount = cfg.trade_model.target_sale_discount_from_floor_pct
        now = int(time.time())
        last = store.get_last_events()
        b_on = cfg.simulation.strategy_b.enabled
        b_pos = {p["slug"]: p for p in store_b.get_positions()} if b_on else {}
        by_slug, by_slug_b = self._trades_by_slug(store), self._trades_by_slug(store_b) if b_on else {}
        positions = []
        for p in store.get_positions():
            d = dict(describe_position(p, discount), last_event=last.get(p["slug"]),
                     check_every=check_interval(p, cfg.simulation, now),
                     record=track_record(p, by_slug.get(p["slug"], []), discount, now))
            if p["slug"] in b_pos:
                d["b"] = dict(describe_position(b_pos[p["slug"]], discount),
                              record=track_record(b_pos[p["slug"]], by_slug_b.get(p["slug"], []), discount, now))
                if b_pos[p["slug"]]["status"] in ("bidding", "holding"):
                    # The bot checks a collection when either strategy is due
                    d["check_every"] = min(d["check_every"], check_interval(b_pos[p["slug"]], cfg.simulation, now))
            positions.append(d)
        since = now - 3 * 86400
        charts = {}
        for p in positions:
            ticks = store.get_ticks(p["slug"], since_ts=since)
            step = max(1, len(ticks) // 150)  # at most ~150 points per chart
            charts[p["slug"]] = [[t["ts"], t["bid"], t["competitor_top"], t["floor"], t["ask"]] for t in ticks[::step]]
        names = {p["slug"]: p.get("name") or p["slug"] for p in store.get_positions(include_removed=True)}
        trades = store.get_trades()
        trades_b = store_b.get_trades() if b_on else []
        for t in trades + trades_b:
            t["name"] = names.get(t["slug"], t["slug"])
            t["hold_seconds"] = (t["exit_at"] or 0) - (t["entry_at"] or 0)
        for t in trades_b:
            t["strategy"] = "B"
        # Strategy B's own events (its offers, step-downs, fills) join the feed, marked B
        events = [dict(e, strategy="A") for e in store.get_events(80)]
        if b_on:
            # Only where B did something different: the same move at the same check is shown once
            same = {(e["ts"], e["slug"], e["message"]) for e in events}
            events += [dict(e, strategy="B") for e in store_b.get_events(80)
                       if e["kind"] not in ("added", "problem") and (e["ts"], e["slug"], e["message"]) not in same]
            events.sort(key=lambda e: e["ts"], reverse=True)
            events = events[:100]
        for e in events:
            e["name"] = names.get(e["slug"], e["slug"])
        c_on = cfg.simulation.strategy_c.enabled
        c_positions, trades_c = [], []
        if c_on:
            store_c = self._sim_store_c()
            c_positions = [describe_position(p, discount) for p in store_c.get_positions()]
            trades_c = store_c.get_trades(limit=10000)
        summary = self.state_store.get_status_summary()
        sim = cfg.simulation
        self._send_json({
            "strategy_c": {"enabled": c_on, **sim.strategy_c.model_dump()},
            "c_positions": c_positions,
            "trades_c": trades_c,
            "enabled": sim.enabled,
            "include_candidates": sim.include_candidates,
            "final": [f["slug"] for f in store.get_final_list()],
            "buy_list": self._buy_store().slugs(),
            "interval_seconds": sim.interval_seconds,
            "contested_interval_seconds": min(sim.interval_seconds, sim.contested_interval_seconds),
            "quiet_interval_seconds": max(sim.interval_seconds, sim.quiet_interval_seconds),
            "strategy_b": sim.strategy_b.model_dump(),
            "candidate_grace_hours": sim.candidate_grace_hours,
            "exit": sim.exit.model_dump(exclude={"own_wallets"}),
            "min_profit_gap_pct": sim.min_profit_gap_pct,
            "outbid_step_pct": sim.outbid_step_pct,
            "repeat": sim.repeat,
            "exit_discount_pct": discount,
            "bot": self._run_state(summary)["state"],
            "positions": positions,
            "charts": charts,
            "trades": trades,
            "trades_b": trades_b,
            "events": events,
        })

    def _handle_simulation_settings(self):
        """How often the simulation checks, saved to overrides.yaml (the bot picks it up without a restart)."""
        body = self._read_json_body()
        try:
            minutes = float(body.get("interval_minutes"))
        except (TypeError, ValueError):
            minutes = 0
        if not 1 <= minutes <= 1440:
            self._send_json({"error": "Pick between 1 and 1440 minutes."}, status=400)
            return
        path = overrides_path_for(self.config_path)
        current: Dict[str, Any] = {}
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                current = yaml.safe_load(f) or {}
        current.setdefault("simulation", {})["interval_seconds"] = int(round(minutes * 60))
        header = "# Saved by the dashboard's Settings page. Values here override config.yaml.\n"
        control.atomic_write(path, header + yaml.safe_dump(current, sort_keys=True))
        self.state_store.log_event("settings", f"Simulation now checks every {minutes:g} minutes.")
        self._send_json({"success": True, "interval_seconds": int(round(minutes * 60))})

    @staticmethod
    def _slug_from(raw: Any) -> str:
        slug = str(raw or "").strip()
        if "opensea.io/collection/" in slug:
            slug = slug.split("opensea.io/collection/")[-1]
        return slug.split("?")[0].split("#")[0].strip("/ ").lower()

    @staticmethod
    def _trades_by_slug(store: SimStore) -> Dict[str, List[Dict[str, Any]]]:
        out: Dict[str, List[Dict[str, Any]]] = {}
        for t in store.get_trades(limit=10000):
            out.setdefault(t["slug"], []).append(t)
        return out

    def _handle_get_final(self):
        import time
        now = int(time.time())
        cfg = self._sim_config()
        store = self._sim_store()
        discount = cfg.trade_model.target_sale_discount_from_floor_pct
        positions = {p["slug"]: p for p in store.get_positions(include_removed=True)}
        last = store.get_last_events()
        trades_by: Dict[str, List[Dict[str, Any]]] = {}
        for t in store.get_trades(limit=5000):
            trades_by.setdefault(t["slug"], []).append(t)
        b_on = cfg.simulation.strategy_b.enabled
        store_b = self._sim_store_b()
        positions_b = {p["slug"]: p for p in store_b.get_positions(include_removed=True)} if b_on else {}
        trades_b: Dict[str, List[Dict[str, Any]]] = {}
        for t in (store_b.get_trades(limit=5000) if b_on else []):
            trades_b.setdefault(t["slug"], []).append(t)
        items = []
        for f in store.get_final_list():
            pos = positions.get(f["slug"])
            d = describe_position(pos, discount) if pos else {}
            trades = trades_by.get(f["slug"], [])
            items.append({
                **f,
                "name": d.get("name") or f["slug"], "image": d.get("image"), "chain": d.get("chain"),
                "currency": d.get("currency") or (trades[0]["currency"] if trades else None),
                "status": d.get("status"), "bid_state": d.get("bid_state"), "bid": d.get("bid"),
                "competitor_top": d.get("competitor_top"), "floor": d.get("floor"),
                "entry_price": d.get("entry_price"), "ask": d.get("ask"),
                "est_net": d.get("est_net"), "est_roi_pct": d.get("est_roi_pct"),
                "now_net": d.get("now_net"), "now_roi_pct": d.get("now_roi_pct"),
                "trades": len(trades), "realised_net": sum(t["net"] or 0 for t in trades) if trades else None,
                "wins": sum(1 for t in trades if (t["net"] or 0) >= 0),
                "last_event": last.get(f["slug"]), "last_tick_at": d.get("last_tick_at"),
                "trial_state": d.get("trial_state"), "trial_started_at": d.get("trial_started_at"),
                "missed_fills": d.get("missed_fills") or 0, "missed_above_limit": d.get("missed_above_limit") or 0,
                "record": track_record(pos, trades, discount, now) if pos else None,
                "b": self._final_b(positions_b.get(f["slug"]), trades_b.get(f["slug"], []), discount, now) if b_on else None,
            })
        self._send_json({"items": items, "buy_list": self._buy_store().slugs(),
                         "interval_seconds": cfg.simulation.interval_seconds,
                         "min_profit_gap_pct": cfg.simulation.min_profit_gap_pct, "strategy_b": b_on})

    @staticmethod
    def _final_b(pos: Optional[Dict[str, Any]], trades: List[Dict[str, Any]], discount: float,
                 now: int) -> Dict[str, Any]:
        """Strategy B's result for one Final list collection."""
        d = describe_position(pos, discount) if pos else {}
        held = d.get("entry_price") is not None and d.get("status") != "removed"
        return {"status": d.get("status"), "bid": d.get("bid"), "bid_state": d.get("bid_state"), "ask": d.get("ask"),
                "limit_pct": d.get("limit_pct"), "entry_price": d.get("entry_price") if held else None,
                "now_net": d.get("now_net") if held else None, "trades": len(trades),
                "realised_net": sum(t["net"] or 0 for t in trades) if trades else None,
                "record": track_record(pos, trades, discount, now) if pos else None}

    def _handle_final_action(self, action: str):
        if action not in ("add", "remove"):
            self._send_json({"error": "Unknown action"}, status=404)
            return
        body = self._read_json_body()
        slug = self._slug_from(body.get("slug"))
        if not slug:
            self._send_json({"error": "Enter an OpenSea collection link or name."}, status=400)
            return
        store = self._sim_store()
        if action == "remove":
            if not store.remove_final(slug):
                self._send_json({"error": "That collection isn't on the Final list."}, status=404)
                return
            self._send_json({"success": True})
            return
        if any(f["slug"] == slug for f in store.get_final_list()):
            self._send_json({"error": "That collection is already on the Final list."}, status=409)
            return
        if store.get_position(slug) is None and not self._collection_exists(slug):
            return
        store.add_final(slug, added_by="you", note=str(body.get("note") or "")[:500])
        stores = [store] + ([self._sim_store_b()] if self._sim_config().simulation.strategy_b.enabled else [])
        for st in stores:
            pos = st.get_position(slug)
            if pos is None:
                st.add_position(slug, note="Added from the Final list. The first offer goes in at the next check.",
                                source="final")
            elif pos["status"] == "removed":
                st.add_position(slug)
        self._send_json({"success": True})

    def _collection_exists(self, slug: str) -> bool:
        """Checks OpenSea knows the collection; sends the error reply and returns False if not."""
        provider = getattr(self.evaluator, "provider", None)
        client = getattr(provider, "client", None)
        if client is not None and hasattr(client, "set_api_key"):
            key = reload_env()  # the current key from .env, even if it changed after the dashboard started
            if key and key != client.api_key:
                client.set_api_key(key)
        try:
            coll = provider.get_collection(slug) if provider is not None else None
        except OpenSeaNetworkError:
            self._send_json({"error": "Couldn't reach OpenSea. Try again in a minute."}, status=503)
            return False
        except Exception as e:
            self._send_json({"error": f"Couldn't check that collection: {e}"}, status=502)
            return False
        if coll is None:
            self._send_json({"error": f"Couldn't find '{slug}' on OpenSea."}, status=404)
            return False
        return True

    def _handle_simulation_action(self, action: str):
        if action not in ("add", "stop", "start", "remove"):
            self._send_json({"error": "Unknown action"}, status=404)
            return
        body = self._read_json_body()
        slug = self._slug_from(body.get("slug"))
        if not slug:
            self._send_json({"error": "Enter an OpenSea collection link or name."}, status=400)
            return
        store, cfg = self._sim_store(), self._sim_config()
        store_b = self._sim_store_b() if cfg.simulation.strategy_b.enabled else None
        if action == "add":
            existing = store.get_position(slug)
            if existing and existing["status"] != "removed":
                self._send_json({"error": "That collection is already in the simulation."}, status=409)
                return
            if not self._collection_exists(slug):
                return
            store.add_position(slug)
            if store_b is not None:
                store_b.add_position(slug)
            self._send_json({"success": True, "position": store.get_position(slug)})
            return
        pos = store.get_position(slug)
        if pos is None:
            self._send_json({"error": "That collection isn't in the simulation."}, status=404)
            return
        discount = cfg.trade_model.target_sale_discount_from_floor_pct

        def closing_for(p):
            # A bought item that never sold still counts: valued as if sold under today's floor
            return closing_trade(p, discount) if action == "remove" and p["entry_price"] is not None else None

        result = store.set_status(slug, action, closing_trade=closing_for(pos))
        pos_b = store_b.get_position(slug) if store_b is not None else None
        if pos_b is not None and pos_b["status"] != "removed":
            store_b.set_status(slug, action, closing_trade=closing_for(pos_b))  # both strategies follow the button
        self._send_json({"success": True, "position": result})

    # ------------------------------------------------------------------
    # $50-$500 page and Buy List
    # ------------------------------------------------------------------
    def _buy_store(self) -> BuyListStore:
        store = getattr(type(self), "buy_store", None)
        if store is None or store.db_path != self.state_store.db_path:
            store = type(self).buy_store = BuyListStore(self.state_store.db_path)
        return store

    def _rate_now(self):
        """currency -> today's dollar rate (or None), from the same prices as the dashboard's dollar hovers."""
        book = getattr(type(self), "price_book", None)
        if book is None:
            book = type(self).price_book = PriceBook(self.state_store)
        prices = {k: v["usd"] for k, v in book.prices().items() if isinstance(v.get("usd"), (int, float))}
        return lambda cur: usd_rate(cur, prices)

    def _fixed_rates(self, positions, trades, rate_now) -> Dict[str, float]:
        """Dollar rate at about the time each item was bought (saved the first time it is seen)."""
        pairs = [(entry_key("A", p["slug"], p["entry_at"]), rate_now(p.get("currency")))
                 for p in positions if p.get("entry_price") is not None and p.get("entry_at")]
        pairs += [(entry_key("A", t["slug"], t["entry_at"]), rate_now(t.get("currency")))
                  for t in trades if t.get("entry_at")]
        return self._buy_store().entry_rates(pairs)

    def _handle_get_band(self, query=None):
        """
        The $50-$500 page. With scope=final or scope=buy: the same numbers for the Final list or the Buy List
        collections, at any price.
        """
        import time
        now = int(time.time())
        cfg = self._sim_config()
        store = self._sim_store()
        discount = cfg.trade_model.target_sale_discount_from_floor_pct
        positions = store.get_positions(include_removed=True)  # removed ones keep their past trades' records
        trades = store.get_trades(limit=10000)
        final = [f["slug"] for f in store.get_final_list()]
        buy = self._buy_store().slugs()
        band_cfg = cfg.buy_list
        scope = ((query or {}).get("scope") or [""])[0]
        since = None
        if scope in ("final", "buy"):
            keep = set(final if scope == "final" else buy)
            # Each list's results start when the collection joined that list
            joined = store.get_final_list() if scope == "final" else self._buy_store().get_items()
            since = {j["slug"]: int(j.get("added_at") or 0) for j in joined}
            positions = [p for p in positions if p["slug"] in keep]
            trades = [t for t in trades if t["slug"] in keep]
            band_cfg = band_cfg.model_copy(update={"band_min_usd": 0.0, "band_max_usd": float("inf")})
        rate_now = self._rate_now()
        rates = self._fixed_rates(positions, trades, rate_now)
        slugs = {p["slug"] for p in positions} | {t["slug"] for t in trades}
        facts = market_facts(self.state_store.db_path, slugs)
        out = build_band(positions, trades, rate_now, rates, facts, final, buy, band_cfg, discount, now,
                         ready_cfg=cfg.buy_list, since=since)
        out["scope"] = scope or "band"
        out["band"]["max_usd"] = None if scope in ("final", "buy") else out["band"]["max_usd"]
        out["exit_discount_pct"] = discount
        out["missing_prices"] = sorted({p.get("currency") for p in positions
                                        if p.get("currency") and rate_now(p.get("currency")) is None})
        self._send_json(out)

    def _ready_for(self, slug: str, cfg, store: SimStore, rate_now, now: int) -> Dict[str, Any]:
        """The readiness checklist for one collection, from strategy A's results."""
        pos = store.get_position(slug)
        trades = self._trades_by_slug(store).get(slug, [])
        facts = market_facts(self.state_store.db_path, [slug]).get(slug)
        offer_usd = None
        if pos:
            cur = pos.get("currency")
            if pos.get("entry_price") is not None and pos.get("entry_at"):
                r = self._fixed_rates([pos], [], rate_now).get(entry_key("A", slug, pos["entry_at"])) or rate_now(cur)
                offer_usd = pos["entry_price"] * r if r else None
            elif pos.get("bid"):
                r = rate_now(cur)
                offer_usd = pos["bid"] * r if r else None
        on_final = any(f["slug"] == slug for f in store.get_final_list())
        return {"pos": pos, "trades": trades, "facts": facts, "offer_usd": offer_usd,
                "ready": readiness(pos, trades, on_final, facts, offer_usd, (pos or {}).get("chain"), cfg.buy_list,
                                   slug=slug)}

    def _handle_get_buylist(self):
        import time
        now = int(time.time())
        cfg = self._sim_config()
        store, buy = self._sim_store(), self._buy_store()
        discount = cfg.trade_model.target_sale_discount_from_floor_pct
        rate_now = self._rate_now()
        last = store.get_last_events()
        items = []
        for it in buy.get_items():
            r = self._ready_for(it["slug"], cfg, store, rate_now, now)
            pos, trades = r["pos"], r["trades"]
            d = describe_position(pos, discount) if pos else {}
            cur = (pos or {}).get("currency") or it.get("currency")
            rn = rate_now(cur)
            sold = [t for t in trades if t.get("how") in ("sold", "stoploss", "stoploss_offer")]
            held = pos is not None and pos.get("entry_price") is not None and pos.get("status") != "removed"
            hv = held_value(pos, r["facts"], discount) if held else None
            # What the trading bot would do right now: the simulation's offer, or its listing for a held item
            if held:
                suggest = {"action": "sell", "price": pos.get("ask") or (pos["floor"] * (1 - discount / 100.0) if pos.get("floor") else None)}
            elif pos and pos.get("status") == "bidding" and pos.get("bid"):
                suggest = {"action": "offer", "price": pos["bid"]}
            else:
                suggest = {"action": None, "price": None}
            suggest["usd"] = suggest["price"] * rn if suggest["price"] and rn else None
            items.append({
                **it,
                "name": (pos or {}).get("name") or it["slug"], "image": (pos or {}).get("image"),
                "chain": (pos or {}).get("chain"), "currency": cur, "status": (pos or {}).get("status"),
                "bid_state": (pos or {}).get("bid_state"), "floor": (pos or {}).get("floor"),
                "floor_usd": pos["floor"] * rn if pos and pos.get("floor") and rn else None,
                "entry_price": pos.get("entry_price") if held else None, "stop_loss_at": d.get("stop_loss_at"),
                "held_value": hv, "suggest": suggest,
                "rounds": len(sold), "wins": sum(1 for t in sold if (t.get("net") or 0) > 0),
                "realised": sum(t.get("net") or 0 for t in sold), "realised_usd": sum(t.get("net") or 0 for t in sold) * rn if rn else None,
                "sales_7d": (r["facts"] or {}).get("sales_7d"),
                "ready": r["ready"], "warnings": buy_warnings(it, pos, trades, r["ready"], cfg.buy_list, now),
                "last_event": last.get(it["slug"]),
            })
        self._send_json({"items": items, "paused_all": buy.paused_all(), "tradable": buy.tradable(),
                         "live_bot": False})

    # ------------------------------------------------------------------
    # Buy List 2 (strategy C)
    # ------------------------------------------------------------------
    def _handle_get_buylist2(self):
        import time
        now = int(time.time())
        cfg = self._sim_config()
        ccfg = cfg.simulation.strategy_c
        if not ccfg.enabled:
            self._send_json({"enabled": False, "items": [], "bids": [], "held": [], "trades": [], "events": []})
            return
        store, clist = self._sim_store_c(), self._clist()
        discount = cfg.trade_model.target_sale_discount_from_floor_pct
        book_rate = self._rate_now()

        def rate_now(cur):
            return 1.0 if (cur or "").strip().upper() in DOLLAR_COINS else book_rate(cur)
        max_pct = cfg.filters.trading_frequency.floor_sale_max_pct
        positions = store.get_positions(include_removed=True)
        trades = store.get_trades(limit=100000)
        names = {collection_of(p["slug"]): p.get("name") or collection_of(p["slug"]) for p in positions}
        images = {collection_of(p["slug"]): p.get("image") for p in positions if p.get("image")}

        def rate_at_entry(x):
            return usd_of(x) or rate_now(x.get("currency"))

        bids, held, done = [], [], []
        lanes: Dict[str, List[Dict[str, Any]]] = {}
        for p in positions:
            coll = collection_of(p["slug"])
            lanes.setdefault(coll, []).append(p)
            if p["status"] == "removed":
                continue
            rn = rate_now(p.get("currency"))
            if p["status"] == "bidding" and p.get("bid"):
                bids.append({"slug": coll, "placed_at": p.get("round_started_at") or p.get("created_at"),
                             "bid_usd": p["bid"] * rn if rn else 0.0, "bid_state": p.get("bid_state")})
            elif p.get("entry_price") is not None and p["status"] in ("holding", "stopped"):
                r0 = rate_at_entry(p)
                hv = held_value(p, None, discount)
                cost = p["entry_price"] * r0 if r0 else None
                value = hv["value"] * rn if hv and rn else None
                held.append({"slug": coll, "entry_at": p.get("entry_at"), "cost_usd": cost or 0.0, "value_usd": value,
                             "net_usd": (value - cost) if value is not None and cost is not None else None})
        for t in trades:
            if t.get("how") not in SALE_KINDS:
                continue
            r0 = rate_at_entry(t)
            done.append({"slug": collection_of(t["slug"]), "name": names.get(collection_of(t["slug"])),
                         "currency": t.get("currency"), "entry_price": t.get("entry_price"),
                         "exit_price": t.get("exit_price"), "entry_at": t.get("entry_at"), "exit_at": t.get("exit_at"),
                         "net": t.get("net"), "roi_pct": t.get("roi_pct"), "how": t.get("how"),
                         "net_usd": (t.get("net") or 0) * r0 if r0 else 0.0, "cost_usd": (t.get("entry_price") or 0) * r0 if r0 else None,
                         "days_held": round(((t.get("exit_at") or 0) - (t.get("entry_at") or 0)) / 86400.0, 1)})
        done.sort(key=lambda t: t.get("exit_at") or 0, reverse=True)

        items = []
        for m in clist.items():
            coll = m["slug"]
            mine = sorted(lanes.get(coll, []), key=lambda p: lane_no(p["slug"]))
            first = next((p for p in mine if lane_no(p["slug"]) == 1), None) or {}
            mt = [t for t in done if t["slug"] == coll]
            cur = first.get("currency")
            rn = rate_now(cur)
            floor = first.get("floor")
            since = now - int(ccfg.sale_window_days * 86400)
            sales = store.market_sales(coll, since)
            try:
                bot = (self.state_store.get_result(coll) or {}).get("details") or {}
                sales += [{"ts": x["ts"], "price": x["price"], "currency": x.get("currency")}
                          for x in ((bot.get("floor_sales") or {}).get("rows") or [])
                          if x.get("label") == "floor" and isinstance(x.get("price"), (int, float)) and (x.get("ts") or 0) >= since]
            except Exception:
                pass
            ref = reference_price(floor, sales, cur or "", same_coin, ccfg, max_pct) if cur else None
            weeks = max(1.0, (now - (m.get("added_at") or now)) / (7 * 86400.0))
            profit = sum(t["net_usd"] for t in mt)
            stint = sum(t["net_usd"] for t in mt if (t.get("entry_at") or 0) >= (m.get("added_at") or 0))
            items.append({
                **m, "name": names.get(coll, coll), "image": images.get(coll), "chain": first.get("chain") or m.get("chain"),
                "currency": cur, "floor": floor, "floor_usd": floor * rn if floor and rn else None,
                "reference": ref, "min_usd": min_item_usd(first.get("chain") or m.get("chain"), ccfg),
                "lanes": [{"key": p["slug"], "n": lane_no(p["slug"]), "status": p["status"], "bid": p.get("bid"),
                           "bid_usd": p["bid"] * rn if p.get("bid") and rn else None, "bid_state": p.get("bid_state"),
                           "max_bid": p.get("max_bid"), "entry_price": p.get("entry_price"), "ask": p.get("ask"),
                           "entry_at": p.get("entry_at"), "leaving": bool(p.get("leaving")), "note": p.get("note"),
                           "stop_loss_at": p.get("stop_loss_at")}
                          for p in mine if p["status"] != "removed"],
                "rounds": len(mt), "wins": sum(1 for t in mt if t["net_usd"] > 0), "profit_usd": profit,
                "per_week_usd": stint / weeks if m["state"] != STATE_LEFT else None,
            })
        items.sort(key=lambda i: (i["state"] == STATE_LEFT, -(i["profit_usd"] or 0), i.get("added_at") or 0))

        # The comparison: dollars a week, strategy C against strategy A, over the same weeks
        started = int(clist.meta("seeded") or now)
        if started < 1_000_000_000:  # not a time (older marker)
            started = now
        weeks = max(1.0, (now - started) / (7 * 86400.0))
        c_real = sum(t["net_usd"] for t in done if (t.get("exit_at") or 0) >= started)
        a_real = 0.0
        for t in self._sim_store().get_trades(limit=100000):
            if t.get("how") in SALE_KINDS and (t.get("exit_at") or 0) >= started:
                r = rate_now(t.get("currency"))
                a_real += (t.get("net") or 0) * r if r else 0.0
        events = store.get_events(60)
        for e in events:
            e["name"] = names.get(collection_of(e["slug"]), collection_of(e["slug"]))
            e["item"] = lane_no(e["slug"])
        self._send_json({
            "enabled": True, "settings": ccfg.model_dump(), "started_at": started,
            "compare": {"weeks": weeks, "c_usd": c_real, "a_usd": a_real,
                        "c_per_week": c_real / weeks, "a_per_week": a_real / weeks},
            "items": items, "bids": bids, "held": held, "trades": done, "events": events,
            "exit_discount_pct": discount,
        })

    def _handle_buylist2_action(self, action: str):
        import time
        if action not in ("add", "remove"):
            self._send_json({"error": "Unknown action"}, status=404)
            return
        if not self._sim_config().simulation.strategy_c.enabled:
            self._send_json({"error": "Buy List 2 is switched off."}, status=409)
            return
        body = self._read_json_body()
        slug = self._slug_from(body.get("slug"))
        if not slug:
            self._send_json({"error": "Enter an OpenSea collection link or name."}, status=400)
            return
        clist, now = self._clist(), int(time.time())
        cur = clist.get(slug)
        if action == "remove":
            if cur is None or cur["state"] == STATE_LEFT:
                self._send_json({"error": "That collection isn't on Buy List 2."}, status=404)
                return
            clist.set_state(slug, STATE_LEFT, REMOVED_BY_YOU, now)  # the bot takes its offers down at the next check
            self._send_json({"success": True})
            return
        if cur is not None and cur["state"] != STATE_LEFT:
            self._send_json({"error": "That collection is already on Buy List 2."}, status=409)
            return
        if self._sim_store().get_position(slug) is None and not self._collection_exists(slug):
            return
        if len(clist.active()) >= self._sim_config().simulation.strategy_c.max_collections:
            self._send_json({"error": "Buy List 2 is full. Remove a collection first."}, status=409)
            return
        clist.add(slug, STATE_PROVEN, "Added by you", now)
        self._send_json({"success": True})

    def _handle_buylist_action(self, action: str):
        import time
        if action not in ("add", "remove", "enable", "pause_all", "ready"):
            self._send_json({"error": "Unknown action"}, status=404)
            return
        body = self._read_json_body()
        buy = self._buy_store()
        if action == "pause_all":
            buy.set_paused_all(bool(body.get("paused")))
            self.state_store.log_event("buy_list", "Buy List: all trading paused." if body.get("paused")
                                       else "Buy List: pause all switched off.")
            self._send_json({"success": True, "paused_all": buy.paused_all()})
            return
        slug = self._slug_from(body.get("slug"))
        if not slug:
            self._send_json({"error": "Enter an OpenSea collection link or name."}, status=400)
            return
        cfg, store = self._sim_config(), self._sim_store()
        if action == "ready":
            r = self._ready_for(slug, cfg, store, self._rate_now(), int(time.time()))
            self._send_json({"slug": slug, "ready": r["ready"], "on_buy_list": slug in buy.slugs()})
            return
        if action == "remove":
            if not buy.remove(slug):
                self._send_json({"error": "That collection isn't on the Buy List."}, status=404)
                return
            self._send_json({"success": True})
            return
        if action == "enable":
            if not buy.set_enabled(slug, bool(body.get("enabled"))):
                self._send_json({"error": "That collection isn't on the Buy List."}, status=404)
                return
            self._send_json({"success": True})
            return
        if slug in buy.slugs():
            self._send_json({"error": "That collection is already on the Buy List."}, status=409)
            return
        pos = store.get_position(slug)
        if pos is None and not self._collection_exists(slug):
            return
        r = self._ready_for(slug, cfg, store, self._rate_now(), int(time.time()))
        discount = cfg.trade_model.target_sale_discount_from_floor_pct
        buy.add(slug, bot_settings(cfg.simulation, discount), (pos or {}).get("floor"), (pos or {}).get("currency"),
                r["ready"]["ready"], note=str(body.get("note") or "")[:500])
        self._send_json({"success": True, "ready": r["ready"]})

    # ------------------------------------------------------------------
    # Logs
    # ------------------------------------------------------------------
    def _handle_get_logs(self, query):
        max_lines = int(query.get("lines", [150])[0])
        if not os.path.exists(LOG_FILE):
            self._send_json({"lines": ["No logs yet. Start the bot to begin logging."]})
            return

        try:
            with open(LOG_FILE, "r", encoding="utf-8", errors="replace") as f:
                lines = f.readlines()
            tail_lines = [l.rstrip("\r\n") for l in lines[-max_lines:]]
            self._send_json({"lines": tail_lines, "total_lines": len(lines)})
        except Exception as e:
            self._send_json({"lines": [f"Error reading logs: {e}"]})


def run_dashboard_server(host: str = "127.0.0.1", port: int = 5050, config_path: str = "config/config.yaml",
                         supervise: bool = True):
    """Starts the dashboard HTTP server and the bot supervisor."""
    cfg = load_config(config_path)
    store = StateStore(cfg.general.state_db_path)
    use_ipv4_only(cfg.runtime.ipv4_only)
    client = OpenSeaClient(api_key=cfg.opensea_api_key, request_delay=cfg.scheduler.request_delay_seconds)
    provider = OpenSeaProvider(client)
    evaluator = CollectionEvaluator(provider, store, cfg)

    # Attach to request handler class
    DashboardRequestHandler.config = cfg
    DashboardRequestHandler.state_store = store
    DashboardRequestHandler.evaluator = evaluator
    DashboardRequestHandler.config_path = config_path
    DashboardRequestHandler.price_book = PriceBook(store)

    if supervise:
        sup = control.Supervisor(config_path=config_path, state_store=store)
        threading.Thread(target=sup.run_forever, name="bot-supervisor", daemon=True).start()

    httpd = ThreadingHTTPServer((host, port), DashboardRequestHandler)
    print(f"\n=======================================================")
    print(f"NFT Monitor dashboard running at: http://{host}:{port}")
    print(f"=======================================================\n")

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping dashboard server...")
    finally:
        httpd.server_close()
