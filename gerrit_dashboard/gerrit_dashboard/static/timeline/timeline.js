/*
 * Timeline tab.  On page load it asks the server to sync this board's
 * timeline (the server skips it when the last one is recent), shows the
 * progress, then loads the tab's content once the tab is open.  Read
 * marks go back to the server; nothing here talks to Gerrit.
 *
 * The page provides <div id="gd-tl" data-base="/<user>/"> inside the
 * tab pane #tab-timeline, and a count badge #gd-tl-count in its tab.
 */
(function () {
  "use strict";
  var root = document.getElementById("gd-tl");
  if (!root) return;
  var base = root.getAttribute("data-base");
  var pane = document.getElementById("tab-timeline");
  var badge = document.getElementById("gd-tl-count");
  var tz = "UTC";
  try { tz = Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC"; } catch (e) {}
  var LS = "gd-tl-view-" + base;
  var view = "new";
  try { view = localStorage.getItem(LS) === "date" ? "date" : "new"; } catch (e) {}
  var before = "";            // a day the "By date" view was jumped to (exclusive end), "" = today
  var loaded = false, loading = false, syncing = false;

  function active() { return pane && pane.classList.contains("active"); }
  function post(url, body) {
    return fetch(base + url, { method: "POST", headers: { "Content-Type": "application/json" },
                               body: JSON.stringify(body || {}) });
  }
  function ymd(d) {
    return d.getFullYear() + "-" + ("0" + (d.getMonth() + 1)).slice(-2) + "-" + ("0" + d.getDate()).slice(-2);
  }
  function setBadge(n) {
    if (!badge) return;
    badge.textContent = n == null ? "…" : String(n);
    var tab = badge.parentNode;
    if (tab) tab.classList.toggle("attn", !!n);
  }
  function note(msg, err) {
    var el = root.querySelector(".tl-sync");
    if (!msg) { if (el) el.remove(); return; }
    if (!el) { el = document.createElement("p"); el.className = "tl-sync"; root.prepend(el); }
    el.textContent = msg;
    el.classList.toggle("err", !!err);
  }

  // ---- sticky offsets: the nav bar under the tab bar, headings under both ---------
  function stickyTop() {
    var tabs = document.getElementById("gd-tabs");
    var top = 0;
    if (tabs) {
      var cs = getComputedStyle(tabs);
      if (cs.position === "sticky") top = (parseFloat(cs.top) || 0) + tabs.offsetHeight;
    }
    var nav = root.querySelector(".tl-nav");
    var below = top + (nav ? nav.offsetHeight : 0);
    root.style.setProperty("--tl-top", top + "px");
    root.style.setProperty("--tl-top2", below + "px");
    return below;
  }
  window.addEventListener("resize", stickyTop);
  function scrollToEl(el, smooth) {
    window.scrollTo({ top: pageTop(el) - stickyTop() + 1, behavior: smooth ? "smooth" : "auto" });
  }
  // Where an element sits in the page.  A sticky heading reports where it
  // is pinned, not where it belongs, so it is measured from what follows it.
  function pageTop(el) {
    if (getComputedStyle(el).position === "sticky") {
      var next = el.nextElementSibling;
      if (next) return next.getBoundingClientRect().top + window.scrollY - el.offsetHeight;
    }
    return el.getBoundingClientRect().top + window.scrollY;
  }

  // ---- loading the content ---------------------------------------------------
  // A card's identity across loads: its change and the section it is in.
  function cardKey(c) {
    var h = c.previousElementSibling;
    while (h && !h.matches(".tl-tier, .tl-day, .tl-divider")) h = h.previousElementSibling;
    return c.getAttribute("data-change") + "@" + (h ? h.id : "");
  }
  function cardState() {
    var m = {};
    root.querySelectorAll(".tl-card").forEach(function (c) {
      m[cardKey(c)] = { open: c.open, latest: c.getAttribute("data-latest"),
                        state: c.classList.contains("show-state") };
    });
    return m;
  }
  function cardAnchor() {
    var line = stickyTop() + 8, cards = root.querySelectorAll(".tl-card");
    for (var i = 0; i < cards.length; i++) {
      var r = cards[i].getBoundingClientRect();
      if (r.bottom > line && r.height) return { key: cardKey(cards[i]), top: r.top };
    }
    return null;
  }
  function flashCard(c) {
    c.classList.remove("gd-flash");
    void c.offsetWidth;
    c.classList.add("gd-flash");
    c.addEventListener("animationend", function () { c.classList.remove("gd-flash"); }, { once: true });
  }

  // keep: a refresh of what is shown (same view, same day) -- open cards stay
  // open, the position stays, what is new is highlighted.
  function load(opts) {
    if (loading) return;
    loading = true;
    var keep = !!(opts && opts.keep && loaded);
    var prev = keep ? cardState() : null, pos = keep ? cardAnchor() : null;
    var q = "timeline?tz=" + encodeURIComponent(tz) + "&view=" + view +
            (before ? "&before=" + encodeURIComponent(before) + "&days=5" : "");
    fetch(base + q)
      .then(function (r) { return r.text(); })
      .then(function (html) {
        var keepNote = root.querySelector(".tl-sync");
        root.innerHTML = html;
        if (keepNote && syncing) root.prepend(keepNote);
        loaded = true;
        var tl = root.querySelector(".tl");
        if (tl) setBadge(parseInt(tl.getAttribute("data-unread"), 10) || 0);
        wire();
        stickyTop();
        if (keep) {
          root.querySelectorAll(".tl-card").forEach(function (c) {
            var p = prev[cardKey(c)];
            if (p) {
              c.open = p.open;
              if (p.state) toggleState(c);
              if (c.getAttribute("data-latest") > p.latest) flashCard(c);
            } else {
              flashCard(c);
            }
          });
          if (pos) {
            var cards = root.querySelectorAll(".tl-card");
            for (var i = 0; i < cards.length; i++) {
              if (cardKey(cards[i]) === pos.key) {
                window.scrollBy(0, cards[i].getBoundingClientRect().top - pos.top);
                break;
              }
            }
          }
        } else if (before) {
          var first = root.querySelector(".tl-day[id]");
          if (first) scrollToEl(first, false);
        }
      })
      .catch(function () { note("Could not load the timeline.", true); })
      .finally(function () { loading = false; });
  }

  // ---- the page's one refresh (board, then Timeline) -----------------------------
  // The page polls api/status and passes each answer on as a "gd-status"
  // event; its header shows the progress.  Here: load the content once the
  // Timeline part is done, and keep the tab's count current.
  var synced = false;
  window.addEventListener("gd-status", function (ev) {
    var tl = (ev.detail || {}).timeline || {};
    if (tl.running) { syncing = true; return; }
    var was = syncing;
    syncing = false;
    synced = true;
    note(tl.error ? "Last check of Gerrit failed: " + tl.error : "", !!tl.error);
    if (tl.unread != null && !loaded) setBadge(tl.unread);
    if (active() && (was || !loaded)) load({ keep: was });
  });

  if (pane) {
    new MutationObserver(function () {
      if (active() && !loaded && synced && !syncing) load();
      if (active()) stickyTop();
    }).observe(pane, { attributes: true, attributeFilter: ["class"] });
  }

  // ---- reading: a toggle per card ---------------------------------------------------
  function setReadLook(change, read) {
    // The same change can show more than once ("By date": once per day).
    root.querySelectorAll('.tl-card[data-change="' + change + '"]').forEach(function (c) {
      c.classList.toggle("unread", !read);
      c.classList.toggle("is-read", read);
      if (read) c.open = false;
      var b = c.querySelector(".tl-read");
      if (b) {
        b.title = read ? "Mark unread (x)" : "Mark read (x)";
        b.setAttribute("aria-label", read ? "Mark unread" : "Mark read");
      }
    });
    var left = {};
    root.querySelectorAll(".tl-card.unread").forEach(function (c) { left[c.getAttribute("data-change")] = 1; });
    setBadge(Object.keys(left).length);
  }
  function markRead(card) {
    if (!card || !card.classList.contains("unread")) return;
    var change = card.getAttribute("data-change");
    setReadLook(change, true);
    post("api/timeline/read", { change: parseInt(change, 10), upto: card.getAttribute("data-latest") });
  }
  function markUnread(card) {
    if (!card || card.classList.contains("unread")) return;
    var change = card.getAttribute("data-change");
    setReadLook(change, false);
    post("api/timeline/read", { change: parseInt(change, 10), upto: card.getAttribute("data-earliest"),
                                unread: true });
  }
  function toggleRead(card) {
    if (!card) return;
    if (card.classList.contains("unread")) markRead(card); else markUnread(card);
  }
  function markAll() {
    var tl = root.querySelector(".tl");
    if (!tl) return;
    post("api/timeline/read", { all: true, upto: tl.getAttribute("data-latest") })
      .then(function () { load(); });
  }

  // ---- navigation: jump buttons built from the headings; the one in view marked ----
  function sections() {
    return Array.prototype.slice.call(root.querySelectorAll(".tl-tier[id], .tl-day[id], .tl-divider[id]"));
  }
  function buildJumps() {
    var box = document.getElementById("tl-jumps");
    if (!box) return;
    box.innerHTML = "";
    sections().forEach(function (h) {
      var b = document.createElement("button");
      b.type = "button";
      b.className = "tl-jump" + (h.classList.contains("t-you") ? " t-you" : "");
      b.setAttribute("data-target", h.id);
      b.textContent = h.getAttribute("data-tl-short") || h.textContent;
      var n = h.getAttribute("data-tl-n");
      if (n) { var s = document.createElement("span"); s.className = "n"; s.textContent = n; b.appendChild(s); }
      b.addEventListener("click", function () {
        var t = document.getElementById(h.id);
        if (t) scrollToEl(t, true);
      });
      box.appendChild(b);
    });
    stickyTop();
    spy();
  }
  function spy() {
    var box = document.getElementById("tl-jumps");
    if (!box || !active()) return;
    var line = window.scrollY + stickyTop() + 8, here = null, all = sections();
    all.forEach(function (h) { if (pageTop(h) <= line) here = h.id; });
    if (!here && all.length) here = all[0].id;
    box.querySelectorAll(".tl-jump").forEach(function (b) {
      b.classList.toggle("here", b.getAttribute("data-target") === here);
    });
  }
  var spyT = null;
  window.addEventListener("scroll", function () { clearTimeout(spyT); spyT = setTimeout(spy, 60); },
                          { passive: true });

  function setView(v) {
    view = v;
    before = "";
    try { localStorage.setItem(LS, v); } catch (e) {}
    load();
  }
  function jumpToDate(day) {
    // That day at the top of the "By date" view: the view ends the day after.
    var d = new Date(day + "T12:00:00");
    if (isNaN(d)) return;
    d.setDate(d.getDate() + 1);
    view = "date";
    before = day >= ymd(new Date()) ? "" : ymd(d);
    load();
  }

  // ---- a card's other face: the change's row from the board ------------------------
  // The page already has every change of the board rendered in the other
  // tabs; the toggle shows a copy of that row in the card (state, CI slots,
  // reviews, what blocks it), next to what happened.
  function boardRow(number) {
    var rows = document.querySelectorAll('.tabpane:not(#tab-timeline):not(#tab-pings) details.row[data-number="' + number + '"]');
    return rows.length ? rows[0] : null;
  }
  function toggleState(card) {
    if (!card) return;
    var slot = card.querySelector(".tl-row-slot"), btn = card.querySelector(".tl-state");
    var on = !card.classList.contains("show-state");
    if (on && !slot.dataset.filled) {
      var row = boardRow(card.getAttribute("data-change"));
      if (row) {
        var copy = row.cloneNode(true);
        copy.classList.remove("bhidden", "shidden", "hhidden");
        // its buttons belong to the other tab (hide, watch, ...): not here
        copy.querySelectorAll(".rhide, [data-hide], [data-unhide], [data-watch], [data-rm]").forEach(function (b) { b.remove(); });
        copy.open = true;
        slot.appendChild(copy);
      } else {
        var p = document.createElement("p");
        p.className = "tl-row-none";
        p.textContent = "Not on the board now (merged over 30 days ago, abandoned, or in no section). ";
        var a = document.createElement("a");
        a.href = card.getAttribute("data-url"); a.target = "_blank"; a.rel = "noopener";
        a.textContent = "Open in Gerrit";
        p.appendChild(a);
        slot.appendChild(p);
      }
      slot.dataset.filled = "1";
    }
    card.classList.toggle("show-state", on);
    slot.hidden = !on;
    if (btn) btn.setAttribute("aria-pressed", on ? "true" : "false");
    if (on) card.open = true;
  }

  // ---- the board's filter box and branch menu apply here too -------------------------
  // Every word must appear somewhere in the card (subject, people, comment
  // text, branch); branches unticked in the menu are left out.  Sections
  // left empty are hidden with their jump button.
  function applyFilter() {
    var input = document.getElementById("gd-search");
    var q = input ? input.value.trim().toLowerCase() : "";
    var boxes = document.querySelectorAll("#gd-bfilter input[data-branch]");
    var listed = {}, enabled = {};
    boxes.forEach(function (b) {
      listed[b.getAttribute("data-branch")] = 1;
      if (b.checked) enabled[b.getAttribute("data-branch")] = 1;
    });
    root.querySelectorAll(".tl-card").forEach(function (c) {
      if (!c.dataset.hay) c.dataset.hay = (c.textContent + " " + c.getAttribute("data-branch")).toLowerCase().replace(/\s+/g, " ");
      var br = c.getAttribute("data-branch");
      var okq = !q || q.split(/\s+/).every(function (t) { return c.dataset.hay.indexOf(t) >= 0; });
      var okb = !boxes.length || !listed[br] || enabled[br];
      c.classList.toggle("tl-filtered", !(okq && okb));
    });
    var empty = {};
    sections().forEach(function (h) {
      var any = false, total = 0;
      for (var n = h.nextElementSibling; n && !n.matches(".tl-tier, .tl-day, .tl-divider"); n = n.nextElementSibling) {
        if (n.classList.contains("tl-card")) { total++; if (!n.classList.contains("tl-filtered")) any = true; }
      }
      var hide = total > 0 && !any;
      h.classList.toggle("tl-filtered", hide);
      if (hide) empty[h.id] = 1;
    });
    var box = document.getElementById("tl-jumps");
    if (box) box.querySelectorAll(".tl-jump").forEach(function (b) {
      b.classList.toggle("tl-filtered", !!empty[b.getAttribute("data-target")]);
    });
  }
  (function () {
    var input = document.getElementById("gd-search"), t = null;
    if (input) {
      input.addEventListener("input", function () { clearTimeout(t); t = setTimeout(applyFilter, 120); });
      input.addEventListener("keyup", function (ev) { if (ev.key === "Escape") applyFilter(); });
    }
    document.querySelectorAll("#gd-bfilter input[data-branch]").forEach(function (b) {
      b.addEventListener("change", applyFilter);
    });
    document.querySelectorAll("#gd-bfilter [data-ball]").forEach(function (b) {
      b.addEventListener("click", function () { setTimeout(applyFilter, 0); });
    });
  })();

  // ---- keyboard: j/k move, e expand, o open, x read/unread, shift+x all read --------
  var cur = null;
  function cards() { return Array.prototype.slice.call(root.querySelectorAll(".tl-card:not(.tl-filtered)")); }
  function focusCard(c) {
    if (cur) cur.classList.remove("kb");
    cur = c;
    if (!c) return;
    c.classList.add("kb");
    var top = stickyTop() + 48;
    var r = c.getBoundingClientRect();
    if (r.top < top || r.top > window.innerHeight - 80) window.scrollBy(0, r.top - top);
  }
  document.addEventListener("keydown", function (ev) {
    if (!active() || ev.metaKey || ev.ctrlKey || ev.altKey) return;
    var t = document.activeElement;
    if (t && /INPUT|TEXTAREA|SELECT/.test(t.tagName)) return;
    var list = cards();
    if (!list.length) return;
    var i = cur ? list.indexOf(cur) : -1;
    if (ev.key === "j") { focusCard(list[Math.min(list.length - 1, i + 1)]); }
    else if (ev.key === "k") { focusCard(list[Math.max(0, i - 1)]); }
    else if (ev.key === "e" && cur) { cur.open = !cur.open; }
    else if (ev.key === "o" && cur) { window.open(cur.getAttribute("data-url"), "_blank", "noopener"); }
    else if (ev.key === "x" && cur) {
      var wasUnread = cur.classList.contains("unread");
      toggleRead(cur);
      if (wasUnread && list[i + 1]) focusCard(list[i + 1]);   // reading on: move on
    }
    else if (ev.key === "X") { markAll(); }
    else if (ev.key === "s" && cur) { toggleState(cur); }
    else return;
    ev.preventDefault();
  });

  // ---- wiring a freshly loaded fragment ------------------------------------------
  function wireReads(scope) {
    scope.querySelectorAll(".tl-read").forEach(function (b) {
      b.addEventListener("click", function (ev) {
        ev.preventDefault(); ev.stopPropagation();
        toggleRead(b.closest(".tl-card"));
      });
    });
    scope.querySelectorAll(".tl-state").forEach(function (b) {
      b.addEventListener("click", function (ev) {
        ev.preventDefault(); ev.stopPropagation();
        toggleState(b.closest(".tl-card"));
      });
    });
    scope.querySelectorAll(".tl-card .num").forEach(function (a) {
      a.addEventListener("click", function (ev) { ev.stopPropagation(); });
    });
  }
  function wire() {
    cur = null;
    wireReads(root);
    var all = document.getElementById("tl-read-all");
    if (all) all.addEventListener("click", markAll);
    root.querySelectorAll("[data-tl-view]").forEach(function (b) {
      b.addEventListener("click", function () { setView(b.getAttribute("data-tl-view")); });
    });
    var date = document.getElementById("tl-date");
    if (date) {
      date.max = ymd(new Date());
      date.addEventListener("change", function () { if (date.value) jumpToDate(date.value); });
    }
    var today = document.getElementById("tl-today");
    if (today) today.addEventListener("click", function () { before = ""; load(); });
    wireOlder(root);
    wireClamps(root);
    wireHidden(root);
    wireThreads(root);
    buildJumps();
    applyFilter();
  }
  // A change's History in its row on the board (any tab): loaded when first
  // opened.  Rows are many and opened rarely, so one listener for all.
  document.addEventListener("toggle", function (ev) {
    var d = ev.target;
    if (!d.matches || !d.matches("details.tl-history") || !d.open || d.dataset.loaded) return;
    d.dataset.loaded = "1";
    var body = d.querySelector(".tl-history-body");
    fetch(base + "timeline/change?change=" + encodeURIComponent(d.getAttribute("data-change")) +
          "&tz=" + encodeURIComponent(tz))
      .then(function (r) { return r.text(); })
      .then(function (html) {
        body.innerHTML = html;
        wireHidden(body); wireThreads(body); wireClamps(body);
      })
      .catch(function () { body.textContent = "Could not load."; delete d.dataset.loaded; });
  }, true);

  // "whole thread": a comment's conversation, fetched when first opened.
  function wireThreads(scope) {
    scope.querySelectorAll("details.tl-thread").forEach(function (d) {
      d.addEventListener("toggle", function () {
        if (!d.open || d.dataset.loaded) return;
        d.dataset.loaded = "1";
        var q = "change=" + encodeURIComponent(d.getAttribute("data-change")) +
                "&comment=" + encodeURIComponent(d.getAttribute("data-comment")) +
                "&tz=" + encodeURIComponent(tz);
        fetch(base + "timeline/thread?" + q).then(function (r) { return r.text(); })
          .then(function (html) { d.querySelector(".tl-thread-list").innerHTML = html; })
          .catch(function () {
            d.querySelector(".tl-thread-list").textContent = "Could not load.";
            delete d.dataset.loaded;
          });
      });
    });
  }
  // "+N hidden": what the card left out and why, fetched when first opened.
  function wireHidden(scope) {
    scope.querySelectorAll("details.tl-hid").forEach(function (d) {
      d.addEventListener("toggle", function () {
        if (!d.open || d.dataset.loaded) return;
        d.dataset.loaded = "1";
        var q = "change=" + encodeURIComponent(d.getAttribute("data-change")) +
                "&since=" + encodeURIComponent(d.getAttribute("data-since")) +
                "&until=" + encodeURIComponent(d.getAttribute("data-until")) +
                "&tz=" + encodeURIComponent(tz) + (d.getAttribute("data-full") ? "&full=1" : "");
        fetch(base + "timeline/hidden?" + q).then(function (r) { return r.text(); })
          .then(function (html) { d.querySelector(".tl-hid-list").innerHTML = html; })
          .catch(function () {
            d.querySelector(".tl-hid-list").textContent = "Could not load.";
            delete d.dataset.loaded;
          });
      });
    });
  }
  function wireClamps(scope) {
    scope.querySelectorAll(".tl-clamp").forEach(function (el) {
      el.addEventListener("click", function () { el.classList.remove("tl-clamp"); }, { once: true });
    });
  }
  function wireOlder(scope) {
    scope.querySelectorAll("[data-tl-older]").forEach(function (b) {
      b.addEventListener("click", function () {
        b.disabled = true; b.textContent = "loading…";
        fetch(base + "timeline?only=days&view=" + view + "&tz=" + encodeURIComponent(tz) +
              "&before=" + encodeURIComponent(b.getAttribute("data-tl-older")))
          .then(function (r) { return r.text(); })
          .then(function (html) {
            var holder = document.createElement("div");
            holder.innerHTML = html;
            var box = b.parentNode;
            wireOlder(holder);
            wireClamps(holder);
            wireHidden(holder);
            wireThreads(holder);
            wireReads(holder);
            while (holder.firstChild) box.parentNode.insertBefore(holder.firstChild, box);
            box.remove();
            buildJumps();
            applyFilter();
          });
      });
    });
  }
})();
