/* Buy List 2: strategy C's own collections and results. Uses the helpers app.js shares as window.NFTM. */
(function () {
  "use strict";
  var N = window.NFTM;
  if (!N) return;
  var esc = N.esc, isNum = N.isNum, fmt = N.fmt;
  function $(id) { return document.getElementById(id); }
  var data = null, busy = false;

  function dollars(n) { return isNum(n) ? (n === 0 ? "$0" : N.usd(n)) : "–"; }
  function signedUsd(n) {
    if (!isNum(n)) return "–";
    return (n > 0 ? "+" : n < 0 ? "−" : "") + dollars(Math.abs(n)).replace("−", "");
  }
  function cls(n) { return !isNum(n) ? "" : n < 0 ? "c-bad" : n > 0 ? "c-good" : ""; }
  function price(n, cur) {
    if (!isNum(n)) return "–";
    var d = n === 0 ? 2 : Math.min(8, Math.max(2, 3 - Math.floor(Math.log10(Math.abs(n)))));
    return '<span class="usd" tabindex="0" data-amt="' + n + '" data-cur="' + esc(cur || "") + '">' + esc(fmt(n, d) + " " + (cur || "")) + "</span>";
  }
  function osLink(slug, text) {
    return '<a href="https://opensea.io/collection/' + encodeURIComponent(slug) + '" target="_blank" rel="noopener">' + esc(text) + "</a>";
  }
  function days(n) { return isNum(n) ? (n < 1 ? fmt(n * 24, 0) + " h" : fmt(n, 1) + " d") : "–"; }

  var STATE = { proven: ["Proven", "good"], trial: ["On trial", "warn"], left: ["Left", "neutral"] };
  var BID = { top: "best offer", alone: "only offer", capped: "at our limit", paused: "no offer: spread too small",
              out_of_range: "no offer: outside the dollar range", no_floor: "waiting for a floor price" };

  function lane(l, cur) {
    var head = "Item " + l.n + ": ";
    if (l.status === "holding") {
      return head + "bought for " + price(l.entry_price, cur) + ", listed at " + price(l.ask, cur) +
        (l.stop_loss_at ? ' <span class="pill bad">stop-loss</span>' : "") + (l.leaving ? " (leaves once sold)" : "");
    }
    if (l.status === "bidding") {
      if (!isNum(l.bid)) return head + esc(BID[l.bid_state] || "offer goes in at the next check");
      return head + "offer " + price(l.bid, cur) + (isNum(l.bid_usd) ? " (" + dollars(l.bid_usd) + ")" : "") + ", " + esc(BID[l.bid_state] || l.bid_state || "");
    }
    return head + esc(l.status);
  }

  function refText(it) {
    var r = it.reference;
    if (!r || !isNum(r.price)) return "";
    return r.basis === "sales" ? "Spread measured against real sales: " + price(r.price, it.currency) + " (median of " + r.sales + ")" :
      "Spread measured against the floor (" + (isNum(r.median) ? r.sales + " recent sales, median not under the floor" :
        (r.sales ? "only " + r.sales + " recent sales, too few yet" : "too few recent sales yet")) + ")";
  }

  function renderList(items) {
    var on = items.filter(function (i) { return i.state !== "left"; }), left = items.filter(function (i) { return i.state === "left"; });
    $("b2ListSub").textContent = on.length + " of " + data.settings.max_collections + " collections" + (left.length ? ", " + left.length + " left" : "");
    if (!items.length) {
      $("b2List").innerHTML = '<p class="chart-note" style="margin:0">No collections yet. The bot fills Buy List 2 at its next check from strategy A\'s quick profits on items of the right size.</p>';
      return;
    }
    function row(it) {
      var st = STATE[it.state] || [it.state, "neutral"];
      var laneHtml = (it.lanes || []).map(function (l) { return '<div class="sub">' + lane(l, it.currency) + "</div>"; }).join("");
      var lanes = it.lanes || [];
      var offers = lanes.filter(function (l) { return l.status === "bidding" && isNum(l.bid); }).length;
      var owned = lanes.filter(function (l) { return l.status === "holding"; }).length;
      var why = it.state === "left" ? "Left " + esc(N.fmtDay(it.left_at)) + ": " + esc(it.left_why || "") : esc(it.why || "");
      return "<tr><td>" + osLink(it.slug, it.name) + ' <span class="pill ' + st[1] + '">' + esc(st[0]) + "</span>" +
        '<div class="sub">' + why + (it.chain ? " · " + esc(N.chainName ? N.chainName(it.chain) : it.chain) : "") + "</div>" +
        (it.state !== "left" ? laneHtml + (refText(it) ? '<div class="sub">' + refText(it) + "</div>" : "") : "") + "</td>" +
        '<td data-l="Offers"' + (offers ? "" : ' class="sub"') + ">" + offers + "</td>" +
        '<td data-l="Owned"' + (owned ? "" : ' class="sub"') + ">" + owned + "</td>" +
        '<td data-l="Rounds">' + it.rounds + (it.rounds ? ' <span class="sub">(' + it.wins + " won)</span>" : "") + "</td>" +
        '<td data-l="Profit" class="' + cls(it.profit_usd) + '">' + signedUsd(it.profit_usd) + "</td>" +
        '<td data-l="Per week" class="' + cls(it.per_week_usd) + '">' + (isNum(it.per_week_usd) ? signedUsd(it.per_week_usd) : "–") + "</td>" +
        "<td>" + (it.state !== "left" ? '<button class="btn ghost" type="button" data-b2-remove="' + esc(it.slug) + '">Remove</button>' : "") + "</td></tr>";
    }
    $("b2List").innerHTML = '<div class="tbl-scroll"><table class="tbl sim-trades"><thead><tr><th>Collection</th><th title="Open offers on this collection right now">Offers</th><th title="Items bought and waiting to sell">Owned</th><th title="Items bought and sold">Rounds</th><th>Profit</th><th>Per week</th><th></th></tr></thead><tbody>' +
      on.map(row).join("") + left.map(row).join("") + "</tbody></table></div>";
  }

  function renderCompare(c) {
    var wk = c.weeks <= 1.05 ? "its first week" : fmt(c.weeks, 1) + " weeks";
    $("b2Compare").innerHTML = '<div class="section-title"><h2>Dollars per week</h2><span>Since Buy List 2 started (' + esc(wk) + ")</span></div>" +
      '<div class="tbl-scroll"><table class="tbl sim-trades"><thead><tr><th>Strategy</th><th>Profit after losses</th><th>Per week</th></tr></thead><tbody>' +
      "<tr><td><strong>Buy List 2</strong><div class=\"sub\">strategy C, its own collections</div></td><td class=\"" + cls(c.c_usd) + '">' + signedUsd(c.c_usd) +
      '</td><td class="' + cls(c.c_per_week) + '">' + signedUsd(c.c_per_week) + "</td></tr>" +
      "<tr><td><strong>The first simulation</strong><div class=\"sub\">strategy A, every collection</div></td><td class=\"" + cls(c.a_usd) + '">' + signedUsd(c.a_usd) +
      '</td><td class="' + cls(c.a_per_week) + '">' + signedUsd(c.a_per_week) + "</td></tr></tbody></table></div>" +
      '<p class="chart-note" style="margin:8px 0 0">Completed sales only, after OpenSea fee, royalty and gas, at today\'s coin prices for A and the price when bought for Buy List 2. Buy List 2 counts buys and sales more strictly, so the same trade can count for A and not for it.</p>';
  }

  function renderTrades(trades) {
    $("b2TradesSub").textContent = trades.length ? trades.length + (trades.length === 1 ? " round trip" : " round trips") : "Bought and sold";
    $("b2Trades").innerHTML = trades.length ? '<div class="tbl-scroll"><table class="tbl sim-trades"><thead><tr><th>Collection</th><th>Bought</th><th>Sold</th><th>Held</th><th>Profit</th></tr></thead><tbody>' +
      trades.slice(0, 100).map(function (t) {
        return "<tr><td>" + osLink(t.slug, t.name || t.slug) + '<div class="sub">' + esc(N.fmtDay(t.exit_at)) +
          (t.how === "stoploss" ? " · stop-loss" : t.how === "stoploss_offer" ? " · stop-loss, took the best offer" : "") + "</div></td><td>" +
          price(t.entry_price, t.currency) + "</td><td>" + price(t.exit_price, t.currency) + "</td><td>" + days(t.days_held) +
          '</td><td class="' + cls(t.net_usd) + '">' + signedUsd(t.net_usd) + (isNum(t.roi_pct) ? ' <span class="sub">(' + (t.roi_pct >= 0 ? "+" : "") + fmt(t.roi_pct, 0) + "%)</span>" : "") + "</td></tr>";
      }).join("") + "</tbody></table></div>" :
      '<p class="chart-note" style="margin-top:0">None yet. A round trip needs a seller to accept a collection offer while ours is the best, then a buyer to take our listing while it is the cheapest.</p>';
  }

  function renderFeed(events) {
    var now = new Date();
    $("b2Feed").innerHTML = events.length ? events.slice(0, 40).map(function (e) {
      var t = N.fmtDay(e.ts) === N.fmtDay(now) ? N.fmtTime(e.ts) : N.fmtDay(e.ts).split(",")[0];
      return "<li><time>" + esc(t) + '</time><span class="dot c-muted"></span><span><strong>' + esc(e.name) + "</strong>" +
        (e.item > 1 ? " (item " + e.item + ")" : "") + ": " + esc(e.message) + "</span></li>";
    }).join("") : '<li style="grid-template-columns:1fr" class="muted">Nothing yet.</li>';
  }

  function render() {
    if (!data.enabled) {
      $("b2Compare").innerHTML = '<p class="chart-note" style="margin:0">Buy List 2 is switched off. Turn it on with <code>simulation: strategy_c: enabled: true</code> in config/config.yaml.</p>';
      ["b2Money", "b2List", "b2Trades", "b2Feed"].forEach(function (id) { $(id).innerHTML = ""; });
      $("b2MoneyNote").textContent = "";
      return;
    }
    var s = data.settings;
    renderCompare(data.compare);
    $("b2MoneyNote").textContent = "Buy List 2's simulated money, in dollars. Items from $" + fmt(s.min_item_usd, 0) + " ($" + fmt(s.min_item_usd_ethereum, 0) +
      " on Ethereum) to $" + fmt(s.max_item_usd, 0) + ". Each box has its own period.";
    if (window.BandPage && window.BandPage.money && (data.bids.length || data.held.length || data.trades.length)) {
      window.BandPage.money("b2Money", data.bids, data.held, data.trades);
    } else {
      $("b2Money").innerHTML = '<div class="card empty" style="grid-column:1/-1">No offers or trades yet.</div>';
    }
    renderList(data.items || []);
    renderTrades(data.trades || []);
    renderFeed(data.events || []);
  }

  function load() {
    if (busy) return;
    busy = true;
    N.api("/api/buylist2").then(function (r) { data = r; render(); }, function () {}).then(function () { busy = false; });
  }

  document.addEventListener("click", function (e) {
    var b = e.target.closest("button[data-b2-remove]"); if (!b) return;
    var slug = b.getAttribute("data-b2-remove");
    b.disabled = true;
    N.post("/api/buylist2/remove", { slug: slug }).then(function () {
      N.toast("Removed from Buy List 2. Its offers come down at the next check; a bought item is sold first.");
      load();
    }, function (err) { N.toast(err.message || "Couldn't remove it."); b.disabled = false; });
  });
  var form = $("b2AddForm");
  if (form) form.addEventListener("submit", function (e) {
    e.preventDefault();
    var v = $("b2AddInput").value.trim(); if (!v) return;
    N.post("/api/buylist2/add", { slug: v }).then(function () {
      $("b2AddInput").value = "";
      N.toast("Added to Buy List 2. The first offer goes in at the bot's next check.");
      load();
    }, function (err) { N.toast(err.message || "Couldn't add it."); });
  });

  window.Buy2Page = { load: load };
})();
