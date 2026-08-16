(function () {
  "use strict";

  // ── Telegram Mini App SDK ────────────────────────────────────────────────
  const tg = window.Telegram?.WebApp;
  if (!tg) {
    document.body.innerHTML =
      "<p style='padding:40px;text-align:center;color:var(--tg-text);'>Telegram WebApp SDK not available. Open this inside Telegram.</p>";
    return;
  }
  tg.ready();
  tg.expand();

  document.documentElement.setAttribute("data-theme", tg.colorScheme || "light");
  const userNameEl = document.getElementById("user-name");
  if (userNameEl) {
    userNameEl.textContent =
      tg.initDataUnsafe?.user?.first_name || tg.initDataUnsafe?.user?.username || "";
  }

  const INIT_DATA = tg.initData;

  // ── Simple SVG icons (monochrome, inherit currentColor) ─────────────────

  const ICONS = {
    bookmark: `<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M19 21l-7-5-7 5V5a2 2 0 0 1 2-2h10a2 2 0 0 1 2 2z"/></svg>`,
    file: `<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/></svg>`,
    download: `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>`,
    trash: `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="3 6 5 6 21 6"/><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/></svg>`,
    search: `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="11" cy="11" r="8"/><line x1="21" y1="21" x2="16.65" y2="16.65"/></svg>`,
    chevronLeft: `<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="15 18 9 12 15 6"/></svg>`,
    chevronRight: `<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="9 18 15 12 9 6"/></svg>`,
    phone: `<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M22 16.92v3a2 2 0 0 1-2.18 2 19.79 19.79 0 0 1-8.63-3.07 19.5 19.5 0 0 1-6-6 19.79 19.79 0 0 1-3.07-8.67A2 2 0 0 1 4.11 2h3a2 2 0 0 1 2 1.72 12.84 12.84 0 0 0 .7 2.81 2 2 0 0 1-.45 2.11L8.09 9.91a16 16 0 0 0 6 6l1.27-1.27a2 2 0 0 1 2.11-.45 12.84 12.84 0 0 0 2.81.7A2 2 0 0 1 22 16.92z"/></svg>`,
    spinner: `<svg class="spin-svg" width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5"><circle cx="12" cy="12" r="10" stroke-dasharray="31.4 31.4" stroke-linecap="round" opacity="0.3"/><path d="M12 2a10 10 0 0 1 10 10" stroke-linecap="round"/></svg>`,
    check: `<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 6 9 17 4 12"/></svg>`,
    plus: `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><line x1="12" y1="5" x2="12" y2="19"/><line x1="5" y1="12" x2="19" y2="12"/></svg>`,
  };

  // ── State ────────────────────────────────────────────────────────────────
  let savedState = {
    items: [],
    total: 0,
    offset: 0,
    limit: 20,
    query: "",
    requestSeq: 0,
    loading: false,
  };
  let pdfsState = { client: [], agent: [], loading: false };
  let pendingDeleteId = null;
  let pdfGenerating = {}; // savedId -> true/false

  // ── Helpers ──────────────────────────────────────────────────────────────

  async function apiFetch(path, options = {}) {
    const headers = {
      "X-Telegram-Init-Data": INIT_DATA,
      "Content-Type": "application/json",
      ...(options.headers || {}),
    };
    const res = await fetch(path, { ...options, headers });
    if (!res.ok) {
      let detail = `HTTP ${res.status}`;
      try {
        const body = await res.json();
        detail = body.detail || detail;
      } catch (_) { }
      throw new Error(detail);
    }
    return res.json();
  }

  function showToast(msg, isError) {
    const el = document.getElementById("toast");
    if (!el) return;
    el.textContent = msg;
    el.className = "show";
    if (isError) el.classList.add("toast-error");
    setTimeout(() => {
      el.classList.remove("show", "toast-error");
    }, 3000);
  }

  function showConfirmModal(msg, onConfirm) {
    const overlay = document.getElementById("modal-overlay");
    document.getElementById("modal-text").textContent = msg;
    document.getElementById("modal-actions").innerHTML =
      `<button class="btn-cancel" id="modal-cancel">Չեղարկել</button>` +
      `<button class="btn-confirm" id="modal-confirm">Հաստատել</button>`;
    overlay.classList.remove("hidden");
    document.getElementById("modal-cancel").onclick = () => overlay.classList.add("hidden");
    document.getElementById("modal-confirm").onclick = () => {
      overlay.classList.add("hidden");
      onConfirm();
    };
  }

  function escapeHtml(text) {
    if (!text) return "";
    const div = document.createElement("div");
    div.textContent = text;
    return div.innerHTML;
  }

  function formatDate(iso) {
    if (!iso) return "";
    try {
      const d = new Date(iso);
      if (isNaN(d.getTime())) return iso;
      return d.toLocaleDateString("hy-AM", {
        year: "numeric",
        month: "short",
        day: "numeric",
        hour: "2-digit",
        minute: "2-digit",
      });
    } catch (_) {
      return iso;
    }
  }

  function iconSvg(name) {
    return ICONS[name] || "";
  }

  // ── PDF download (token-bearing URL from API) ──────────────────────────

  async function downloadPdf(downloadUrl, fileName) {
    const absUrl = window.location.origin + downloadUrl;
    const tgDownload =
      window.Telegram?.WebApp?.isVersionAtLeast?.("8.0") &&
      typeof window.Telegram.WebApp.downloadFile === "function";
    if (tgDownload) {
      try {
        await window.Telegram.WebApp.downloadFile({
          url: absUrl,
          file_name: fileName || "brochure.pdf",
        });
        showToast("Download started");
      } catch (err) {
        showToast("Download error: " + err.message, true);
      }
      return;
    }
    // Fallback: openLink now works because the URL includes a signed token.
    try {
      window.Telegram?.WebApp?.openLink(absUrl, { try_instant_view: false });
    } catch (err) {
      showToast("Download error: " + err.message, true);
    }
  }

  // ── Saved Listings ───────────────────────────────────────────────────────

  async function loadSaved() {
    savedState.loading = true;
    const grid = document.getElementById("saved-grid");
    grid.innerHTML = renderSkeletonCards(3);

    savedState.requestSeq++;
    const currentSeq = savedState.requestSeq;

    const q = savedState.query ? `&q=${encodeURIComponent(savedState.query)}` : "";
    try {
      const data = await apiFetch(
        `/api/saved?offset=${savedState.offset}&limit=${savedState.limit}${q}`
      );

      // Ignore stale response
      if (currentSeq !== savedState.requestSeq) return;

      savedState.items = data.items;
      savedState.total = data.total;
      savedState.loading = false;

      renderSavedGrid();
      renderSavedPagination();
      document.getElementById("saved-empty").style.display =
        data.total === 0 ? "block" : "none";
    } catch (err) {
      if (currentSeq === savedState.requestSeq) {
        savedState.loading = false;
        grid.innerHTML =
          `<div class="empty-msg" style="display:block;">Load error: ${escapeHtml(err.message)}</div>`;
      }
    }
  }

  function renderSkeletonCards(count) {
    let html = "";
    for (let i = 0; i < count; i++) {
      html += `
        <div class="listing-card skeleton">
          <div class="skeleton-img"></div>
          <div class="card-body">
            <div class="skeleton-line w-70"></div>
            <div class="skeleton-line w-40"></div>
            <div class="skeleton-line w-50"></div>
          </div>
        </div>`;
    }
    return html;
  }

  function renderSavedGrid() {
    const grid = document.getElementById("saved-grid");
    if (savedState.items.length === 0) {
      grid.innerHTML = "";
      return;
    }
    grid.innerHTML = savedState.items
      .map(
        (item) => `
      <div class="listing-card" data-id="${item.id}">
        <div class="card-img-wrap">
          <img src="${item.image_paths?.[0] || ""}" alt="" loading="lazy"
               onerror="this.parentElement.classList.add('img-missing');this.remove()" />
        </div>
        <div class="card-body">
          <div class="card-title">${escapeHtml(item.title || "N/A")}</div>
          <div class="card-price">${escapeHtml(item.price || "N/A")}</div>
          ${item.phone
            ? `<div class="card-phone">${iconSvg("phone")} ${escapeHtml(item.phone)}</div>`
            : ""}
          ${item.full_address && item.full_address !== "N/A"
            ? `<div class="card-address">${escapeHtml(item.full_address)}</div>`
            : ""}
          ${item.note ? `<div class="card-note">${escapeHtml(item.note)}</div>` : ""}
          <div style="margin:4px 0;"><a href="https://www.list.am/item/${item.listing_id}" target="_blank" style="color:var(--tg-link-color);font-size:12px;text-decoration:none;">Դիտել List.am-ում ↗</a></div>
          <div class="card-date">${escapeHtml(item.timestamp || "")} · ${formatDate(item.saved_at)}</div>
          <div class="card-actions">
            <button class="btn-pdf" onclick="app.generatePdf(${item.id},'client')"
              ${pdfGenerating[item.id + "_client"] ? "disabled" : ""}>
              ${pdfGenerating[item.id + "_client"]
            ? iconSvg("spinner") + ' <span>Ստեղծվում է…</span>'
            : iconSvg("plus") + " Հաճախորդ"}
            </button>
            <button class="btn-pdf btn-agent" onclick="app.generatePdf(${item.id},'agent')"
              ${pdfGenerating[item.id + "_agent"] ? "disabled" : ""}>
              ${pdfGenerating[item.id + "_agent"]
            ? iconSvg("spinner") + ' <span>Ստեղծվում է…</span>'
            : iconSvg("plus") + " Գործակալ"}
            </button>
            <button class="btn-delete" onclick="app.confirmDelete(${item.id})">
              ${iconSvg("trash")}
            </button>
          </div>
        </div>
      </div>`
      )
      .join("");
  }

  function renderSavedPagination() {
    const el = document.getElementById("saved-pagination");
    const total = savedState.total;
    const limit = savedState.limit;
    const offset = savedState.offset;
    const page = Math.floor(offset / limit) + 1;
    const lastPage = Math.max(1, Math.ceil(total / limit));

    if (total <= limit) {
      el.innerHTML = "";
      return;
    }
    el.innerHTML = `
      <button id="page-prev" ${offset <= 0 ? "disabled" : ""}>
        ${iconSvg("chevronLeft")} Նախորդ
      </button>
      <span>${page} / ${lastPage}</span>
      <button id="page-next" ${offset + limit >= total ? "disabled" : ""}>
        Հաջորդ ${iconSvg("chevronRight")}
      </button>
    `;
    document.getElementById("page-prev").onclick = () => {
      savedState.offset = Math.max(0, savedState.offset - savedState.limit);
      loadSaved();
    };
    document.getElementById("page-next").onclick = () => {
      savedState.offset = Math.min(total - 1, savedState.offset + savedState.limit);
      loadSaved();
    };
  }

  // ── Issue 3: Debounced live search ──────────────────────────────────────

  function setupSearch() {
    const input = document.getElementById("search-input");
    if (!input) return;

    let debounceTimer;
    let searchSeq = 0;

    async function doSearch(query) {
      searchSeq++;
      const currentSeq = searchSeq;
      savedState.query = query.trim();
      savedState.offset = 0;

      // Show subtle loading indicator
      input.classList.add("search-loading");

      try {
        const data = await apiFetch(
          `/api/saved?offset=0&limit=${savedState.limit}${query.trim() ? "&q=" + encodeURIComponent(query.trim()) : ""}`
        );
        if (currentSeq !== searchSeq) return; // stale
        savedState.items = data.items;
        savedState.total = data.total;
        renderSavedGrid();
        renderSavedPagination();
        document.getElementById("saved-empty").style.display =
          data.total === 0 ? "block" : "none";
      } catch (err) {
        if (currentSeq === searchSeq) {
          showToast("Search error: " + err.message, true);
        }
      } finally {
        if (currentSeq === searchSeq) {
          input.classList.remove("search-loading");
        }
      }
    }

    input.addEventListener("input", function () {
      clearTimeout(debounceTimer);
      const val = this.value;
      debounceTimer = setTimeout(() => doSearch(val), 300);
    });

    // Keep enter key as fallback
    input.addEventListener("keydown", function (e) {
      if (e.key === "Enter") {
        clearTimeout(debounceTimer);
        doSearch(this.value);
      }
    });
  }

  // ── PDFs ─────────────────────────────────────────────────────────────────

  async function loadPdfs() {
    pdfsState.loading = true;
    const clientEl = document.getElementById("pdfs-client");
    const agentEl = document.getElementById("pdfs-agent");
    clientEl.innerHTML = `<div class="spinner"></div>`;
    agentEl.innerHTML = "";

    try {
      const data = await apiFetch("/api/pdfs");
      pdfsState.client = data.items.filter((p) => p.version === "client");
      pdfsState.agent = data.items.filter((p) => p.version === "agent");
      pdfsState.loading = false;

      renderPdfList(clientEl, pdfsState.client, "client");
      renderPdfList(agentEl, pdfsState.agent, "agent");

      const anyPdfs = pdfsState.client.length > 0 || pdfsState.agent.length > 0;
      document.getElementById("pdfs-empty").style.display = anyPdfs ? "none" : "block";
      document.getElementById("pdfs-client-section").style.display =
        pdfsState.client.length > 0 ? "block" : "none";
      document.getElementById("pdfs-agent-section").style.display =
        pdfsState.agent.length > 0 ? "block" : "none";
    } catch (err) {
      pdfsState.loading = false;
      clientEl.innerHTML = `<div class="empty-msg" style="display:block;">Load error: ${escapeHtml(err.message)}</div>`;
    }
  }

  function renderPdfList(container, items, version) {
    if (items.length === 0) {
      container.innerHTML =
        '<p class="pdf-empty-sub">Դատարկ</p>';
      return;
    }
    const label = version === "client" ? "Հաճախորդ" : "Գործակալ";
    container.innerHTML = items
      .map(
        (p) => `
      <div class="pdf-item">
        <div class="pdf-info">
          <div class="pdf-title">${escapeHtml(p.title || "N/A")}</div>
          <div class="pdf-meta">${iconSvg("file")} ${label} · ${escapeHtml(p.price || "N/A")} · ${formatDate(p.generated_at)}</div>
        </div>
        <button class="pdf-download" onclick="app.downloadPdf('${escapeHtml(p.download_url)}', '${escapeHtml((p.title || "brochure").replace(/'/g, "").replace(/\\/g, ""))}_${label}.pdf')">
          ${iconSvg("download")}
        </button>
      </div>`
      )
      .join("");
  }

  // ── Issue 5: PDF generation with loading states ──────────────────────────

  async function generatePdf(savedId, version) {
    const key = savedId + "_" + version;
    if (pdfGenerating[key]) return; // already in progress
    pdfGenerating[key] = true;
    renderSavedGrid(); // re-render to show spinner

    try {
      const data = await apiFetch("/api/pdfs/generate", {
        method: "POST",
        body: JSON.stringify({ saved_id: savedId, version }),
      });

      // success: show checkmark briefly, then re-render
      pdfGenerating[key] = false;
      renderSavedGrid(); // show normal buttons
      showToast("PDF պատրաստ է");

      // auto-trigger download with token-bearing URL
      if (data.pdf && data.pdf.download_url) {
        const fileName =
          (data.pdf.title || "brochure") +
          "_" +
          (version === "client" ? "Հաճախորդ" : "Գործակալ") +
          ".pdf";
        downloadPdf(data.pdf.download_url, fileName);
      }
      await loadPdfs();
    } catch (err) {
      pdfGenerating[key] = false;
      renderSavedGrid();
      showToast("Error: " + err.message, true);
    }
  }

  // ── Confirm and delete ───────────────────────────────────────────────────

  function confirmDelete(savedId) {
    pendingDeleteId = savedId;
    showConfirmModal("Ջնջե՞լ այս պահպանված հայտարարությունը:", async () => {
      try {
        await apiFetch(`/api/saved/${pendingDeleteId}`, { method: "DELETE" });
        showToast("Ջնջվեց");
        pendingDeleteId = null;
        savedState.offset = 0;
        await loadSaved();
      } catch (err) {
        showToast("Error: " + err.message, true);
      }
    });
  }

  // ── Tab switching ────────────────────────────────────────────────────────

  function switchTab(tabName) {
    document.querySelectorAll(".tab").forEach((t) =>
      t.classList.toggle("active", t.dataset.tab === tabName)
    );
    document.querySelectorAll(".tab-panel").forEach((p) =>
      p.classList.toggle("active", p.id === "tab-" + tabName)
    );
    if (tabName === "saved") loadSaved();
    if (tabName === "pdfs") loadPdfs();
  }

  // ── Init ─────────────────────────────────────────────────────────────────

  document.querySelectorAll(".tab").forEach((btn) => {
    btn.addEventListener("click", () => switchTab(btn.dataset.tab));
  });

  setupSearch();

  // Expose methods to inline onclick handlers
  window.app = { generatePdf, confirmDelete, downloadPdf };

  loadSaved();
})();
