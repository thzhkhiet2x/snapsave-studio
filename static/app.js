(() => {
  const HISTORY_KEY = "xiaoline_media_history_v1";
  const THEME_KEY = "xiaoline_media_theme_v1";
  const MAX_HISTORY = 9;

  const themeToggle = document.getElementById("theme-toggle");
  const themeColorMeta = document.querySelector('meta[name="theme-color"]');

  const form = document.getElementById("analyze-form");
  const urlInput = document.getElementById("url-input");
  const pasteBtn = document.getElementById("paste-btn");
  const clearBtn = document.getElementById("clear-btn");
  const analyzeBtn = document.getElementById("analyze-btn");
  const detectedBadge = document.getElementById("detected-badge");
  const platformPills = document.querySelectorAll("#platform-pills .pill");
  const errorBox = document.getElementById("error-box");
  const ffmpegHint = document.getElementById("ffmpeg-hint");
  const serverStatus = document.getElementById("server-status");

  const resultSection = document.getElementById("result-section");
  const resultThumb = document.getElementById("result-thumb");
  const resultDuration = document.getElementById("result-duration");
  const resultPlatform = document.getElementById("result-platform");
  const resultAuthor = document.getElementById("result-author");
  const resultTitle = document.getElementById("result-title");
  const resultSourceLink = document.getElementById("result-source-link");

  const formatsBlock = document.getElementById("formats-block");
  const formatsList = document.getElementById("formats-list");
  const imagesBlock = document.getElementById("images-block");
  const imagesCount = document.getElementById("images-count");
  const imagesGrid = document.getElementById("images-grid");
  const downloadZipBtn = document.getElementById("download-zip-btn");

  const historySection = document.getElementById("history-section");
  const historyList = document.getElementById("history-list");
  const clearHistoryBtn = document.getElementById("clear-history-btn");
  const toastEl = document.getElementById("toast");

  let currentAnalysis = null;
  let toastTimer = null;

  const PLATFORM_NAMES = {
    tiktok: "TikTok",
    douyin: "Douyin",
    facebook: "Facebook",
  };

  function showToast(message) {
    toastEl.textContent = message;
    toastEl.classList.remove("hidden");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => toastEl.classList.add("hidden"), 3200);
  }

  function showError(message) {
    errorBox.textContent = message;
    errorBox.classList.remove("hidden");
  }

  function hideError() {
    errorBox.classList.add("hidden");
    errorBox.textContent = "";
  }

  function setButtonLoading(button, isLoading, loadingText, defaultText) {
    button.disabled = isLoading;
    const label = button.querySelector(".btn-label");
    const spinner = button.querySelector(".spinner");
    if (label) label.textContent = isLoading ? loadingText : defaultText;
    if (spinner) spinner.classList.toggle("hidden", !isLoading);
  }

  function extractUrlFromText(raw) {
    if (!raw) return "";
    const m = raw.match(/https?:\/\/[^\s<>"')\]]+/i);
    return m ? m[0].replace(/[.,;!?)\\]+$/, "") : raw.trim();
  }

  function detectClientPlatform(raw) {
    const clean = extractUrlFromText(raw);
    if (!clean) return null;
    try {
      const host = new URL(clean).hostname.toLowerCase();
      if (host.includes("douyin.com") || host.includes("iesdouyin.com")) return "douyin";
      if (host.includes("tiktok.com")) return "tiktok";
      if (host.includes("facebook.com") || host.includes("fb.watch") || host.includes("fb.com")) return "facebook";
    } catch (_) {
      return null;
    }
    return null;
  }

  function updatePlatformHighlight() {
    const val = urlInput.value.trim();
    clearBtn.classList.toggle("hidden", !val);
    const platform = detectClientPlatform(val);

    platformPills.forEach((pill) => {
      pill.classList.toggle("active", pill.dataset.platform === platform);
    });

    if (platform) {
      detectedBadge.textContent = PLATFORM_NAMES[platform] || platform;
      detectedBadge.classList.remove("hidden");
    } else {
      detectedBadge.classList.add("hidden");
    }
  }

  function formatDuration(seconds) {
    if (!seconds || seconds <= 0) return "";
    const mins = Math.floor(seconds / 60);
    const secs = seconds % 60;
    return `${mins}:${String(secs).padStart(2, "0")}`;
  }

  function formatBytes(bytes) {
    if (!bytes || bytes <= 0) return "";
    const units = ["B", "KB", "MB", "GB"];
    let size = bytes;
    let idx = 0;
    while (size >= 1024 && idx < units.length - 1) {
      size /= 1024;
      idx += 1;
    }
    return `${size.toFixed(size >= 10 || idx === 0 ? 0 : 1)} ${units[idx]}`;
  }

  function proxiedThumbUrl(url) {
    if (!url) return "";
    return `/api/proxy-image?url=${encodeURIComponent(url)}`;
  }

  function triggerBlobDownload(blob, filename) {
    const blobUrl = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = blobUrl;
    a.download = filename || "download";
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(blobUrl), 10000);
  }

  function extractFilenameFromResponse(resp, fallback) {
    const xName = resp.headers.get("X-Download-Filename");
    if (xName) {
      try {
        return decodeURIComponent(xName);
      } catch (_) {
        return xName;
      }
    }
    const disp = resp.headers.get("Content-Disposition") || "";
    const utf8Match = disp.match(/filename\*=UTF-8''([^;]+)/i);
    if (utf8Match) {
      try {
        return decodeURIComponent(utf8Match[1]);
      } catch (_) {
        return fallback;
      }
    }
    const asciiMatch = disp.match(/filename="([^"]+)"/i);
    return asciiMatch ? asciiMatch[1] : fallback;
  }

  async function handleDownloadFormat(format, btn) {
    if (!currentAnalysis) return;
    setButtonLoading(btn, true, "Đang tải...", "Tải về");
    hideError();

    try {
      const resp = await fetch("/api/download", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          url: currentAnalysis.url,
          format_id: format.format_id,
          media_type: format.media_type,
        }),
      });

      if (!resp.ok) {
        const errData = await resp.json().catch(() => ({}));
        throw new Error(errData.detail || "Không thể tải tệp này.");
      }

      const blob = await resp.blob();
      const fallback = `media.${format.ext || "mp4"}`;
      const filename = extractFilenameFromResponse(resp, fallback);
      triggerBlobDownload(blob, filename);
      showToast(`Đã tải xuống: ${filename}`);
    } catch (err) {
      showError(err.message || "Lỗi khi tải tệp.");
    } finally {
      setButtonLoading(btn, false, "Đang tải...", "Tải về");
    }
  }

  async function handleDownloadZip() {
    if (!currentAnalysis || !currentAnalysis.images || !currentAnalysis.images.length) return;
    setButtonLoading(downloadZipBtn, true, "Đang nén ZIP...", "Tải tất cả (.ZIP)");
    hideError();

    try {
      const resp = await fetch("/api/download-zip", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          urls: currentAnalysis.images.map((img) => img.url),
          title: currentAnalysis.title || "album",
        }),
      });

      if (!resp.ok) {
        const errData = await resp.json().catch(() => ({}));
        throw new Error(errData.detail || "Không thể tạo tệp ZIP.");
      }

      const blob = await resp.blob();
      const filename = extractFilenameFromResponse(resp, "album.zip");
      triggerBlobDownload(blob, filename);
      showToast(`Đã tải album ZIP (${currentAnalysis.images.length} ảnh)`);
    } catch (err) {
      showError(err.message || "Lỗi khi nén ảnh.");
    } finally {
      setButtonLoading(downloadZipBtn, false, "Đang nén ZIP...", "Tải tất cả (.ZIP)");
    }
  }

  function renderAnalysis(data) {
    currentAnalysis = data;
    resultSection.classList.remove("hidden");

    resultPlatform.textContent = PLATFORM_NAMES[data.platform] || data.platform;
    resultAuthor.textContent = data.author ? `@${data.author.replace(/^@/, "")}` : "";
    resultTitle.textContent = data.title || "Nội dung mạng xã hội";
    resultSourceLink.href = data.url;

    if (data.thumbnail) {
      resultThumb.src = proxiedThumbUrl(data.thumbnail);
      resultThumb.onerror = () => {
        resultThumb.removeAttribute("src");
        resultThumb.alt = "Không tải được ảnh bìa";
      };
    } else {
      resultThumb.removeAttribute("src");
    }

    const durText = formatDuration(data.duration);
    if (durText) {
      resultDuration.textContent = durText;
      resultDuration.classList.remove("hidden");
    } else {
      resultDuration.classList.add("hidden");
    }

    // Video & Audio formats
    formatsList.innerHTML = "";
    const formats = data.formats || [];
    if (formats.length > 0) {
      formatsBlock.classList.remove("hidden");
      formats.forEach((fmt) => {
        const row = document.createElement("div");
        row.className = "format-row";

        const info = document.createElement("div");
        info.className = "format-info";

        const titleLine = document.createElement("div");
        titleLine.className = "format-title";

        const titleText = document.createElement("span");
        titleText.textContent = fmt.label;
        titleLine.appendChild(titleText);

        if (fmt.media_type === "audio") {
          const badge = document.createElement("span");
          badge.className = "tag audio";
          badge.textContent = "Âm thanh";
          titleLine.appendChild(badge);
        } else if (fmt.no_watermark) {
          const badge = document.createElement("span");
          badge.className = "tag";
          badge.textContent = "No Watermark";
          titleLine.appendChild(badge);
        }

        if (fmt.codec) {
          const codecTag = document.createElement("span");
          codecTag.className = "tag codec";
          codecTag.textContent = fmt.codec;
          titleLine.appendChild(codecTag);
        }

        const subLine = document.createElement("div");
        subLine.className = "format-sub";
        const parts = [fmt.ext ? fmt.ext.toUpperCase() : "MP4"];
        const sizeStr = formatBytes(fmt.filesize);
        if (sizeStr) parts.push(`~${sizeStr}`);
        subLine.textContent = parts.join(" • ");

        info.appendChild(titleLine);
        info.appendChild(subLine);

        const dlBtn = document.createElement("button");
        dlBtn.type = "button";
        dlBtn.className = "dl-btn";
        dlBtn.innerHTML = `<span class="btn-label">Tải về</span><span class="spinner hidden" aria-hidden="true"></span>`;
        dlBtn.addEventListener("click", () => handleDownloadFormat(fmt, dlBtn));

        row.appendChild(info);
        row.appendChild(dlBtn);
        formatsList.appendChild(row);
      });
    } else {
      formatsBlock.classList.add("hidden");
    }

    // Images / Carousel
    imagesGrid.innerHTML = "";
    const images = data.images || [];
    if (images.length > 0) {
      imagesBlock.classList.remove("hidden");
      imagesCount.textContent = `${images.length} ảnh`;
      downloadZipBtn.classList.toggle("hidden", images.length < 2);

      images.forEach((img, idx) => {
        const card = document.createElement("div");
        card.className = "image-card";

        const imgEl = document.createElement("img");
        imgEl.loading = "lazy";
        imgEl.alt = `Ảnh ${idx + 1}`;
        imgEl.src = proxiedThumbUrl(img.url);

        const footer = document.createElement("div");
        footer.className = "image-card-footer";

        const idxSpan = document.createElement("span");
        idxSpan.className = "image-index";
        idxSpan.textContent = `Ảnh #${idx + 1}`;

        const dlLink = document.createElement("a");
        dlLink.className = "mini-dl-btn";
        dlLink.textContent = "Tải ảnh";
        const photoName = `${(data.title || "photo").slice(0, 40)}_${idx + 1}`;
        dlLink.href = `/api/proxy-image?url=${encodeURIComponent(img.url)}&download=true&name=${encodeURIComponent(photoName)}`;

        footer.appendChild(idxSpan);
        footer.appendChild(dlLink);
        card.appendChild(imgEl);
        card.appendChild(footer);
        imagesGrid.appendChild(card);
      });
    } else {
      imagesBlock.classList.add("hidden");
    }

    resultSection.scrollIntoView({ behavior: "smooth", block: "nearest" });
  }

  function loadHistory() {
    try {
      const raw = localStorage.getItem(HISTORY_KEY);
      return raw ? JSON.parse(raw) : [];
    } catch (_) {
      return [];
    }
  }

  function saveToHistory(data) {
    const items = loadHistory().filter((item) => item.url !== data.url);
    items.unshift({
      url: data.url,
      platform: data.platform,
      title: data.title,
      thumbnail: data.thumbnail,
    });
    try {
      localStorage.setItem(HISTORY_KEY, JSON.stringify(items.slice(0, MAX_HISTORY)));
    } catch (_) {
      // Ignore quota errors
    }
    renderHistory();
  }

  function renderHistory() {
    const items = loadHistory();
    historyList.innerHTML = "";
    if (!items.length) {
      historySection.classList.add("hidden");
      return;
    }

    historySection.classList.remove("hidden");
    items.forEach((item) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "history-item";

      const img = document.createElement("img");
      img.alt = "";
      if (item.thumbnail) img.src = proxiedThumbUrl(item.thumbnail);

      const textWrap = document.createElement("div");
      textWrap.className = "history-text";

      const title = document.createElement("div");
      title.className = "history-title";
      title.textContent = item.title || item.url;

      const sub = document.createElement("div");
      sub.className = "history-sub";
      sub.textContent = PLATFORM_NAMES[item.platform] || item.platform;

      textWrap.appendChild(title);
      textWrap.appendChild(sub);
      btn.appendChild(img);
      btn.appendChild(textWrap);

      btn.addEventListener("click", () => {
        urlInput.value = item.url;
        updatePlatformHighlight();
        analyzeUrl(item.url);
      });

      historyList.appendChild(btn);
    });
  }

  async function analyzeUrl(url) {
    hideError();
    setButtonLoading(analyzeBtn, true, "Đang phân tích...", "Lấy link tải");

    try {
      const resp = await fetch("/api/analyze", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ url }),
      });

      const data = await resp.json().catch(() => ({}));
      if (!resp.ok) {
        throw new Error(data.detail || "Không thể phân tích đường dẫn này.");
      }

      renderAnalysis(data);
      saveToHistory(data);
    } catch (err) {
      resultSection.classList.add("hidden");
      showError(err.message || "Đã xảy ra lỗi kết nối máy chủ.");
    } finally {
      setButtonLoading(analyzeBtn, false, "Đang phân tích...", "Lấy link tải");
    }
  }

  async function checkHealth() {
    try {
      const resp = await fetch("/api/health");
      if (!resp.ok) throw new Error();
      const data = await resp.json();
      serverStatus.classList.add("online");
      serverStatus.classList.remove("offline");
      serverStatus.querySelector(".status-text").textContent = data.has_ffmpeg
        ? "Sẵn sàng (Full HD + MP3)"
        : "Sẵn sàng (Chế độ cơ bản)";
      ffmpegHint.classList.toggle("hidden", Boolean(data.has_ffmpeg));
    } catch (_) {
      serverStatus.classList.add("offline");
      serverStatus.classList.remove("online");
      serverStatus.querySelector(".status-text").textContent = "Chưa kết nối máy chủ";
    }
  }

  // Event Listeners
  urlInput.addEventListener("input", updatePlatformHighlight);

  pasteBtn.addEventListener("click", async () => {
    try {
      const text = await navigator.clipboard.readText();
      if (text) {
        urlInput.value = text.trim();
        updatePlatformHighlight();
        showToast("Đã dán đường dẫn từ bộ nhớ tạm");
      } else {
        showToast("Bộ nhớ tạm đang trống");
      }
    } catch (_) {
      urlInput.focus();
      showToast("Vui lòng nhấn ⌘V (Ctrl+V) để dán link");
    }
  });

  clearBtn.addEventListener("click", () => {
    urlInput.value = "";
    updatePlatformHighlight();
    hideError();
    urlInput.focus();
  });

  form.addEventListener("submit", (event) => {
    event.preventDefault();
    const raw = extractUrlFromText(urlInput.value);
    if (!raw) {
      showError("Vui lòng dán đường dẫn TikTok, Douyin hoặc Facebook.");
      urlInput.focus();
      return;
    }
    analyzeUrl(raw);
  });

  downloadZipBtn.addEventListener("click", handleDownloadZip);

  clearHistoryBtn.addEventListener("click", () => {
    localStorage.removeItem(HISTORY_KEY);
    renderHistory();
    showToast("Đã xóa lịch sử phân tích");
  });

  function applyTheme(theme) {
    const resolved = theme === "light" ? "light" : "dark";
    document.documentElement.setAttribute("data-theme", resolved);
    if (themeColorMeta) {
      themeColorMeta.setAttribute("content", resolved === "light" ? "#f4f6fb" : "#06080f");
    }
    try {
      localStorage.setItem(THEME_KEY, resolved);
    } catch (_) {
      // ignore storage errors
    }
  }

  function initTheme() {
    let saved = "dark";
    try {
      const stored = localStorage.getItem(THEME_KEY);
      if (stored === "light" || stored === "dark") saved = stored;
    } catch (_) {
      saved = "dark";
    }
    applyTheme(saved);
  }

  if (themeToggle) {
    themeToggle.addEventListener("click", () => {
      const current = document.documentElement.getAttribute("data-theme") || "dark";
      applyTheme(current === "dark" ? "light" : "dark");
    });
  }

  // Init
  initTheme();
  updatePlatformHighlight();
  renderHistory();
  checkHealth();
})();
