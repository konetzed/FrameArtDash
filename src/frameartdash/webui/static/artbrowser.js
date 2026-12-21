// The Art browser (Art page) and the art sources (Settings). Uses the page's own helpers: $, api, esc,
// jsonBody, art, loadArt and folderOptions. Every text that came from a source is put in through esc().
const ArtBrowser = (() => {
  const SUBJECTS = [["", "Any"], ["landscape", "Landscapes"], ["seascape", "Seascapes"], ["impressionism", "Impressionism"],
    ["still-life", "Still life"], ["abstract", "Abstract"], ["space", "Space"]];
  const FIT_MIN = 80;  // percent of a picture shown that still counts as a good fit
  const S = { sources: [], daily: {}, daily_last: "", chosen: new Set(), subject: "", query: "", page: 1, works: [], more: false,
    busy: false, opened: false, fitOnly: false, paintings: true, folder: "", check: null };
  const ALLOW = /^([a-z0-9.-]+) is not one of this source's sites$/;
  const searchSummary = (d) => [d.query ? `"${d.query}"` : "any search",
    (SUBJECTS.find(([k]) => k === d.subject) || [, "Any"])[1].toLowerCase() + " subject",
    d.sources.length ? d.sources.map(sourceName).join(", ") : "all sources",
    d.paintings && d.subject !== "space" ? "paintings only" : ""].filter(Boolean).join(" · ");
  const sourceName = (id) => (S.sources.find((s) => s.id === id) || { name: id }).name;
  const post = (path, data) => api(path, jsonBody("POST", data));

  async function loadSources() {
    const data = await api("/api/art/sources");
    S.sources = data.sources; S.daily = data.daily; S.daily_last = data.daily_last;
    for (const id of [...S.chosen]) if (!S.sources.some((s) => s.id === id && s.enabled)) S.chosen.delete(id);
  }

  // -- the Art browser page --------------------------------------------------------------
  function frame() {
    $("browseBox").innerHTML = `<div class="box ab" style="margin-top:0">
      <form class="row" id="abForm">
        <input class="inp" id="abQuery" type="search" maxlength="100" placeholder="Search, for example waves, Monet, Dutch interior" aria-label="Search" style="flex:1;min-width:200px">
        <button class="btn primary small" type="submit">Search</button>
      </form>
      <div class="ab-label">Sources</div><div class="row" id="abSources"></div>
      <div class="ab-label">Subject</div><div class="row" id="abSubjects"></div>
      <div class="row ab-into"><label for="abFolder">Add to</label><select class="inp" id="abFolder"></select></div>
      <div class="row ab-into"><label class="check" id="abPaintingsBox"><input type="checkbox" id="abPaintings" form="none"> Paintings only</label>
        <label class="check"><input type="checkbox" id="abFitOnly" form="none"> Only works that fit the screen (${FIT_MIN}% or more shown)</label>
        <span class="msg" id="abHidden"></span></div>
      <div id="abErrors"></div>
      <div class="ab-grid" id="abGrid"></div>
      <div class="row ab-foot"><span class="msg" id="abMsg" aria-live="polite"></span><span class="spacer"></span>
        <button class="btn small" type="button" id="abMore" hidden>Load more</button></div>
      <div class="ab-daily" id="abDaily"></div>
      <div class="help-line">Works their source offers as open access or public domain (Met, Chicago and Cleveland mark each work; NASA and Commons are matched by their stated licence). Each painting keeps a credit and a link to its source: check that page before you share a picture.
        <a href="#/settings/art-sources">Manage sources</a></div>
    </div>`;
    $("abQuery").value = S.query;
    $("abForm").onsubmit = (e) => { e.preventDefault(); S.query = $("abQuery").value.trim(); search(true); };
    $("abMore").onclick = () => search(false);
    $("abPaintings").checked = S.paintings;
    $("abPaintings").onchange = () => { S.paintings = $("abPaintings").checked; search(true); };
    $("abFitOnly").checked = S.fitOnly;
    $("abFitOnly").onchange = () => { S.fitOnly = $("abFitOnly").checked; applyFit(); };
    // The shape comes from the thumbnail, so it works for every source, whatever its listing says.
    $("abGrid").addEventListener("load", (e) => { if (e.target.tagName === "IMG") measure(e.target); }, true);
    $("abFolder").onchange = async () => {
      if (!$("abFolder").selectedOptions[0]?.dataset.new) { S.folder = $("abFolder").value; return; }
      const name = prompt("Name of the new folder")?.trim().replace(/\s+/g, " ");
      if (name) {
        try {
          await api("/api/v1/folders", jsonBody("POST", { name }));
          S.folder = name;
          await loadArt();  // the folder lists on the other page follow
        } catch (e) { $("abMsg").textContent = e.message; $("abMsg").className = "msg bad"; }
      }
      chips();
    };
    $("browseBox").onclick = click;
  }

  function chips() {
    // A folder deleted elsewhere is no longer a choice.
    if (S.folder && typeof art !== "undefined" && art && !art.folders.some((f) => f.name === S.folder)) S.folder = "";
    const on = S.sources.filter((s) => s.enabled);
    $("abSources").innerHTML = `<button type="button" class="chip-btn ${S.chosen.size ? "" : "on"}" data-src="">All sources</button>` +
      on.map((s) => `<button type="button" class="chip-btn ${S.chosen.has(s.id) ? "on" : ""}" data-src="${esc(s.id)}">${esc(s.name)}</button>`).join("");
    $("abSubjects").innerHTML = SUBJECTS.map(([k, label]) =>
      `<button type="button" class="chip-btn ${S.subject === k ? "on" : ""}" data-subject="${esc(k)}">${esc(label)}</button>`).join("");
    // Pictures of space are not paintings, so the choice does not apply there.
    $("abPaintings").disabled = S.subject === "space";
    $("abPaintingsBox").title = S.subject === "space" ? "Pictures of space are not paintings" : "";
    $("abFolder").innerHTML = (typeof art !== "undefined" && art)
      ? folderOptions(S.folder) + `<option value="" data-new="1">+ New folder…</option>`
      : `<option value="">No folder</option>`;
  }

  function daily() {
    const d = S.daily, last = S.daily_last ? `Last fetched ${esc(S.daily_last)}.` : "";
    $("abDaily").innerHTML = `<div class="row">
        <label class="check"><input type="checkbox" id="dyOn" form="none" ${d.enabled ? "checked" : ""}> Fetch a new work every day into</label>
        <input class="inp" id="dyFolder" form="none" list="dyFolders" maxlength="40" value="${esc(d.folder)}" aria-label="Folder for the daily work" style="width:170px">
        <datalist id="dyFolders">${(art ? art.folders : []).map((f) => `<option value="${esc(f.name)}">`).join("")}</datalist>
        <span>keeping the newest</span>
        <input class="inp num" id="dyKeep" form="none" type="number" min="1" max="365" value="${esc(d.keep)}" aria-label="How many to keep" style="width:80px">
      </div>
      <div class="help-line">Using ${esc(searchSummary(d))}. <button class="linkish" type="button" id="dyUse">Use the current search</button>
        · <button class="linkish" type="button" id="dyNow">Fetch one now</button> ${last}
        Only works fetched this way are ever removed, and only while they are still in that folder; they go to the trash.</div>
      <div class="msg" id="dyMsg" aria-live="polite"></div>`;
    const save = async (change, note) => {
      try { S.daily = await api("/api/art/daily", jsonBody("PUT", change)); daily(); if (note) dailyMsg(note); }
      catch (e) { dailyMsg(e.message, true); }
    };
    $("dyOn").onchange = () => save({ enabled: $("dyOn").checked });
    $("dyFolder").onchange = () => save({ folder: $("dyFolder").value });
    $("dyKeep").onchange = () => save({ keep: Number($("dyKeep").value) });
    $("dyUse").onclick = () => save({ query: S.query, subject: S.subject, sources: [...S.chosen], paintings: S.paintings }, "Saved.");
    $("dyNow").onclick = async () => {
      dailyMsg("Fetching…");
      try {
        const r = await api("/api/art/daily/run", { method: "POST" });
        dailyMsg(r.added ? `Added “${r.title}”.` : "Nothing to do."); await loadSources(); daily(); loadArt();
      } catch (e) { dailyMsg(e.message, true); }
    };
  }
  const dailyMsg = (text, bad) => { const m = $("dyMsg"); if (m) { m.textContent = text; m.className = "msg" + (bad ? " bad" : ""); } };

  // How much of a picture is on the screen when it fills it, the same measure as My paintings.
  function measure(img) {
    const t = img.closest(".ab-tile");
    if (!t || !img.naturalWidth || !img.naturalHeight) return;
    const [sw, sh] = (typeof art !== "undefined" && art && art.screen) || [16, 9];
    const r = (img.naturalWidth / img.naturalHeight) / (sw / sh), p = Math.round(Math.min(r, 1 / r) * 100);
    t.dataset.fit = p;
    const badge = t.querySelector(".ab-fit");
    badge.textContent = p >= 98 ? "Fills the screen" : `${p}% shown`;
    badge.className = "ab-fit " + (p >= 90 ? "good" : p >= 60 ? "fair" : "");
    badge.hidden = false;
    applyFit();
  }

  // Hide what is known not to fit. A work whose shape is not known yet stays.
  function applyFit() {
    let hidden = 0;
    $("abGrid").querySelectorAll(".ab-tile").forEach((t) => {
      const poor = S.fitOnly && t.dataset.fit !== undefined && Number(t.dataset.fit) < FIT_MIN;
      t.hidden = poor; if (poor) hidden += 1;
    });
    $("abHidden").textContent = hidden ? `${hidden} hidden` : "";
  }

  function tile(w, i) {
    // A listing that gave no thumbnail has one made from the work itself, when the tile is on screen.
    const from = `s=${encodeURIComponent(w.source)}&` + (w.thumb ? `u=${encodeURIComponent(w.thumb)}` : `w=${encodeURIComponent(w.id)}`);
    const img = `<img loading="lazy" alt="" src="/api/art/thumb?${from}">`;
    const title = w.page ? `<a href="${esc(w.page)}" target="_blank" rel="noopener noreferrer">${esc(w.title)}</a>` : esc(w.title);
    const about = [w.artist, w.date].filter(Boolean).join(" · ");
    return `<div class="ab-tile" data-i="${i}"><div class="ab-img">${img}<span class="ab-fit" hidden></span></div>
      <div class="ab-meta"><b>${title}</b>${about ? `<small>${esc(about)}</small>` : ""}
      <small>${esc(w.source_name)}${w.rights === "unknown" ? " · rights not stated" : ""}</small>
      <button type="button" class="btn small" data-add ${w.have ? "disabled" : ""}>${w.have ? "In your paintings" : "Add"}</button></div></div>`;
  }

  function hostButton(id, text) {
    const m = ALLOW.exec(text);
    return m && S.sources.some((s) => s.id === id && !s.builtin)
      ? ` <button type="button" class="btn small" data-allow="${esc(m[1])}" data-source="${esc(id)}">Allow ${esc(m[1])}</button>` : "";
  }

  async function search(fresh) {
    if (S.busy) return;
    S.busy = true; if (fresh) { S.page = 1; S.works = []; $("abGrid").innerHTML = ""; }
    else S.page += 1;
    $("abMsg").textContent = "Searching…"; $("abMsg").className = "msg"; $("abMore").hidden = true;
    try {
      const q = new URLSearchParams({ q: S.query, subject: S.subject, sources: [...S.chosen].join(","), page: S.page });
      if (S.paintings && S.subject !== "space") q.set("paintings", "1");
      const r = await api("/api/art/search?" + q);
      const from = S.works.length;
      S.works.push(...r.works);
      $("abGrid").insertAdjacentHTML("beforeend", r.works.map((w, i) => tile(w, from + i)).join(""));
      $("abErrors").innerHTML = Object.entries(r.errors).map(([id, text]) =>
        `<div class="add-note warn">${esc(sourceName(id))}: ${esc(text)}${hostButton(id, text)}</div>`).join("");
      $("abMore").hidden = !r.more;
      applyFit();
      $("abMsg").textContent = S.works.length ? "" : r.sources.length ? "Nothing found. Try other words or another subject." : "Choose at least one source that applies to this subject.";
    } catch (e) { $("abMsg").textContent = e.message; $("abMsg").className = "msg bad"; S.page = Math.max(1, S.page - 1); }
    S.busy = false;
  }

  async function addWork(button) {
    const tileEl = button.closest(".ab-tile"), w = S.works[Number(tileEl.dataset.i)];
    button.disabled = true; button.textContent = "Adding…";
    try {
      await post("/api/art/add", { source: w.source, id: w.id, folder: S.folder });
      w.have = true; button.textContent = "In your paintings";
      $("abErrors").querySelectorAll(".add-note.bad").forEach((n) => n.remove());  // an earlier refusal is out of date
      $("abMsg").textContent = `Added “${w.title}”.`; $("abMsg").className = "msg ok";
      loadArt();
    } catch (e) {
      button.disabled = false; button.textContent = "Add";
      $("abErrors").innerHTML = `<div class="add-note bad">${esc(w.title)}: ${esc(e.message)}${hostButton(w.source, e.message)}</div>`;
      if (/folder/i.test(e.message)) await loadArt();  // brings the folder list up to date
    }
  }

  async function click(e) {
    const t = e.target.closest("button");
    if (!t) return;
    if ("add" in t.dataset) return addWork(t);
    if ("allow" in t.dataset) return allowHost(t.dataset.source, t.dataset.allow, () => search(true));
    if (S.busy && ("src" in t.dataset || "subject" in t.dataset)) return;  // wait for the search that is running
    if ("src" in t.dataset) {
      if (!t.dataset.src) S.chosen.clear(); else if (S.chosen.has(t.dataset.src)) S.chosen.delete(t.dataset.src); else S.chosen.add(t.dataset.src);
      chips(); return search(true);
    }
    if ("subject" in t.dataset) { S.subject = t.dataset.subject; chips(); return search(true); }
  }

  async function allowHost(id, host, then) {
    try { await post(`/api/art/sources/${encodeURIComponent(id)}/hosts`, { host }); await loadSources(); then && then(); }
    catch (e) { alert(e.message); }
  }

  async function open() {
    if (!S.opened) {
      S.opened = true; frame();
      try { await loadSources(); } catch (e) { $("abMsg").textContent = e.message; return; }
      chips(); daily(); search(true);
    } else { chips(); }
  }

  // -- Settings > Art sources ------------------------------------------------------------
  function sourceRow(s) {
    const own = !s.builtin;
    return `<div class="src-row" data-id="${esc(s.id)}">
      <label class="switch"><input type="checkbox" data-on ${s.enabled ? "checked" : ""}> <span><b>${esc(s.name)}</b>
        <small>${own ? esc(s.url) : esc(s.hosts.join(", "))}</small></span></label>
      ${own ? `<label class="check"><input type="checkbox" data-unknown ${s.unknown_ok ? "checked" : ""}> Include works with no rights statement</label>
        <small class="src-hosts" title="${esc(s.hosts.join(", "))}">${s.hosts.length} ${s.hosts.length === 1 ? "site" : "sites"}: ${esc(s.hosts.join(", "))}</small>
        <button type="button" class="btn small danger" data-remove>Remove</button>` : ""}
    </div>`;
  }

  function checkHtml(c) {
    const r = c.rights, known = r.open + r.closed;
    return `<div class="add-note ok"><b>${esc(c.kind === "collection" ? "Collection" : "Manifest")}: ${esc(c.name)}</b>
      <div>${esc(c.count)} works listed${known ? `: ${esc(r.open)} marked public domain or CC0, ${esc(r.closed)} with another licence` : ""}${r.unknown ? `, ${esc(r.unknown)} with no rights statement yet` : ""}.
      The rights of each work are checked when you add it.</div>
      <div>The app will contact: ${c.hosts.map((h) => `<code>${esc(h)}</code>`).join(", ")}</div>
      <label class="check" style="margin-top:8px"><input type="checkbox" id="srcUnknown" form="none"> Include works with no rights statement</label>
      <div class="row" style="margin-top:10px"><button type="button" class="btn primary small" id="srcSave">Add source</button>
        <button type="button" class="btn small ghost" id="srcCancel">Cancel</button></div></div>`;
  }

  function sourcesPanel() {
    const box = $("artSources");
    if (!box) return;
    const builtin = S.sources.filter((s) => s.builtin), own = S.sources.filter((s) => !s.builtin);
    box.innerHTML = `<section style="margin-top:0"><h2>Built-in sources</h2><div class="box">
        <p>Open-access collections the Art browser can search. Switch off the ones you do not want.</p>
        ${builtin.map(sourceRow).join("")}</div></section>
      <section><h2>Your own sources (IIIF)</h2><div class="box">
        <p>Many museums and libraries publish their pictures as IIIF. Paste the address of a collection or a single manifest
          (it usually ends in <code>.json</code>). Only public https sites are allowed, never an address on your own network.</p>
        ${own.length ? own.map(sourceRow).join("") : `<div class="help-line">None yet.</div>`}
        <h3 style="margin-top:18px">Add a source</h3>
        <div class="row"><input class="inp" id="srcName" form="none" maxlength="60" placeholder="Name (optional)" aria-label="Name" style="width:200px">
          <input class="inp" id="srcUrl" form="none" maxlength="1000" placeholder="https://iiif.example.org/collection.json" aria-label="IIIF address" style="flex:1;min-width:240px">
          <button type="button" class="btn small" id="srcCheck">Check</button></div>
        <div id="srcResult" aria-live="polite"></div></div></section>`;
    box.onchange = sourceChange; box.onclick = sourceClick;
  }

  async function sourceChange(e) {
    const row = e.target.closest(".src-row");
    if (!row) return;
    const change = "on" in e.target.dataset ? { enabled: e.target.checked } : "unknown" in e.target.dataset ? { unknown_ok: e.target.checked } : null;
    if (!change) return;
    try { await api(`/api/art/sources/${encodeURIComponent(row.dataset.id)}`, jsonBody("PUT", change)); await loadSources(); if (S.opened) chips(); }
    catch (err) { alert(err.message); await refreshSources(); }
  }

  async function sourceClick(e) {
    const t = e.target.closest("button");
    if (!t) return;
    const result = $("srcResult");
    if (t.id === "srcCheck") {
      result.innerHTML = `<div class="help-line">Looking…</div>`; S.check = null;
      try { S.check = await post("/api/art/sources/check", { url: $("srcUrl").value.trim() }); result.innerHTML = checkHtml(S.check); }
      catch (err) { result.innerHTML = `<div class="add-note bad">${esc(err.message)}</div>`; }
    } else if (t.id === "srcCancel") { S.check = null; result.innerHTML = ""; }
    else if (t.id === "srcSave" && S.check) {
      t.disabled = true;
      try {
        await post("/api/art/sources", { name: $("srcName").value.trim() || S.check.name, url: S.check.url, hosts: S.check.hosts, unknown_ok: $("srcUnknown").checked });
        S.check = null; await refreshSources();
      } catch (err) { t.disabled = false; result.insertAdjacentHTML("beforeend", `<div class="add-note bad">${esc(err.message)}</div>`); }
    } else if ("remove" in t.dataset) {
      const row = t.closest(".src-row");
      if (!confirm("Remove this source? Paintings you added from it stay.")) return;
      try { await api(`/api/art/sources/${encodeURIComponent(row.dataset.id)}`, { method: "DELETE" }); await refreshSources(); }
      catch (err) { alert(err.message); }
    }
  }

  async function refreshSources() {
    try { await loadSources(); } catch (e) { if ($("artSources")) $("artSources").textContent = e.message; return; }
    sourcesPanel(); if (S.opened) chips();
  }

  // The folder list follows the paintings page, which may load after this one opens.
  const refreshFolders = () => { if (S.opened && $("abFolder")) chips(); };

  return { open, refreshSources, refreshFolders };
})();
