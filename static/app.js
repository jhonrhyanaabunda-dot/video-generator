// --------------------------------------------------------------------------
// Helpers
// --------------------------------------------------------------------------
const $ = (id) => document.getElementById(id);
const needsPassword = document.body.dataset.needsPassword === "1";
let appPassword = "";

async function apiFetch(url, opts = {}) {
  if (needsPassword) {
    if (!appPassword) appPassword = prompt("Enter access password:") || "";
    opts.headers = { ...(opts.headers || {}), "X-App-Password": appPassword };
  }
  return fetch(url, opts);
}

// --------------------------------------------------------------------------
// Build the 6 beat input rows
// --------------------------------------------------------------------------
const beatsEl = $("beats");
for (let i = 1; i <= 6; i++) {
  const div = document.createElement("div");
  div.className = "beat";
  div.innerHTML = `
    <div class="beat-head">
      <span class="beat-num">${i}</span>
      <span class="lbl">Beat ${i}</span>
    </div>
    <input type="text" data-beat="${i}" data-kind="header"  placeholder="Header text (bold line)" />
    <input type="text" data-beat="${i}" data-kind="subtext" placeholder="Short subtext" />
  `;
  beatsEl.appendChild(div);
}

// Element refs
const renderBtn = $("render");
const previewBtn = $("preview-sel");
const barFill = $("bar-fill");
const statusEl = $("status");
const logEl = $("log");
const resultEl = $("result");
const preview = $("preview");
const download = $("download");
const selectionEl = $("selection");
const selRowsEl = $("sel-rows");

let poll = null;
let currentPlan = null;   // confirmed/overridden selection
let jobId = null;         // server job for the currently-uploaded files

// --------------------------------------------------------------------------
// Settings persistence (script + style only; never files or API key)
// --------------------------------------------------------------------------
const STORAGE_KEY = "reelgen_settings";

function saveState() {
  const data = { brand_color: $("brand_color").value,
                 transitions: $("transitions").checked, beats: [] };
  for (let i = 1; i <= 6; i++) {
    data.beats.push({
      header: document.querySelector(`input[data-beat="${i}"][data-kind="header"]`).value,
      subtext: document.querySelector(`input[data-beat="${i}"][data-kind="subtext"]`).value,
    });
  }
  try { localStorage.setItem(STORAGE_KEY, JSON.stringify(data)); } catch (e) {}
}

function loadState() {
  let data;
  try { data = JSON.parse(localStorage.getItem(STORAGE_KEY) || "{}"); }
  catch (e) { return; }
  if (data.brand_color) $("brand_color").value = data.brand_color;
  if (data.transitions != null) $("transitions").checked = data.transitions;
  (data.beats || []).forEach((b, idx) => {
    const i = idx + 1;
    const h = document.querySelector(`input[data-beat="${i}"][data-kind="header"]`);
    const s = document.querySelector(`input[data-beat="${i}"][data-kind="subtext"]`);
    if (h) h.value = b.header || "";
    if (s) s.value = b.subtext || "";
  });
}

document.addEventListener("input", (e) => {
  saveState();
  if (e.target.dataset.beat) clearSelection();
});
$("transitions").addEventListener("change", saveState);

// Changing any uploaded file invalidates the server job + previewed plan.
["source_files", "music_files", "closing_file", "logo_file", "font_file"]
  .forEach((id) => $(id).addEventListener("change", () => { jobId = null; clearSelection(); }));

// --------------------------------------------------------------------------
// Config + uploads
// --------------------------------------------------------------------------
function collectConfig() {
  const beats = [];
  for (let i = 1; i <= 6; i++) {
    beats.push({
      header: document.querySelector(`input[data-beat="${i}"][data-kind="header"]`).value,
      subtext: document.querySelector(`input[data-beat="${i}"][data-kind="subtext"]`).value,
    });
  }
  return {
    brand_color: $("brand_color").value,
    transitions: $("transitions").checked,
    api_key: $("api_key").value,
    beats,
  };
}

async function uploadIfNeeded() {
  if (jobId) return jobId;
  const srcInput = $("source_files");
  if (!srcInput.files.length) throw new Error("Please select your source videos.");

  const fd = new FormData();
  for (const f of srcInput.files) fd.append("source", f);
  for (const f of $("music_files").files) fd.append("music", f);
  if ($("closing_file").files[0]) fd.append("closing", $("closing_file").files[0]);
  if ($("logo_file").files[0]) fd.append("logo", $("logo_file").files[0]);
  if ($("font_file").files[0]) fd.append("font", $("font_file").files[0]);

  statusEl.textContent = "Uploading files…";
  const res = await apiFetch("/api/uploads", { method: "POST", body: fd });
  const data = await res.json();
  if (!data.ok) throw new Error(data.error || "Upload failed.");
  jobId = data.job_id;
  return jobId;
}

function postJSON(url, body) {
  return apiFetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
}

// --------------------------------------------------------------------------
// Preview selection (+ override)
// --------------------------------------------------------------------------
function clearSelection() {
  currentPlan = null;
  selectionEl.classList.add("hidden");
  selRowsEl.innerHTML = "";
}

previewBtn.addEventListener("click", async () => {
  resultEl.className = "result hidden";
  previewBtn.disabled = true;
  previewBtn.textContent = "Selecting…";
  try {
    const id = await uploadIfNeeded();
    const cfg = collectConfig();
    const res = await postJSON("/api/plan",
      { job_id: id, beats: cfg.beats, api_key: cfg.api_key });
    const data = await res.json();
    if (!data.ok) { showError(data.error || "Could not build selection."); return; }
    currentPlan = data.plan;
    renderSelection(data.plan, data.sources);
    statusEl.textContent = "Selection ready — override if needed, then Render.";
  } catch (e) {
    showError(e.message || String(e));
  } finally {
    previewBtn.disabled = false;
    previewBtn.textContent = "Preview Selection";
  }
});

function renderSelection(plan, sources) {
  selRowsEl.innerHTML = "";
  plan.forEach((row, i) => {
    const div = document.createElement("div");
    div.className = "sel-row";
    const opts = sources
      .map((s) => `<option value="${s}" ${s === row.file ? "selected" : ""}>${s}</option>`)
      .join("");
    div.innerHTML = `
      <span class="sel-beat">Beat ${i + 1}</span>
      <select data-idx="${i}">${opts}</select>
      <span class="sel-method" data-idx="${i}">${row.method}</span>
    `;
    selRowsEl.appendChild(div);
  });
  selectionEl.classList.remove("hidden");

  selRowsEl.querySelectorAll("select").forEach((sel) => {
    sel.addEventListener("change", () => {
      const i = +sel.dataset.idx;
      currentPlan[i] = { ...currentPlan[i], file: sel.value,
                         overridden: true, method: "manual override" };
      selRowsEl.querySelector(`.sel-method[data-idx="${i}"]`).textContent = "manual override";
    });
  });
}

// --------------------------------------------------------------------------
// Render + progress polling
// --------------------------------------------------------------------------
renderBtn.addEventListener("click", async () => {
  resultEl.className = "result hidden";
  preview.classList.add("hidden");
  preview.removeAttribute("src");
  download.classList.add("hidden");
  logEl.textContent = "";

  renderBtn.disabled = true;
  statusEl.textContent = "Preparing…";
  try {
    const id = await uploadIfNeeded();
    const cfg = collectConfig();
    cfg.job_id = id;
    if (currentPlan) cfg.plan = currentPlan;

    statusEl.textContent = "Submitting…";
    const res = await postJSON("/api/render", cfg);
    const data = await res.json();
    if (!data.ok) { showError(data.error || "Render failed to start."); renderBtn.disabled = false; return; }
    startPolling(id);
  } catch (e) {
    showError(e.message || String(e));
    renderBtn.disabled = false;
  }
});

function startPolling(id) {
  if (poll) clearInterval(poll);
  poll = setInterval(async () => {
    const res = await apiFetch("/api/progress?job=" + encodeURIComponent(id));
    const j = await res.json();

    barFill.style.width = (j.percent || 0) + "%";
    statusEl.textContent = j.message || "";
    logEl.textContent = (j.log || []).join("\n");
    logEl.scrollTop = logEl.scrollHeight;

    if (j.error) {
      clearInterval(poll); poll = null; renderBtn.disabled = false;
      showError(j.error);
    } else if (!j.running && j.result) {
      clearInterval(poll); poll = null; renderBtn.disabled = false;
      resultEl.className = "result";
      const music = j.result.music ? ` · music: ${j.result.music}` : "";
      resultEl.textContent = `✓ Reel rendered${music}`;
      const url = "/api/output?job=" + encodeURIComponent(id) + "&t=" + Date.now();
      preview.src = url; preview.classList.remove("hidden");
      download.href = url; download.setAttribute("download", "reel_output.mp4");
      download.classList.remove("hidden");
    }
  }, 800);
}

function showError(msg) {
  resultEl.className = "result err";
  resultEl.textContent = "✕ " + msg;
}

loadState();
