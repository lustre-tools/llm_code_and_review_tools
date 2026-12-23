/*
 * The board updates in place after a refresh: only what changed comes from
 * the server, the rest stays exactly as it is (open rows, the scroll
 * position, filters, the tab).
 *
 * The page marks its blocks with comments the server fingerprinted
 * (board_diff.py):  <!--b:KEY s=SKELETON f=SUBTREE--> element <!--/b:KEY-->
 * update() sends, per block, the fingerprints it has to api/board, which answers with
 * the block tree: a block it has whole is just its key; one whose
 * skeleton it has lists its children; any other comes as HTML with
 * <!--ref:KEY--> where its children go.  Rows that are new or changed get
 * a short highlight.
 *
 * Needs window.gdBoardHooks from the page: {base, wire, visibility,
 * setTab, currentTab}.
 */
(function () {
  "use strict";
  // the whole page: only the board's blocks carry markers (both designs)
  var main = document.body;
  var START = /^b:([A-Za-z0-9_.:-]+) s=(\w+) f=(\w+)$/;
  var END = /^\/b:([A-Za-z0-9_.:-]+)$/;
  var running = false;

  function index() {
    var out = {}, it = document.createNodeIterator(main, NodeFilter.SHOW_COMMENT), n, m;
    while ((n = it.nextNode())) {
      if ((m = START.exec(n.data))) out[m[1]] = { start: n, s: m[2], f: m[3] };
      else if ((m = END.exec(n.data)) && out[m[1]]) out[m[1]].end = n;
    }
    return out;
  }

  // the nodes of a block, start marker to end marker
  function rangeOf(b) {
    var nodes = [], n = b.start;
    while (n) { nodes.push(n); if (n === b.end) break; n = n.nextSibling; }
    return nodes;
  }
  function elementOf(b) {
    for (var n = b.start.nextSibling; n && n !== b.end; n = n.nextSibling) if (n.nodeType === 1) return n;
    return null;
  }
  function detach(b) {
    var nodes = rangeOf(b);
    nodes.forEach(function (x) { if (x.parentNode) x.parentNode.removeChild(x); });
    return nodes;
  }

  // The nodes for block `node` (from the server's tree), reusing what the
  // page has.  `idx` is the page's blocks before the update.
  function build(node, idx, flashed) {
    var cur = idx[node.k];
    if (cur && cur.end && cur.f === node.f) return detach(cur);         // whole, unchanged
    if (cur && cur.end && node.h === undefined) {                      // same element: look inside
      (node.c || []).forEach(function (c) { replaceInPlace(c, idx, flashed); });
      cur.start.data = "b:" + node.k + " s=" + node.s + " f=" + node.f;
      return detach(cur);
    }
    var tpl = document.createElement("template");
    tpl.innerHTML = node.h;
    var frag = tpl.content, refs = [], it = document.createNodeIterator(frag, NodeFilter.SHOW_COMMENT), r;
    while ((r = it.nextNode())) if (r.data.indexOf("ref:") === 0) refs.push(r);
    refs.forEach(function (ref) {
      var key = ref.data.slice(4), child = null;
      (node.c || []).forEach(function (c) { if (c.k === key) child = c; });
      var nodes = child ? build(child, idx, flashed) : [];
      var parent = ref.parentNode;
      nodes.forEach(function (x) { parent.insertBefore(x, ref); });
      parent.removeChild(ref);
    });
    var el = null;
    for (var i = 0; i < frag.childNodes.length; i++) if (frag.childNodes[i].nodeType === 1) { el = frag.childNodes[i]; break; }
    if (el && el.matches("details.row")) {
      var old = cur && cur.end ? elementOf(cur) : null;
      if (old && old.open) el.open = true;          // a changed row stays open if it was
      flashed.push(el);
    }
    var out = [document.createComment("b:" + node.k + " s=" + node.s + " f=" + node.f)];
    Array.prototype.forEach.call(frag.childNodes, function (x) { out.push(x); });
    out.push(document.createComment("/b:" + node.k));
    return out;
  }

  // Put block `node` where the page has it now.
  function replaceInPlace(node, idx, flashed) {
    var cur = idx[node.k];
    if (!cur || !cur.end) throw new Error("block " + node.k + " not on the page");
    if (cur.f === node.f) return;
    var spot = document.createComment("gd");
    cur.start.parentNode.insertBefore(spot, cur.start);
    var nodes = build(node, idx, flashed);
    // what is left of the old block (not reused inside the new one)
    if (cur.start.parentNode) rangeOf(cur).forEach(function (x) { if (x.parentNode) x.parentNode.removeChild(x); });
    var parent = spot.parentNode;
    nodes.forEach(function (x) { parent.insertBefore(x, spot); });
    parent.removeChild(spot);
  }

  // Keep what you were looking at where it was.
  function anchor() {
    var pane = document.querySelector(".tabpane.active");
    if (!pane) return null;
    var rows = pane.querySelectorAll("details.row, details.grp > summary, .sechead");
    for (var i = 0; i < rows.length; i++) {
      var r = rows[i].getBoundingClientRect();
      if (r.bottom > 160 && r.height) return { el: rows[i], key: keyOf(rows[i]), top: r.top };
    }
    return null;
  }
  function keyOf(el) {
    var host = el.closest("details.row, details.grp, .sechead") || el;
    for (var n = host.previousSibling; n; n = n.previousSibling) {
      if (n.nodeType === 8) { var m = START.exec(n.data); if (m) return m[1]; }
      if (n.nodeType === 1) break;
    }
    return null;
  }
  function restore(a) {
    if (!a) return;
    var el = a.el.isConnected ? a.el : null;
    if (!el && a.key) { var b = index()[a.key]; el = b ? elementOf(b) : null; }
    if (!el) return;
    window.scrollBy(0, el.getBoundingClientRect().top - a.top);
  }

  function flash(els) {
    els.forEach(function (el) {
      el.classList.remove("gd-flash");
      void el.offsetWidth;                        // restart the animation
      el.classList.add("gd-flash");
      el.addEventListener("animationend", function () { el.classList.remove("gd-flash"); }, { once: true });
    });
  }

  function tabs(counts) {
    Object.keys(counts || {}).forEach(function (k) {
      var span = document.querySelector('[data-tc="' + k + '"]');
      if (!span) return;
      var n = String(counts[k].n);
      if (span.textContent !== n) { span.textContent = n; flash([span]); }
      span.parentNode.classList.toggle("attn", !!counts[k].attn);
    });
  }

  function update() {
    var hooks = window.gdBoardHooks;
    if (running || !hooks) return Promise.resolve(null);
    running = true;
    var idx = index(), have = {};
    Object.keys(idx).forEach(function (k) { have[k] = [idx[k].s, idx[k].f]; });
    return fetch(hooks.base + "api/board", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ b: have }),
    }).then(function (r) { return r.json(); }).then(function (d) {
      if (d.reload) { location.reload(); return null; }
      var a = anchor(), flashed = [];
      try {
        (d.blocks || []).forEach(function (node) { replaceInPlace(node, idx, flashed); });
      } catch (e) {
        location.reload();                         // the page's structure moved on: start afresh
        return null;
      }
      tabs(d.tabs);
      hooks.wire();
      hooks.visibility();
      hooks.setTab(hooks.currentTab());
      restore(a);
      flash(flashed);
      if (window.gdTime) window.gdTime.render(main);
      return d.snapshot_id;
    }).catch(function () { return null; })
      .finally(function () { running = false; });
  }

  window.gdBoard = { update: update };
})();
