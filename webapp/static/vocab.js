// Long-press a word in the reader to save it to the kid's vocabulary list.
//
//   Vocab.attach({ root, bookId, getPage })
//   Vocab.bindKidSelect(selectEl)   // the reader menu's "vocabulary for" picker
//   Vocab.bindVocabLink(linkEl)     // keeps the menu's Vocabulary link on the current kid
//
// Words belong to kids. A save goes to the book's default kid; the toast shows
// the kids as chips so a word from a book read together can be given to one of
// them (or moved, if the default was wrong).
//
// root is the element holding the book text, getPage() returns the current
// global page index (or null). Both readers share this file.
//
// After a save the toast offers a child-friendly definition of the word behind a
// tap (/api/vocab/{id}/definition, generated once and cached server-side), so it
// can be read out on the spot. Long-pressing a word already on the list offers it too.
//
// The word under the finger is found with the caret-from-point APIs rather than
// by wrapping every word in a <span>: the text is laid out in CSS columns and
// re-paginated on resize, and thousands of extra nodes would make that slower
// for no gain. The press highlights the word with an overlay, never by editing
// the text, for the same reason.
//
// The readers turn pages on tap, so the click that can follow a long press is
// swallowed here (capture phase, before their handlers see it). Text selection
// and the iOS callout are turned off inside root, or the browser's own
// long-press (select + magnifier) would fight this one.
//
// Words on the kid's list (from any book) are marked wherever they appear in the text.
// That does wrap text in <mark>s, but only the few saved words, not every word.
// A MutationObserver re-marks whenever the reader swaps in a new page or chapter,
// so the readers don't need to call anything after they render.
(function () {
  const HOLD_MS = 500;
  const SLOP_PX = 10;
  const WORD_CH = /[\p{L}\p{M}\p{N}'’\-]/u;

  function caretAt(x, y) {
    if (document.caretPositionFromPoint) {
      const p = document.caretPositionFromPoint(x, y);
      return p && { node: p.offsetNode, off: p.offset };
    }
    if (document.caretRangeFromPoint) {
      const r = document.caretRangeFromPoint(x, y);
      return r && { node: r.startContainer, off: r.startOffset };
    }
    return null;
  }

  // The word around (x, y): its text node, start/end offsets and screen rect,
  // or null when the press wasn't really on a word. The caret APIs snap to the
  // nearest text even from a margin, so the word's own box must contain the
  // point.
  function wordAt(root, x, y) {
    const c = caretAt(x, y);
    if (!c || !c.node || c.node.nodeType !== Node.TEXT_NODE || !root.contains(c.node)) return null;
    const s = c.node.data;
    let off = c.off;
    if (!WORD_CH.test(s[off] || "") && WORD_CH.test(s[off - 1] || "")) off--;   // caret just past the word
    if (!WORD_CH.test(s[off] || "")) return null;
    let a = off, b = off + 1;
    while (a > 0 && WORD_CH.test(s[a - 1])) a--;
    while (b < s.length && WORD_CH.test(s[b])) b++;
    const range = document.createRange();
    range.setStart(c.node, a);
    range.setEnd(c.node, b);
    const rect = [...range.getClientRects()].find(r =>
      x >= r.left - 4 && x <= r.right + 4 && y >= r.top - 4 && y <= r.bottom + 4);
    if (!rect) return null;
    const word = s.slice(a, b).replace(/^['’\-]+|['’\-]+$/g, "");
    if (!/\p{L}/u.test(word)) return null;
    return { word, node: c.node, start: a, rect };
  }

  // The sentence the word sits in, from its paragraph-level block.
  function sentenceOf(root, node, start) {
    const block = node.parentElement.closest("p,li,blockquote,h1,h2,h3,h4,h5,h6") || root;
    const walk = document.createTreeWalker(block, NodeFilter.SHOW_TEXT);
    let full = "", at = -1;
    for (let n; (n = walk.nextNode());) {
      if (n === node) at = full.length + start;
      full += n.data;
    }
    if (at < 0) return "";
    const re = /[^.!?]*(?:[.!?]+["'”’)\]]*|$)\s*/g;
    for (let m; (m = re.exec(full)) && m[0];) {
      if (at < m.index + m[0].length) return m[0].replace(/\s+/g, " ").trim().slice(0, 400);
    }
    return full.replace(/\s+/g, " ").trim().slice(0, 400);
  }

  const css = document.createElement("style");
  css.textContent = `
    .vocab-root { -webkit-user-select:none; user-select:none; -webkit-touch-callout:none; }
    #vocabMark { position:fixed; z-index:45; pointer-events:none; border-radius:4px;
      background:rgba(240,196,90,.55); transition:opacity .6s ease .5s; }
    #vocabToast { position:fixed; left:50%; bottom:44px; transform:translateX(-50%); z-index:55;
      display:flex; align-items:center; gap:14px; width:max-content; max-width:min(560px, 92vw);
      background:rgba(43,38,34,.94); color:#fffdf8; font-family:system-ui,sans-serif;
      font-size:.9rem; padding:10px 10px 10px 16px; border-radius:16px;
      box-shadow:0 6px 20px rgba(0,0,0,.25); }
    #vocabToast[hidden] { display:none; }
    #vocabToast .txt { flex:1; min-width:0; }
    #vocabToast b { font-family:Georgia,serif; font-size:1.05rem; }
    #vocabToast i { color:#c9b896; font-size:.8rem; margin-left:4px; }
    #vocabToast .ask { color:#f0c45a; }
    #vocabToast .def { font-family:Georgia,serif; font-size:1rem; line-height:1.4; margin-top:4px; }
    #vocabToast .def:empty { display:none; }
    #vocabToast .def.wait { color:#c9b896; font-family:system-ui,sans-serif; font-size:.85rem; }
    #vocabToast .kids { display:flex; flex-wrap:wrap; gap:6px; margin-top:7px; }
    #vocabToast .kids:empty { display:none; }
    #vocabToast button { font:inherit; font-size:.85rem; color:#f0c45a; background:none; align-self:center;
      border:1px solid rgba(240,196,90,.5); border-radius:999px; padding:5px 12px; cursor:pointer; }
    #vocabToast .kids button { color:#fffdf8; border-color:rgba(255,253,248,.35); padding:4px 12px; }
    #vocabToast .kids button.on { background:#f0c45a; border-color:#f0c45a; color:#2b2622; font-weight:600; }
    #vocabToast button[hidden] { display:none; }
    mark.vocab-word { background:rgba(240,196,90,.3); color:inherit; border-radius:3px;
      box-shadow:0 1px 0 rgba(200,150,40,.55); }`;
  document.head.appendChild(css);

  const esc = s => String(s ?? "").replace(/[&<>"]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));

  // What the reader knows about this book's vocab (from /api/books/{id}/vocab):
  // the kids, the book's default kid (null = read together, ask per word), and
  // the words to highlight.
  const ctx = { bookId: null, kids: [], kidId: null, loaded: null };
  const saved = new Set();
  const kidName = id => (ctx.kids.find(k => k.id === id) || {}).name;

  function loadContext() {
    ctx.loaded = fetch(`/api/books/${ctx.bookId}/vocab`).then(r => r.ok ? r.json() : null)
      .then(d => {
        if (!d) return;
        ctx.kids = d.kids || []; ctx.kidId = d.kid_id ?? null;
        saved.clear();
        for (const w of d.words || []) saved.add(w);
        markSaved();
        fillKidSelects();
      }).catch(() => {});
    return ctx.loaded;
  }

  // ---- "vocabulary for" picker and vocab-page links in the reader menu ----
  const kidSelects = [];
  const vocabLinks = [];
  const vocabUrl = () => ctx.kidId != null ? `/vocab?kid=${ctx.kidId}` : "/vocab";
  function fillKidSelects() {
    for (const sel of kidSelects) {
      sel.innerHTML = ctx.kids.length
        ? `<option value="">Ask each time (read together)</option>` +
          ctx.kids.map(k => `<option value="${k.id}">${esc(k.name)}</option>`).join("")
        : `<option value="">Add kids on the Vocabulary page first</option>`;
      sel.disabled = !ctx.kids.length;
      sel.value = ctx.kidId == null ? "" : String(ctx.kidId);
    }
    for (const a of vocabLinks) a.href = vocabUrl();
  }
  function bindVocabLink(a) {
    if (!a) return;
    vocabLinks.push(a);
    a.href = vocabUrl();
  }
  function bindKidSelect(sel) {
    if (!sel) return;
    kidSelects.push(sel);
    fillKidSelects();
    sel.addEventListener("change", async () => {
      const kid = sel.value ? +sel.value : null;
      try {
        const r = await fetch(`/api/books/${ctx.bookId}/kid`, { method: "PUT",
          headers: { "Content-Type": "application/json" }, body: JSON.stringify({ kid_id: kid }) });
        if (window.Auth && Auth.bounced(r)) return;
        if (!r.ok) throw new Error();
      } catch (_) { fillKidSelects(); alert("Couldn’t change that — try again."); return; }
      loadContext();   // the new kid's words are now the ones to highlight
    });
  }

  // The toast says what happened, lets you say whose word it is, and offers the
  // meaning behind a tap (so the child gets a chance to guess first). Each
  // showing gets a token so a late answer can't land in a newer toast. Tapping
  // the toast (outside its buttons) reveals the meaning if one is on offer, else
  // dismisses it.
  let toast, toastT, toastTok = 0, reveal = null;
  function showToast(html, undo, ms) {
    if (!toast) {
      toast = document.createElement("div");
      toast.id = "vocabToast";
      toast.hidden = true;
      toast.innerHTML = `<div class="txt"><div class="head"></div><div class="kids"></div>` +
                        `<div class="def"></div></div><button type="button" class="undo">Undo</button>`;
      // keep taps on the toast from reaching the reader's page-turn handlers
      for (const ev of ["click", "touchstart", "touchend", "pointerdown"])
        toast.addEventListener(ev, e => e.stopPropagation());
      toast.addEventListener("click", e => {
        if (e.target.closest("button")) return;
        if (reveal) { const r = reveal; reveal = null; r(); } else toast.hidden = true;
      });
      document.body.appendChild(toast);
    }
    toast.querySelector(".head").innerHTML = html;
    toast.querySelector(".kids").innerHTML = "";
    const def = toast.querySelector(".def");
    def.textContent = ""; def.className = "def";
    reveal = null;
    const btn = toast.querySelector(".undo");
    btn.hidden = !undo;
    btn.onclick = undo ? () => { undo(); toast.hidden = true; } : null;
    toast.hidden = false;
    holdToast(ms || (undo ? 4500 : 2500));
    return ++toastTok;
  }
  function holdToast(ms) {
    clearTimeout(toastT);
    toastT = setTimeout(() => { toast.hidden = true; }, ms);
  }

  // The saved word's headline: whose list it's on, or a nudge to pick someone.
  function headline(cur) {
    const name = cur.kid_id != null ? kidName(cur.kid_id) : null;
    // the headword it's learned under, and the printed form if that differs
    const w = `<b>${esc(cur.word)}</b>` + (cur.form && cur.form !== cur.word
      ? ` <span style="opacity:.7">(${esc(cur.form)})</span>` : "");
    if (!cur.isNew) {
      const from = cur.book_id && cur.book_id !== ctx.bookId && cur.title
        ? ` (from ${esc(cur.title)})` : "";
      return name ? `${w} <span style="opacity:.7">· on ${esc(name)}’s list${from}</span>`
                  : `${w} <span style="opacity:.7">· on the list${from}</span>`;
    }
    if (name) return `Saved ${w} for ${esc(name)}`;
    return ctx.kids.length ? `Saved ${w} — <span class="ask">whose word?</span>` : `Saved ${w}`;
  }

  // Kid chips in toast `tok`: tap one to give the word to that kid. The server
  // may merge it into that kid's existing copy, so `cur.id` can change.
  function offerKids(cur, tok) {
    const box = toast.querySelector(".kids");
    const paint = () => {
      box.innerHTML = ctx.kids.map(k =>
        `<button type="button" data-kid="${k.id}" class="${k.id === cur.kid_id ? "on" : ""}">${esc(k.name)}</button>`).join("");
      toast.querySelector(".head").innerHTML = headline(cur);
    };
    box.onclick = async e => {
      const b = e.target.closest("button[data-kid]");
      if (!b || +b.dataset.kid === cur.kid_id) return;
      holdToast(9000);
      try {
        const r = await fetch(`/api/vocab/${cur.id}`, { method: "PATCH",
          headers: { "Content-Type": "application/json" }, body: JSON.stringify({ kid_id: +b.dataset.kid }) });
        if (window.Auth && Auth.bounced(r)) return;
        if (!r.ok) throw new Error();
        const row = await r.json();
        cur.id = row.id; cur.kid_id = row.kid_id;
        if (row.merged) {
          cur.isNew = false;
          cur.book_id = row.book_id; cur.title = row.title;
          toast.querySelector(".undo").hidden = true;
        }
        if (ctx.kidId != null && cur.kid_id !== ctx.kidId) loadContext();
      } catch (_) { return; }
      if (tok === toastTok) paint();
    };
    paint();
    if (ctx.kids.length && cur.kid_id == null) holdToast(10000);   // give time to choose
  }

  // Offer the word's definition in toast `tok`: fetched straight away so the
  // reveal is instant, shown only when the toast is tapped. (Fetched again at
  // the reveal if a kid change merged the word into a different row.)
  function offerDefinition(cur, tok) {
    const def = toast.querySelector(".def");
    const firstId = cur.id;
    const get = id => fetch(`/api/vocab/${id}/definition`).then(r => r.ok ? r.json() : null).catch(() => null);
    const got = get(firstId);
    def.className = "def wait"; def.textContent = "Tap to see what it means";
    reveal = async () => {
      def.textContent = "Looking it up…";
      holdToast(12000);
      const d = await (cur.id === firstId ? got : get(cur.id));
      if (tok !== toastTok || toast.hidden) return;
      if (!d || !d.definition) { def.textContent = "Couldn’t look that one up just now"; holdToast(2500); return; }
      def.className = "def";
      def.textContent = d.definition;
      if (d.part_of_speech) toast.querySelector(".head").insertAdjacentHTML("beforeend", `<i>${esc(d.part_of_speech)}</i>`);
      // long enough to read aloud: ~4s plus a beat per word
      holdToast(4000 + 350 * d.definition.split(/\s+/).length);
    };
  }

  function mark(rect) {
    const m = document.createElement("div");
    m.id = "vocabMark";
    Object.assign(m.style, { left: rect.left - 3 + "px", top: rect.top - 1 + "px",
      width: rect.width + 6 + "px", height: rect.height + 2 + "px" });
    document.getElementById("vocabMark")?.remove();
    document.body.appendChild(m);
    requestAnimationFrame(() => requestAnimationFrame(() => { m.style.opacity = "0"; }));
    setTimeout(() => m.remove(), 1400);
  }

  // ---- marking saved words in the text ----
  let markRoot = null, observer = null;

  // One regex for the whole list, longest words first so "good-humoured" wins over
  // "good". Words are stored lowercase without a possessive, so the possessive is
  // matched here and an edge can't be a word character, apostrophe or hyphen.
  function savedRe() {
    if (!saved.size) return null;
    const alts = [...saved].sort((a, b) => b.length - a.length)
      .map(w => w.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"));
    return new RegExp(`(?<![\\p{L}\\p{M}\\p{N}'’\\-])(?:${alts.join("|")})(?:['’]s)?` +
                      `(?![\\p{L}\\p{M}\\p{N}'’\\-])`, "giu");
  }

  function markSaved() {
    const root = markRoot;
    if (!root) return;
    observer.disconnect();   // our own edits mustn't re-trigger us
    for (const m of root.querySelectorAll("mark.vocab-word")) {
      const p = m.parentNode;
      p.replaceChild(document.createTextNode(m.textContent), m);
      p.normalize();
    }
    const re = savedRe();
    if (re) {
      const walk = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
      const nodes = [];
      for (let n; (n = walk.nextNode());) if (n.data.trim()) nodes.push(n);
      for (const n of nodes) {
        re.lastIndex = 0;
        let m, last = 0, frag = null;
        while ((m = re.exec(n.data))) {
          frag = frag || document.createDocumentFragment();
          frag.append(n.data.slice(last, m.index));
          const el = document.createElement("mark");
          el.className = "vocab-word";
          el.textContent = m[0];
          frag.append(el);
          last = m.index + m[0].length;
        }
        if (frag) { frag.append(n.data.slice(last)); n.replaceWith(frag); }
      }
    }
    observer.observe(root, { childList: true, subtree: true });
  }

  function watch(root) {
    markRoot = root;
    let queued = false;
    // a microtask, so marks land before the reader's next paint/paginate
    observer = new MutationObserver(() => {
      if (queued) return;
      queued = true;
      queueMicrotask(() => { queued = false; markSaved(); });
    });
    observer.observe(root, { childList: true, subtree: true });
    loadContext();
  }

  async function save(opts, hit) {
    // the word goes to the book's default kid (server-side); the toast's kid
    // chips move it if this one is someone else's
    const body = { word: hit.word, context: sentenceOf(opts.root, hit.node, hit.start),
                   page: opts.getPage ? opts.getPage() : null };
    // the server asks the text model for the word's headword ("devoured" ->
    // "devour"), which takes a couple of seconds -- say something meanwhile
    showToast(`Saving <b>${esc(hit.word)}</b>…`, null, 15000);
    let r, row;
    try {
      r = await fetch(`/api/books/${opts.bookId}/vocab`, { method: "POST",
        headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
      if (window.Auth && Auth.bounced(r)) return;   // expired session -> sign-in overlay
      if (!r.ok) throw new Error("HTTP " + r.status);
      row = await r.json();
    } catch (e) {
      showToast(navigator.onLine === false ? "Offline — couldn’t save that word"
                                           : "Couldn’t save that word");
      return;
    }
    await ctx.loaded;   // kid names for the toast
    const form = hit.word.toLowerCase().replace(/['’]s$/, "");
    const cur = { id: row.id, word: row.word, form, kid_id: row.kid_id ?? null,
                  book_id: row.book_id, title: row.title, isNew: row.new };
    const words = [row.word, ...(row.forms || [])];
    let tok;
    for (const w of words) saved.add(w);
    markSaved();
    if (!row.new) {
      tok = showToast(headline(cur));
    } else {
      tok = showToast(headline(cur), () => {
        for (const w of words) saved.delete(w);
        markSaved();
        fetch(`/api/vocab/${cur.id}`, { method: "DELETE" }).catch(() => {});
      });
    }
    offerKids(cur, tok);
    offerDefinition(cur, tok);
    holdToast(ctx.kids.length && cur.kid_id == null ? 10000 : 7000);
  }

  function attach(opts) {
    const root = opts.root;
    root.classList.add("vocab-root");
    ctx.bookId = opts.bookId;
    watch(root);
    let timer = null, sx = 0, sy = 0, fired = false, swallowUntil = 0;
    const cancel = () => { clearTimeout(timer); timer = null; };
    // a long press just ended: eat the click the browser may send after it
    const release = () => {
      cancel();
      if (fired) { fired = false; swallowUntil = Date.now() + 600; }
    };

    root.addEventListener("pointerdown", e => {
      if (!e.isPrimary || e.button > 0 || e.target.closest("figure,img")) return;
      cancel();
      sx = e.clientX; sy = e.clientY;
      timer = setTimeout(() => {
        timer = null;
        const hit = wordAt(root, sx, sy);
        if (!hit) return;
        fired = true;
        try { navigator.vibrate && navigator.vibrate(15); } catch (_) {}
        mark(hit.rect);
        save(opts, hit);
      }, HOLD_MS);
    });
    root.addEventListener("pointermove", e => {
      if (timer && Math.hypot(e.clientX - sx, e.clientY - sy) > SLOP_PX) cancel();
    });
    for (const ev of ["pointerup", "pointercancel"]) root.addEventListener(ev, release);
    root.addEventListener("pointerleave", cancel);
    // Android raises a context menu on long press; that is ours now.
    root.addEventListener("contextmenu", e => e.preventDefault());
    // the tap that ends a long press must not also turn the page
    window.addEventListener("click", e => {
      if (Date.now() < swallowUntil) {
        swallowUntil = 0;
        e.stopPropagation(); e.preventDefault();
      }
    }, true);
  }

  window.Vocab = { attach, bindKidSelect, bindVocabLink, vocabUrl };
})();
