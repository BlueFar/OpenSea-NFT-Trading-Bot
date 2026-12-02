/* Strategy C page and Buy List C. Uses window.NFTM (app.js), window.BuyList and window.BandPage (band.js). */
(function () {
  "use strict";
  var N = window.NFTM;
  if (!N || !document.getElementById("page-stratc")) return;
  var esc = N.esc, isNum = N.isNum, fmt = N.fmt;
  function $(id) { return document.getElementById(id); }
  function dollars(n) { return !isNum(n) ? "–" : n === 0 ? "$0" : N.usd(n); }
  function signedUsd(n) { return !isNum(n) ? "–" : (n > 0 ? "+" : n < 0 ? "−" : "") + dollars(Math.abs(n)).replace("−", ""); }
  function cls(n) { return !isNum(n) ? "" : n < 0 ? "c-bad" : n > 0 ? "c-good" : ""; }
  function days(n) { return isNum(n) ? (n < 1 ? fmt(n * 24, 0) + " h" : fmt(n, 1) + " d") : "–"; }
  function osLink(slug, text) {
    return '<a href="https://opensea.io/collection/' + encodeURIComponent(slug) + '" target="_blank" rel="noopener">' + esc(text) + "</a>";
  }
  function price(n, cur) {
    if (!isNum(n)) return "–";
    var d = n === 0 ? 2 : Math.min(8, Math.max(2, 3 - Math.floor(Math.log10(Math.abs(n)))));
    return '<span class="usd" tabindex="0" data-amt="' + n + '" data-cur="' + esc(cur || "") + '">' + esc(fmt(n, d) + " " + (cur || "")) + "</span>";
  }
  function readyBox(r) { return window.BuyList ? window.BuyList.readyBox(r) : ""; }
  function nameCell(r, sub) {
    return '<td><div class="band-name">' + N.art(r.slug, r.image) + "<div>" + osLink(r.slug, r.name || r.slug) +
      '<div class="sub">' + esc(N.chainName(r.chain) || "") + (sub ? " · " + sub : "") + "</div></div></div></td>";
  }

  var data = null, busy = false;

  function render() {
    var d = data, s = d.settings;
    $("cSub").textContent = "A third set of virtual offers on the same market data, judged separately. No offer on an item worth under $" +
      fmt(s.min_item_usd, 0) + " ($" + fmt(s.min_item_usd_ethereum, 0) + " on Ethereum mainnet), the listing starts going lower after " +
      fmt(s.lower_after_days, 0) + " days unsold (A: " + fmt(s.a_lower_after_days, 0) + "), and proven collections are kept on days they fail the daily rules. " +
      "Strategies A and B and the first Buy List are not changed by it.";
    $("cBanner").innerHTML = (d.missing_prices || []).length ?
      '<div class="banner warn"><span>No dollar price for ' + esc(d.missing_prices.join(", ")) + " right now, so C makes no offer on collections priced in it.</span></div>" : "";

    $("cMoneyNote").textContent = "Strategy C's own results, at any price, from when it started. " + d.too_cheap + " of " + d.bidding +
      " collections it follows are under the minimum price, so it has no offer on them. Each box has its own period.";
    if (!d.bids.length && !d.held.length && !d.trades.length) {
      $("cMoney").innerHTML = '<div class="card empty" style="grid-column:1/-1">No offers, items or sales for strategy C yet. Its first offers go in at the bot\'s next checks.</div>';
    } else if (window.BandPage && window.BandPage.money) {
      window.BandPage.money("cMoney", d.bids, d.held, d.trades);
    }

    renderBuy(d.buy);

    var kept = d.kept || [];
    $("cKeptSub").textContent = kept.length + (kept.length === 1 ? " collection" : " collections") + " · " +
      kept.filter(function (k) { return k.own; }).length + " checked by C alone (at most " + s.max_own_collections + ")";
    $("cKept").innerHTML = kept.length ? '<div class="tbl-scroll"><table class="tbl sim-trades band-tbl"><thead><tr><th>Collection</th><th>Profitable sales</th><th>Profit a sale</th><th>Profit</th><th>Checked by</th></tr></thead><tbody>' +
      kept.map(function (k) {
        return "<tr><td>" + osLink(k.slug, k.name || k.slug) + "</td>" + '<td data-l="Profitable sales">' + k.wins + " of " + k.sales + "</td>" +
          '<td data-l="Profit a sale" class="' + cls(k.avg_usd) + '">' + signedUsd(k.avg_usd) + "</td>" +
          '<td data-l="Profit" class="' + cls(k.net_usd) + '">' + signedUsd(k.net_usd) + "</td>" +
          '<td data-l="Checked by">' + (k.own ? "C alone (A no longer follows it)" : "A, B and C") + "</td></tr>";
      }).join("") + "</tbody></table></div>" :
      '<p class="chart-note">None yet. A collection is proven after ' + s.proven_min_sales + " profitable sales averaging $" + fmt(s.proven_min_avg_usd, 0) +
      " or more, from items worth the minimum price (strategy A's sales count too).</p>";

    $("cBidsSub").textContent = d.bids.length + (d.bids.length === 1 ? " collection" : " collections");
    $("cBids").innerHTML = d.bids.length ? '<div class="tbl-scroll"><table class="tbl sim-trades band-tbl"><thead><tr><th>Collection</th><th>Our offer</th><th>Best other</th><th>Floor</th><th>Bidding</th><th>Ready for Buy List C</th></tr></thead><tbody>' +
      d.bids.map(function (r) {
        var st = r.bid_state === "top" || r.bid_state === "alone" ? '<span class="c-good">best offer</span>' : r.bid_state === "capped" ? '<span class="c-warn">at our limit</span>' : "";
        return "<tr>" + nameCell(r, st) + '<td data-l="Our offer"><strong>' + dollars(r.bid_usd) + '</strong><div class="sub">' + price(r.bid, r.currency) + "</div></td>" +
          '<td data-l="Best other">' + (isNum(r.competitor_top) ? price(r.competitor_top, r.currency) : '<span class="muted">none</span>') + "</td>" +
          '<td data-l="Floor">' + price(r.floor, r.currency) + "</td>" + '<td data-l="Bidding">' + days(r.bid_days) + "</td>" +
          '<td data-l="Ready">' + readyBox(readyOf(r.slug)) + "</td></tr>";
      }).join("") + "</tbody></table></div>" : '<p class="chart-note">No open offers yet.</p>';

    $("cHeldSub").textContent = d.held.length + (d.held.length === 1 ? " item" : " items");
    $("cHeld").innerHTML = d.held.length ? '<div class="tbl-scroll"><table class="tbl sim-trades band-tbl"><thead><tr><th>Collection</th><th>Paid</th><th>Held</th><th>Break-even</th><th>Worth today</th><th>Profit or loss</th></tr></thead><tbody>' +
      d.held.map(function (r) {
        var stage = r.stop_loss_at ? '<span class="c-bad">stop-loss, step ' + (r.sl_steps + 1) + "</span>" : isNum(r.ask) ? "listed at " + price(r.ask, r.currency) : "";
        return "<tr>" + nameCell(r, stage) + '<td data-l="Paid"><strong>' + dollars(r.cost_usd) + '</strong><div class="sub">' + price(r.entry_price, r.currency) + "</div></td>" +
          '<td data-l="Held">' + days(r.days_held) + "</td>" + '<td data-l="Break-even">' + price(r.break_even, r.currency) + "</td>" +
          '<td data-l="Worth today">' + dollars(r.value_usd) + "</td>" + '<td data-l="Profit or loss" class="' + cls(r.net_usd) + '">' + signedUsd(r.net_usd) + "</td></tr>";
      }).join("") + "</tbody></table></div>" : '<p class="chart-note">Nothing held.</p>';

    $("cTradesSub").textContent = d.trades.length + (d.trades.length === 1 ? " sale" : " sales");
    $("cTrades").innerHTML = d.trades.length ? '<div class="tbl-scroll"><table class="tbl sim-trades band-tbl"><thead><tr><th>Collection</th><th>Paid</th><th>Sold</th><th>Held</th><th>Profit</th></tr></thead><tbody>' +
      d.trades.map(function (t) {
        var how = t.how === "stoploss" ? "stop-loss" : t.how === "stoploss_offer" ? "stop-loss, took the best offer" : "";
        return "<tr>" + nameCell(t, esc(N.fmtDay(t.exit_at)) + (how ? " · " + esc(how) : "")) +
          '<td data-l="Paid"><strong>' + dollars(t.cost_usd) + '</strong><div class="sub">' + price(t.entry_price, t.currency) + "</div></td>" +
          '<td data-l="Sold">' + price(t.exit_price, t.currency) + "</td>" + '<td data-l="Held">' + days(t.days_held) + "</td>" +
          '<td data-l="Profit" class="' + cls(t.net_usd) + '">' + signedUsd(t.net_usd) + (isNum(t.roi_pct) ? " <small>" + (t.roi_pct >= 0 ? "+" : "") + fmt(t.roi_pct, 0) + "%</small>" : "") + "</td></tr>";
      }).join("") + "</tbody></table></div>" : '<p class="chart-note">No sales yet.</p>';
  }

  function readyOf(slug) {
    var r = (data.scorecard || []).filter(function (x) { return x.slug === slug; })[0];
    return r ? r.ready : null;
  }

  function buyRow(it, pausedAll) {
    var cur = it.currency || "", s = it.suggest || {};
    var now = s.action === "offer" ? "Right now strategy C offers " + N.moneyText(s.price, cur) + (isNum(s.usd) ? " (" + dollars(s.usd) + ")" : "") :
      s.action === "sell" ? "Holding C's item: listed at " + N.moneyText(s.price, cur) + (isNum(s.usd) ? " (" + dollars(s.usd) + ")" : "") :
      s.action === "too_cheap" ? "No offer right now: the item is worth less than C's minimum" :
      "Not in strategy C right now, so there's nothing to copy";
    var p = it.proven;
    var rec = p ? "Proven: " + p.wins + " profitable of " + p.sales + " sales, " + signedUsd(p.avg_usd) + " a sale (A and C)" : "Not proven yet";
    if (it.rounds) rec += " · C: " + it.rounds + (it.rounds === 1 ? " round" : " rounds") + ", " + it.wins + " profitable" + (isNum(it.realised_usd) ? ", " + signedUsd(it.realised_usd) : "");
    if (isNum(it.sales_7d)) rec += " · " + it.sales_7d + (it.sales_7d === 1 ? " sale" : " sales") + " in 7 days";
    var warns = (it.warnings || []).map(function (w) { return '<p class="buy-warn c-' + (w.level === "bad" ? "bad" : "warn") + '">' + esc(w.text) + "</p>"; }).join("");
    var level = (it.warnings || []).some(function (w) { return w.level === "bad"; }) ? " bad" : (it.warnings || []).length ? " warn" : "";
    var active = it.enabled && !pausedAll;
    return '<div class="fin-row buy-row' + level + '">' + N.art(it.slug, it.image) +
      '<div class="fin-main"><div class="cand-name"><span>' + osLink(it.slug, it.name || it.slug) + "</span></div>" +
      '<div class="cand-meta">' + esc([N.chainName(it.chain), "added " + N.fmtDay(it.added_at) + (it.added_by === "auto" ? " automatically" : "")].filter(Boolean).join(" · ")) + "</div>" +
      (it.note ? '<p class="fin-note">' + esc(it.note) + "</p>" : "") + warns +
      '<p class="fin-state">' + esc(rec) + "</p>" + '<p class="fin-state">' + esc(now) + "</p>" +
      '<div class="buy-ready">' + readyBox(it.ready) + "</div></div>" +
      '<div class="fin-side"><div class="big-switch"><label for="swc-' + esc(it.slug) + '">' + (active ? "Will trade" : it.enabled ? "On (all paused)" : "Paused") + "</label>" +
      '<button class="switch" id="swc-' + esc(it.slug) + '" type="button" role="switch" aria-checked="' + it.enabled + '" data-c-enable="' + esc(it.slug) + '"></button></div>' +
      '<button class="btn ghost" type="button" data-c-remove="' + esc(it.slug) + '" data-name="' + esc(it.name || it.slug) + '">Remove</button></div></div>';
  }

  function renderBuy(b) {
    var n = b.items.length, on = b.tradable.length;
    $("cBuySub").textContent = data.settings.auto_buy_list ? "Proven collections are added automatically; one you remove stays off" : "";
    $("cBuyTop").innerHTML = '<div class="buy-top-text"><strong>' + (b.paused_all ? "Everything is paused" : on + " of " + n + (n === 1 ? " collection" : " collections") + " would be traded") +
      '</strong><span class="muted">A separate list from the first Buy List, built from strategy C\'s rules and results. Nothing is bought or sold: the trading bot isn\'t built yet.</span></div>' +
      '<div class="big-switch"><label for="cPauseAll">Pause all</label><button class="switch lg" id="cPauseAll" type="button" role="switch" aria-checked="' + b.paused_all + '"></button></div>';
    $("cBuyList").innerHTML = n ? b.items.map(function (it) { return buyRow(it, b.paused_all); }).join("") :
      '<div class="empty"><h3>Nothing on Buy List C yet</h3>Proven collections show up here on their own, or add one below.</div>';
  }

  function load() {
    if (busy) return;
    if (document.querySelector("#page-stratc details[open]") && data) return; // don't close a checklist being read
    busy = true;
    N.api("/api/strategy_c").then(function (r) {
      if (!r.enabled) {
        $("cMoney").innerHTML = '<div class="card empty" style="grid-column:1/-1">Strategy C is switched off (simulation.strategy_c.enabled in config.yaml).</div>';
        return;
      }
      data = r; render();
    }, function (e) {
      if (!data) $("cMoney").innerHTML = '<div class="card empty">' + esc(e.message || "Couldn't load this page.") + "</div>";
    }).then(function () { busy = false; });
  }

  $("page-stratc").addEventListener("click", function (e) {
    var t = e.target.closest("button"); if (!t || !data) return;
    if (t.id === "cPauseAll") {
      var p = t.getAttribute("aria-checked") !== "true";
      t.disabled = true;
      N.post("/api/buylist_c/pause_all", { paused: p }).then(function () { N.toast(p ? "Buy List C paused." : "Pause all is off for Buy List C."); load(); },
        function (err) { N.toast(err.message || "Couldn't change that."); }).then(function () { t.disabled = false; });
    } else if (t.hasAttribute("data-c-enable")) {
      var on = t.getAttribute("aria-checked") !== "true";
      t.disabled = true;
      N.post("/api/buylist_c/enable", { slug: t.getAttribute("data-c-enable"), enabled: on }).then(function () { load(); },
        function (err) { N.toast(err.message || "Couldn't change that."); t.disabled = false; });
    } else if (t.hasAttribute("data-c-remove")) {
      if (!window.confirm("Take " + t.getAttribute("data-name") + " off Buy List C? It won't be added back automatically. It stays in the simulation.")) return;
      t.disabled = true;
      N.post("/api/buylist_c/remove", { slug: t.getAttribute("data-c-remove") }).then(function () { N.toast("Removed from Buy List C."); load(); },
        function (err) { N.toast(err.message || "Couldn't remove it."); t.disabled = false; });
    }
  });
  $("cBuyAddForm").addEventListener("submit", function (e) {
    e.preventDefault();
    var input = $("cBuyAddInput"), note = $("cBuyAddNote"), v = input.value.trim(); if (!v) return;
    var btn = this.querySelector("button"); btn.disabled = true;
    N.post("/api/buylist_c/add", { slug: v, note: note.value.trim() }).then(function (r) {
      input.value = ""; note.value = "";
      N.toast(r.ready && r.ready.ready ? "Added to Buy List C. It passes every check." : "Added to Buy List C, not ready yet.");
      load();
    }, function (err) { N.toast(err.message || "Couldn't add it."); }).then(function () { btn.disabled = false; });
  });

  window.StratC = { load: load };
  if ((location.hash || "").slice(1) === "stratc") load();
})();
