import { hydrateIcons, iconSvg } from "/icons.js";

const state = {
  media: null,
  activeTab: "video", // "video" | "audio"
  videoOptions: [],
  audioOptions: [],
  selectedVideoKey: null,
  selectedAudioKey: null,
  selectedFormat: null,
  previewRestricted: false,
  duration: 0,
  trimStart: 0,
  trimEnd: 0,
  playlistSelected: new Set(),
  activeTaskId: null,
  ws: null,
  pollTimer: null,
  taskFinished: false,
  isDownloading: false,
};

const els = {
  ambientImg: document.getElementById("ambientImg"),
  analyzeForm: document.getElementById("analyzeForm"),
  urlInput: document.getElementById("urlInput"),
  pasteBtn: document.getElementById("pasteBtn"),
  pasteTooltip: document.getElementById("pasteTooltip"),
  analyzeBtn: document.getElementById("analyzeBtn"),
  analyzeBtnIcon: document.getElementById("analyzeBtnIcon"),
  analyzeBtnLabel: document.getElementById("analyzeBtnLabel"),
  analyzeError: document.getElementById("analyzeError"),
  analyzeErrorText: document.getElementById("analyzeErrorText"),

  skeletonView: document.getElementById("skeletonView"),
  singleView: document.getElementById("singleView"),
  playlistView: document.getElementById("playlistView"),

  singlePlatformBadge: document.getElementById("singlePlatformBadge"),
  singleCacheBadge: document.getElementById("singleCacheBadge"),
  singleDurationText: document.getElementById("singleDurationText"),
  previewVideo: document.getElementById("previewVideo"),
  previewFallbackImg: document.getElementById("previewFallbackImg"),
  previewLoadingOverlay: document.getElementById("previewLoadingOverlay"),
  previewRestrictedBadge: document.getElementById("previewRestrictedBadge"),
  singleTitle: document.getElementById("singleTitle"),
  singleUploaderText: document.getElementById("singleUploaderText"),

  trimmerCard: document.getElementById("trimmerCard"),
  trimLengthPill: document.getElementById("trimLengthPill"),
  trimResetBtn: document.getElementById("trimResetBtn"),
  trimTrackWrapper: document.getElementById("trimTrackWrapper"),
  trimDimLeft: document.getElementById("trimDimLeft"),
  trimActiveRange: document.getElementById("trimActiveRange"),
  trimDimRight: document.getElementById("trimDimRight"),
  trimHandleStart: document.getElementById("trimHandleStart"),
  trimHandleEnd: document.getElementById("trimHandleEnd"),
  trimStartInput: document.getElementById("trimStartInput"),
  trimEndInput: document.getElementById("trimEndInput"),
  trimValidationMsg: document.getElementById("trimValidationMsg"),

  tabVideoBtn: document.getElementById("tabVideoBtn"),
  tabAudioBtn: document.getElementById("tabAudioBtn"),
  formatsList: document.getElementById("formatsList"),
  downloadPulseRing: document.getElementById("downloadPulseRing"),
  downloadBtnIcon: document.getElementById("downloadBtnIcon"),
  downloadSingleBtn: document.getElementById("downloadSingleBtn"),
  downloadSingleBtnLabel: document.getElementById("downloadSingleBtnLabel"),

  playlistThumb: document.getElementById("playlistThumb"),
  playlistPlatformBadge: document.getElementById("playlistPlatformBadge"),
  playlistCountBadge: document.getElementById("playlistCountBadge"),
  playlistTitle: document.getElementById("playlistTitle"),
  playlistUploader: document.getElementById("playlistUploader"),
  playlistSelectedPill: document.getElementById("playlistSelectedPill"),
  playlistToggleAllBtn: document.getElementById("playlistToggleAllBtn"),
  playlistToggleAllLabel: document.getElementById("playlistToggleAllLabel"),
  playlistItems: document.getElementById("playlistItems"),
  batchMp4Btn: document.getElementById("batchMp4Btn"),
  batchMp3Btn: document.getElementById("batchMp3Btn"),

  progressDock: document.getElementById("progressDock"),
  progressStatusIcon: document.getElementById("progressStatusIcon"),
  progressMessage: document.getElementById("progressMessage"),
  progressPercentText: document.getElementById("progressPercentText"),
  progressSpeedText: document.getElementById("progressSpeedText"),
  progressEtaText: document.getElementById("progressEtaText"),
  progressBatchCount: document.getElementById("progressBatchCount"),
  progressBarFill: document.getElementById("progressBarFill"),
  progressCloseBtn: document.getElementById("progressCloseBtn"),
  progressFailedBox: document.getElementById("progressFailedBox"),

  hiddenDownloadLink: document.getElementById("hiddenDownloadLink"),
};

let tooltipTimer = null;
const prefersReducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)").matches;

function escapeHtml(str) {
  return String(str || "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function formatSeconds(sec) {
  const total = Math.max(0, Math.round(Number(sec) || 0));
  const hrs = Math.floor(total / 3600);
  const mins = Math.floor((total % 3600) / 60);
  const secs = total % 60;
  if (hrs > 0) {
    return `${String(hrs).padStart(2, "0")}:${String(mins).padStart(2, "0")}:${String(secs).padStart(2, "0")}`;
  }
  return `${String(mins).padStart(2, "0")}:${String(secs).padStart(2, "0")}`;
}

function parseTimestamp(str) {
  const trimmed = String(str || "").trim();
  if (!/^\d{1,2}(:\d{2}){1,2}$/.test(trimmed)) {
    return null;
  }
  const parts = trimmed.split(":").map((n) => parseInt(n, 10));
  if (parts.some((n) => Number.isNaN(n) || n < 0)) {
    return null;
  }
  if (parts.length === 2) {
    const [m, s] = parts;
    if (s >= 60) return null;
    return m * 60 + s;
  }
  if (parts.length === 3) {
    const [h, m, s] = parts;
    if (m >= 60 || s >= 60) return null;
    return h * 3600 + m * 60 + s;
  }
  return null;
}

function platformBadgeHtml(platform) {
  const lower = (platform || "").toLowerCase();
  if (lower === "youtube") {
    return `${iconSvg("youtube", "w-3.5 h-3.5 text-rose-400")}<span>YouTube</span>`;
  }
  if (lower === "instagram") {
    return `${iconSvg("instagram", "w-3.5 h-3.5 text-fuchsia-400")}<span>Instagram</span>`;
  }
  return `${iconSvg("globe", "w-3.5 h-3.5 text-cyan-400")}<span>${escapeHtml(platform || "Facebook")}</span>`;
}

function updateAmbientGlow(thumbnailUrl) {
  if (!thumbnailUrl) {
    els.ambientImg.classList.remove("is-active");
    return;
  }
  els.ambientImg.classList.remove("is-active");
  const img = new Image();
  img.onload = () => {
    els.ambientImg.src = thumbnailUrl;
    requestAnimationFrame(() => {
      els.ambientImg.classList.add("is-active");
    });
  };
  img.onerror = () => {
    els.ambientImg.classList.remove("is-active");
  };
  img.src = thumbnailUrl;
}

function showAnalyzeError(message) {
  if (!message) {
    els.analyzeError.classList.add("hidden");
    els.analyzeErrorText.textContent = "";
    return;
  }
  els.analyzeErrorText.textContent = message;
  els.analyzeError.classList.remove("hidden");
}

function setAnalyzing(loading) {
  els.analyzeBtn.disabled = loading;
  if (loading) {
    els.analyzeBtnIcon.innerHTML = iconSvg("loader", "w-4 h-4 icon-spin");
    els.analyzeBtnLabel.textContent = "Analyzing...";
    els.singleView.classList.add("hidden");
    els.playlistView.classList.add("hidden");
    els.skeletonView.classList.remove("hidden");
  } else {
    els.analyzeBtnIcon.innerHTML = iconSvg("search", "w-4 h-4");
    els.analyzeBtnLabel.textContent = "Analyze Link";
    els.skeletonView.classList.add("hidden");
  }
}

function showPasteTooltip() {
  els.pasteTooltip.classList.remove("hidden");
  clearTimeout(tooltipTimer);
  tooltipTimer = setTimeout(() => {
    els.pasteTooltip.classList.add("hidden");
  }, 3500);
}

async function handlePasteClick() {
  if (navigator.clipboard && typeof navigator.clipboard.readText === "function") {
    try {
      const text = await navigator.clipboard.readText();
      if (text && text.trim()) {
        els.urlInput.value = text.trim();
        els.urlInput.focus();
        showAnalyzeError("");
        return;
      }
    } catch {
      // Blocked on non-HTTPS LAN IPs or denied permission
    }
  }
  els.urlInput.focus();
  els.urlInput.select();
  showPasteTooltip();
}

function activatePreviewFallback(thumbnailUrl) {
  state.previewRestricted = true;
  els.previewLoadingOverlay?.classList.add("hidden");
  els.previewVideo.pause();
  els.previewVideo.removeAttribute("src");
  els.previewVideo.classList.add("hidden");
  if (thumbnailUrl) {
    els.previewFallbackImg.src = thumbnailUrl;
    els.previewFallbackImg.classList.remove("hidden");
  }
  els.previewRestrictedBadge.classList.remove("hidden");
}

function setupPreviewMedia(data) {
  state.previewRestricted = false;
  const thumb = data.thumbnail_url || data.thumbnail || "";
  els.previewRestrictedBadge.classList.add("hidden");
  els.previewFallbackImg.classList.add("hidden");
  els.previewVideo.classList.remove("hidden");
  els.previewVideo.poster = thumb;

  if (!data.preview_url) {
    activatePreviewFallback(thumb);
    return;
  }

  const showBuffering = () => {
    if (!state.previewRestricted) {
      els.previewLoadingOverlay?.classList.remove("hidden");
    }
  };
  const hideBuffering = () => {
    els.previewLoadingOverlay?.classList.add("hidden");
  };

  els.previewVideo.onloadstart = showBuffering;
  els.previewVideo.onwaiting = showBuffering;
  els.previewVideo.onloadedmetadata = hideBuffering;
  els.previewVideo.oncanplay = hideBuffering;
  els.previewVideo.onplaying = hideBuffering;
  els.previewVideo.onerror = () => {
    hideBuffering();
    activatePreviewFallback(thumb);
  };

  showBuffering();
  els.previewVideo.src = data.preview_url;
  els.previewVideo.load();
}

function formatBytesLabel(bytes, fallback = "Size varies") {
  const num = Number(bytes) || 0;
  if (num <= 0) return fallback;
  const kb = num / 1024;
  const mb = kb / 1024;
  if (mb >= 1024) {
    return `~${(mb / 1024).toFixed(2)} GB`;
  }
  if (mb >= 1) {
    return `~${mb.toFixed(1)} MB`;
  }
  return `~${Math.max(1, Math.round(kb))} KB`;
}

function getTrimState() {
  const dur = state.duration;
  if (dur <= 1) {
    return { isTrimmed: false, clipSec: Math.round(dur), ratio: 1 };
  }
  const isTrimmed = state.trimStart > 0.5 || state.trimEnd < dur - 0.5;
  const clipSec = Math.max(1, Math.round(state.trimEnd - state.trimStart));
  const ratio = Math.max(0.01, (state.trimEnd - state.trimStart) / dur);
  return { isTrimmed, clipSec, ratio };
}

function updateDynamicFileSizes() {
  const { ratio } = getTrimState();
  els.formatsList.querySelectorAll("[data-base-bytes]").forEach((card) => {
    const baseBytes = Number(card.dataset.baseBytes) || 0;
    const fallback = card.dataset.fallbackSize || "Size varies";
    const badge = card.querySelector("[data-size-badge]");
    if (!badge) return;
    if (baseBytes > 0) {
      const estBytes = Math.round(baseBytes * ratio);
      badge.textContent = formatBytesLabel(estBytes, fallback);
    } else {
      badge.textContent = fallback;
    }
  });
  updateSingleDownloadButtonLabel();
}

function syncTrimmerUI(scrubTarget = null) {
  const dur = state.duration;
  if (dur <= 0) return;

  const startPct = Math.max(0, Math.min(100, (state.trimStart / dur) * 100));
  const endPct = Math.max(0, Math.min(100, (state.trimEnd / dur) * 100));

  els.trimDimLeft.style.width = `${startPct}%`;
  els.trimActiveRange.style.left = `${startPct}%`;
  els.trimActiveRange.style.width = `${Math.max(0, endPct - startPct)}%`;
  els.trimDimRight.style.width = `${Math.max(0, 100 - endPct)}%`;

  els.trimHandleStart.style.left = `${startPct}%`;
  els.trimHandleEnd.style.left = `${endPct}%`;
  els.trimHandleStart.setAttribute("aria-valuenow", String(Math.round(startPct)));
  els.trimHandleEnd.setAttribute("aria-valuenow", String(Math.round(endPct)));

  if (document.activeElement !== els.trimStartInput) {
    els.trimStartInput.value = formatSeconds(state.trimStart);
  }
  if (document.activeElement !== els.trimEndInput) {
    els.trimEndInput.value = formatSeconds(state.trimEnd);
  }

  const { isTrimmed, clipSec } = getTrimState();
  els.trimLengthPill.textContent = isTrimmed
    ? `Clip: ${formatSeconds(clipSec)}`
    : "Full length";

  if (scrubTarget !== null && !state.previewRestricted && els.previewVideo.readyState >= 1) {
    try {
      els.previewVideo.currentTime = scrubTarget;
    } catch {
      // Ignore seek error while metadata buffers
    }
  }
  updateDynamicFileSizes();
}

function initTrimmer(duration) {
  state.duration = Math.max(0, Number(duration) || 0);
  state.trimStart = 0;
  state.trimEnd = state.duration;
  els.trimValidationMsg.classList.add("hidden");

  if (state.duration <= 1) {
    els.trimmerCard.classList.add("hidden");
    return;
  }
  els.trimmerCard.classList.remove("hidden");
  syncTrimmerUI();
}

function bindTrimmerEvents() {
  let activeHandle = null;

  const updateFromClientX = (clientX) => {
    if (!activeHandle || state.duration <= 1) return;
    const rect = els.trimTrackWrapper.getBoundingClientRect();
    if (rect.width <= 0) return;

    const ratio = Math.max(0, Math.min(1, (clientX - rect.left) / rect.width));
    const sec = Math.round(ratio * state.duration);
    const minGap = Math.min(1, state.duration);

    if (activeHandle === "start") {
      state.trimStart = Math.max(0, Math.min(sec, state.trimEnd - minGap));
      syncTrimmerUI(state.trimStart);
    } else {
      state.trimEnd = Math.min(state.duration, Math.max(sec, state.trimStart + minGap));
      syncTrimmerUI(state.trimEnd);
    }
  };

  const attachHandle = (handleEl, which) => {
    handleEl.addEventListener("pointerdown", (e) => {
      e.preventDefault();
      activeHandle = which;
      handleEl.classList.add("is-dragging");
      handleEl.setPointerCapture(e.pointerId);
      updateFromClientX(e.clientX);
    });

    handleEl.addEventListener("pointermove", (e) => {
      if (activeHandle !== which) return;
      updateFromClientX(e.clientX);
    });

    const stopDrag = (e) => {
      if (activeHandle !== which) return;
      activeHandle = null;
      handleEl.classList.remove("is-dragging");
      if (handleEl.hasPointerCapture(e.pointerId)) {
        handleEl.releasePointerCapture(e.pointerId);
      }
    };

    handleEl.addEventListener("pointerup", stopDrag);
    handleEl.addEventListener("pointercancel", stopDrag);

    handleEl.addEventListener("keydown", (e) => {
      if (state.duration <= 1) return;
      const step = e.shiftKey ? 10 : 1;
      if (e.key === "ArrowLeft" || e.key === "ArrowDown") {
        e.preventDefault();
        if (which === "start") {
          state.trimStart = Math.max(0, state.trimStart - step);
          syncTrimmerUI(state.trimStart);
        } else {
          state.trimEnd = Math.max(state.trimStart + 1, state.trimEnd - step);
          syncTrimmerUI(state.trimEnd);
        }
      } else if (e.key === "ArrowRight" || e.key === "ArrowUp") {
        e.preventDefault();
        if (which === "start") {
          state.trimStart = Math.min(state.trimEnd - 1, state.trimStart + step);
          syncTrimmerUI(state.trimStart);
        } else {
          state.trimEnd = Math.min(state.duration, state.trimEnd + step);
          syncTrimmerUI(state.trimEnd);
        }
      }
    });
  };

  attachHandle(els.trimHandleStart, "start");
  attachHandle(els.trimHandleEnd, "end");

  const validateAndApplyInputs = (changed) => {
    if (state.duration <= 1) return;
    const s = parseTimestamp(els.trimStartInput.value);
    const e = parseTimestamp(els.trimEndInput.value);

    if (s === null || e === null) {
      els.trimValidationMsg.textContent = "Use MM:SS or HH:MM:SS format (example: 01:25).";
      els.trimValidationMsg.classList.remove("hidden");
      return;
    }

    if (s < 0 || e > Math.ceil(state.duration) || s >= e) {
      els.trimValidationMsg.textContent = `Timestamps must stay within 00:00 to ${formatSeconds(state.duration)} with Start < End.`;
      els.trimValidationMsg.classList.remove("hidden");
      return;
    }

    els.trimValidationMsg.classList.add("hidden");
    state.trimStart = Math.min(s, state.duration - 1);
    state.trimEnd = Math.min(e, state.duration);
    syncTrimmerUI(changed === "start" ? state.trimStart : state.trimEnd);
  };

  els.trimStartInput.addEventListener("change", () => validateAndApplyInputs("start"));
  els.trimEndInput.addEventListener("change", () => validateAndApplyInputs("end"));

  els.trimResetBtn.addEventListener("click", () => {
    state.trimStart = 0;
    state.trimEnd = state.duration;
    els.trimValidationMsg.classList.add("hidden");
    els.trimStartInput.value = formatSeconds(0);
    els.trimEndInput.value = formatSeconds(state.duration);
    syncTrimmerUI(0);
  });
}

function updateSingleDownloadButtonLabel() {
  const fmt = state.selectedFormat;
  if (!fmt) {
    els.downloadSingleBtnLabel.textContent = "Download Selected";
    return;
  }
  const { isTrimmed, clipSec, ratio } = getTrimState();
  const baseBytes = Number(fmt.baseSizeBytes) || 0;
  const estLabel = baseBytes > 0
    ? formatBytesLabel(Math.round(baseBytes * ratio), fmt.fallbackSizeLabel)
    : fmt.fallbackSizeLabel;
  const sizePart = estLabel ? ` • ${estLabel}` : "";
  const clipPart = isTrimmed ? ` (${formatSeconds(clipSec)})` : "";

  if (fmt.mode === "audio") {
    const typeLabel = fmt.audio_bitrate === "native_m4a" ? "M4A" : `MP3 (${fmt.audio_bitrate} kbps)`;
    els.downloadSingleBtnLabel.textContent = `Download ${typeLabel}${sizePart}${clipPart}`;
  } else {
    const resLabel = isTrimmed ? "MP4" : `${fmt.resolution} MP4`;
    els.downloadSingleBtnLabel.textContent = `Download ${resLabel}${sizePart}${clipPart}`;
  }
}

function buildFormatOptions(data) {
  const vList = (data.video_formats || data.formats || []).map((fmt) => ({
    key: `video:${fmt.format_id}`,
    mode: "video",
    format_id: fmt.format_id,
    acodec: fmt.acodec,
    resolution: fmt.resolution,
    quality_label: fmt.quality_label || fmt.resolution,
    fps: fmt.fps,
    codec: fmt.codec,
    baseSizeBytes: Number(fmt.filesize_bytes) || 0,
    fallbackSizeLabel: fmt.filesize_label || "Size varies",
    recommended: Boolean(fmt.recommended),
  }));

  const rawAudio = data.audio_formats || [
    {
      id: "320",
      audio_bitrate: "320",
      label: "Studio Master MP3",
      sublabel: "320 kbps • Embedded ID3 cover art",
      codec: "MP3",
      bitrate: "320 kbps",
      filesize_bytes: 0,
      filesize_label: "320 kbps",
      recommended: false,
    },
    {
      id: "192",
      audio_bitrate: "192",
      label: "High Quality MP3",
      sublabel: "192 kbps • Embedded ID3 cover art",
      codec: "MP3",
      bitrate: "192 kbps",
      filesize_bytes: 0,
      filesize_label: "192 kbps",
      recommended: true,
    },
    {
      id: "128",
      audio_bitrate: "128",
      label: "Standard MP3",
      sublabel: "128 kbps • Embedded ID3 cover art",
      codec: "MP3",
      bitrate: "128 kbps",
      filesize_bytes: 0,
      filesize_label: "128 kbps",
      recommended: false,
    },
    {
      id: "native_m4a",
      audio_bitrate: "native_m4a",
      label: "Original M4A",
      sublabel: "Direct AAC stream • Instant, zero re-encoding",
      codec: "M4A",
      bitrate: "Direct AAC",
      filesize_bytes: 0,
      filesize_label: "Direct AAC",
      recommended: false,
    },
  ];

  const aList = rawAudio.map((a) => ({
    key: `audio:${a.audio_bitrate || a.id}`,
    mode: "audio",
    format_id: null,
    acodec: null,
    audio_bitrate: a.audio_bitrate || a.id,
    label: a.label,
    sublabel: a.sublabel,
    codec: a.codec,
    bitrate: a.bitrate,
    baseSizeBytes: Number(a.filesize_bytes) || 0,
    fallbackSizeLabel: a.filesize_label || a.bitrate,
    recommended: Boolean(a.recommended),
  }));

  state.videoOptions = vList;
  state.audioOptions = aList;

  const defVideo = vList.find((v) => v.recommended) || vList[0] || null;
  const defAudio = aList.find((a) => a.recommended) || aList[0] || null;
  state.selectedVideoKey = defVideo ? defVideo.key : null;
  state.selectedAudioKey = defAudio ? defAudio.key : null;
  state.activeTab = vList.length > 0 ? "video" : "audio";
}

function updateTabButtonsUI() {
  const isVideo = state.activeTab === "video";
  els.tabVideoBtn.classList.toggle("is-active", isVideo);
  els.tabVideoBtn.setAttribute("aria-selected", String(isVideo));
  els.tabAudioBtn.classList.toggle("is-active", !isVideo);
  els.tabAudioBtn.setAttribute("aria-selected", String(!isVideo));
}

function renderActiveTabFormats() {
  updateTabButtonsUI();
  els.formatsList.innerHTML = "";

  const isVideo = state.activeTab === "video";
  const options = isVideo ? state.videoOptions : state.audioOptions;
  const activeKey = isVideo ? state.selectedVideoKey : state.selectedAudioKey;

  const selectedOpt = options.find((o) => o.key === activeKey) || options[0] || null;
  state.selectedFormat = selectedOpt;

  if (options.length === 0) {
    els.formatsList.innerHTML =
      `<div class="empty-formats">No downloadable video formats found. Switch to Audio Only tab.</div>`;
    updateSingleDownloadButtonLabel();
    return;
  }

  options.forEach((opt) => {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.setAttribute("role", "radio");
    btn.dataset.formatKey = opt.key;
    btn.dataset.baseBytes = String(opt.baseSizeBytes || 0);
    btn.dataset.fallbackSize = opt.fallbackSizeLabel || "Size varies";
    const isSelected = selectedOpt && selectedOpt.key === opt.key;
    btn.setAttribute("aria-checked", String(isSelected));
    btn.className = `format-card w-full px-3.5 py-3 flex items-center justify-between gap-3 text-left ${isSelected ? "is-selected" : ""}`;

    if (opt.mode === "audio") {
      btn.innerHTML = `
        <div class="flex items-center gap-3 min-w-0">
          <span class="fmt-audio-tile">
            ${iconSvg("music", "w-4 h-4")}
          </span>
          <div class="min-w-0">
            <div class="flex items-center gap-2 flex-wrap">
              <span class="fmt-title text-sm leading-snug">
                ${escapeHtml(opt.label)}
              </span>
              <span class="font-mono-tabular fmt-badge-codec">
                ${escapeHtml(opt.bitrate)}
              </span>
              ${opt.recommended
          ? `<span class="fmt-badge-rec">Recommended</span>`
          : ""
        }
            </div>
            <div class="fmt-sub mt-0.5 truncate">
              ${escapeHtml(opt.sublabel)}
            </div>
          </div>
        </div>
        <span data-size-badge class="font-mono-tabular fmt-size text-xs shrink-0">
          ${escapeHtml(opt.fallbackSizeLabel)}
        </span>
      `;
    } else {
      const fpsBadge = opt.fps >= 50 ? `${opt.fps}fps` : `${opt.fps || 30}fps`;
      btn.innerHTML = `
        <div class="flex items-center gap-2 flex-wrap min-w-0">
          <span class="font-mono-tabular fmt-title text-sm">
            ${escapeHtml(opt.quality_label || opt.resolution)}
          </span>
          <span class="font-mono-tabular fmt-badge-fps">
            ${escapeHtml(fpsBadge)}
          </span>
          <span class="font-mono-tabular fmt-badge-codec">
            ${escapeHtml(opt.codec)}
          </span>
          ${opt.recommended
          ? `<span class="fmt-badge-rec">Recommended</span>`
          : ""
        }
        </div>
        <span data-size-badge class="font-mono-tabular fmt-size text-xs shrink-0">
          ${escapeHtml(opt.fallbackSizeLabel)}
        </span>
      `;
    }

    btn.addEventListener("click", () => {
      state.selectedFormat = opt;
      if (isVideo) {
        state.selectedVideoKey = opt.key;
      } else {
        state.selectedAudioKey = opt.key;
      }
      els.formatsList.querySelectorAll(".format-card").forEach((card) => {
        const active = card.dataset.formatKey === opt.key;
        card.classList.toggle("is-selected", active);
        card.setAttribute("aria-checked", String(active));
      });
      if (!prefersReducedMotion) {
        btn.animate(
          [{ transform: "scale(0.985)" }, { transform: "scale(1)" }],
          { duration: 160, easing: "cubic-bezier(0.22, 1, 0.36, 1)" }
        );
      }
      updateSingleDownloadButtonLabel();
    });

    els.formatsList.appendChild(btn);
  });

  updateDynamicFileSizes();
}

function switchFormatTab(tabName) {
  if (state.activeTab === tabName) return;
  state.activeTab = tabName;
  renderActiveTabFormats();
  if (!prefersReducedMotion) {
    els.formatsList.animate(
      [
        { opacity: 0.25, transform: "translateY(6px)" },
        { opacity: 1, transform: "translateY(0)" },
      ],
      { duration: 180, easing: "cubic-bezier(0.22, 1, 0.36, 1)" }
    );
  }
}

function renderFormatsList(data) {
  buildFormatOptions(data);
  renderActiveTabFormats();
}

function renderSingleView(data) {
  state.media = data;
  els.playlistView.classList.add("hidden");
  els.singleView.classList.remove("hidden");

  els.singlePlatformBadge.innerHTML = platformBadgeHtml(data.platform);
  els.singleCacheBadge.classList.toggle("hidden", !data.cached);
  els.singleDurationText.textContent = data.duration_str || formatSeconds(data.duration);
  els.singleTitle.textContent = data.title || "Untitled Media";
  els.singleUploaderText.textContent = data.uploader || data.platform || "Creator";

  updateAmbientGlow(data.thumbnail);
  setupPreviewMedia(data);
  initTrimmer(data.duration);
  renderFormatsList(data);
}

function updatePlaylistSelectionCounters() {
  const total = state.media?.items?.length || 0;
  const count = state.playlistSelected.size;
  els.playlistSelectedPill.textContent = `${count} / ${total} selected`;
  const allSelected = total > 0 && count === total;
  els.playlistToggleAllLabel.textContent = allSelected ? "Deselect All" : "Select All";
  els.batchMp4Btn.disabled = count === 0 || state.isDownloading;
  els.batchMp3Btn.disabled = count === 0 || state.isDownloading;
}

function renderPlaylistView(data) {
  state.media = data;
  els.singleView.classList.add("hidden");
  els.playlistView.classList.remove("hidden");

  els.playlistPlatformBadge.innerHTML = platformBadgeHtml(data.platform);
  els.playlistCountBadge.textContent = `${data.item_count} items`;
  els.playlistTitle.textContent = data.title || "Playlist";
  els.playlistUploader.textContent = data.uploader || data.platform || "";
  els.playlistThumb.src = data.thumbnail || "";
  updateAmbientGlow(data.thumbnail);

  state.playlistSelected = new Set((data.items || []).map((it) => it.index));
  els.playlistItems.innerHTML = "";

  (data.items || []).forEach((item) => {
    const row = document.createElement("label");
    row.className = "playlist-row";

    const checked = state.playlistSelected.has(item.index);
    row.innerHTML = `
      <span class="tap-target flex items-center justify-center shrink-0">
        <input
          type="checkbox"
          data-item-index="${item.index}"
          ${checked ? "checked" : ""}
          class="cursor-pointer"
        />
      </span>
      <span class="font-mono-tabular playlist-idx">
        ${String(item.index).padStart(2, "0")}
      </span>
      <img
        src="${escapeHtml(item.thumbnail || data.thumbnail || "")}"
        alt=""
        loading="lazy"
        class="w-16 h-10 rounded-lg object-cover thumb shrink-0"
      />
      <span class="flex-1 min-w-0">
        <span class="playlist-title truncate">${escapeHtml(item.title)}</span>
      </span>
      <span class="font-mono-tabular playlist-dur">
        ${escapeHtml(item.duration_str || "00:00")}
      </span>
    `;

    const checkbox = row.querySelector("input[type='checkbox']");
    checkbox.addEventListener("change", () => {
      if (checkbox.checked) {
        state.playlistSelected.add(item.index);
      } else {
        state.playlistSelected.delete(item.index);
      }
      updatePlaylistSelectionCounters();
    });

    els.playlistItems.appendChild(row);
  });

  updatePlaylistSelectionCounters();
}

function stopTracking() {
  if (state.ws) {
    try {
      state.ws.close();
    } catch {
      // Ignore
    }
    state.ws = null;
  }
  if (state.pollTimer) {
    clearInterval(state.pollTimer);
    state.pollTimer = null;
  }
}

function setDownloadBusy(busy) {
  state.isDownloading = busy;
  els.downloadSingleBtn.disabled = busy;
  updatePlaylistSelectionCounters();
}

function updateProgressDock(payload) {
  els.progressDock.classList.remove("hidden");
  const status = payload.status || "starting";
  const pct = Math.max(0, Math.min(100, Number(payload.percent) || 0));

  els.progressBarFill.style.width = `${pct.toFixed(1)}%`;
  const isActive = status !== "completed" && status !== "error";
  els.progressBarFill.classList.toggle("is-active", isActive);
  els.progressDock.classList.toggle("is-downloading", isActive);

  els.progressPercentText.textContent = `${pct.toFixed(1)}%`;
  els.progressSpeedText.textContent = payload.speed_text || payload.speed || "-- MB/s";
  els.progressEtaText.textContent = payload.eta_text || payload.eta || "--";
  els.progressMessage.textContent = payload.message || "Processing...";

  if ((payload.total_items || 1) > 1) {
    els.progressBatchCount.classList.remove("hidden");
    els.progressBatchCount.textContent = `| Item ${payload.current_item || 1}/${payload.total_items}`;
  } else {
    els.progressBatchCount.classList.add("hidden");
  }

  const failed = payload.failed_items || [];
  if (failed.length > 0 && status === "completed") {
    els.progressFailedBox.classList.remove("hidden");
    els.progressFailedBox.innerHTML =
      `<div class="font-semibold mb-1">Skipped ${failed.length} restricted item(s) (see download_summary.txt in ZIP):</div>` +
      failed.map((f) => `<div class="truncate">- ${escapeHtml(f.title)}</div>`).join("");
  } else {
    els.progressFailedBox.classList.add("hidden");
    els.progressFailedBox.innerHTML = "";
  }

  els.progressStatusIcon.classList.remove("is-complete-burst");
  if (status === "completed") {
    els.progressStatusIcon.innerHTML = iconSvg("checkCircle", "w-5 h-5 text-emerald-400");
    if (!prefersReducedMotion) {
      void els.progressStatusIcon.offsetWidth;
      els.progressStatusIcon.classList.add("is-complete-burst");
    }
    els.progressCloseBtn.classList.remove("hidden");
  } else if (status === "error") {
    els.progressStatusIcon.innerHTML = iconSvg("alertCircle", "w-5 h-5 text-rose-400");
    els.progressCloseBtn.classList.remove("hidden");
  } else {
    els.progressStatusIcon.innerHTML = iconSvg("loader", "w-5 h-5 text-cyan-400 icon-spin");
    els.progressCloseBtn.classList.add("hidden");
  }
}

function handleTaskPayload(taskId, payload) {
  if (!payload || payload.type === "ping" || payload.type === "pong") {
    return;
  }

  updateProgressDock(payload);

  if (payload.status === "completed" && !state.taskFinished) {
    state.taskFinished = true;
    stopTracking();
    setDownloadBusy(false);

    if (navigator.vibrate) {
      navigator.vibrate(15);
    }

    const triggerDelay = prefersReducedMotion ? 0 : 280;
    setTimeout(() => {
      els.hiddenDownloadLink.href = `/api/file/${encodeURIComponent(taskId)}`;
      els.hiddenDownloadLink.download = payload.filename || "";
      els.hiddenDownloadLink.click();
    }, triggerDelay);
  } else if (payload.status === "error" && !state.taskFinished) {
    state.taskFinished = true;
    stopTracking();
    setDownloadBusy(false);
  }
}

function startPollingFallback(taskId) {
  if (state.pollTimer || state.taskFinished) return;
  const pollOnce = async () => {
    if (state.taskFinished) {
      stopTracking();
      return;
    }
    try {
      const res = await fetch(`/api/status/${encodeURIComponent(taskId)}`);
      if (!res.ok) return;
      const data = await res.json();
      handleTaskPayload(taskId, data);
    } catch {
      // Retry on next 1-second tick
    }
  };
  pollOnce();
  state.pollTimer = setInterval(pollOnce, 1000);
}

function trackTaskProgress(taskId) {
  stopTracking();
  state.activeTaskId = taskId;
  state.taskFinished = false;
  setDownloadBusy(true);

  updateProgressDock({
    status: "starting",
    percent: 0,
    speed: "-- MB/s",
    eta: "--:--",
    current_item: 1,
    total_items: 1,
    message: "Connecting to download stream...",
  });

  if (!prefersReducedMotion) {
    els.progressDock.animate(
      [
        { opacity: 0, transform: "translate(-50%, 16px)" },
        { opacity: 1, transform: "translate(-50%, 0)" },
      ],
      { duration: 260, easing: "cubic-bezier(0.22, 1, 0.36, 1)" }
    );
  }

  const wsProto = window.location.protocol === "https:" ? "wss:" : "ws:";
  const wsUrl = `${wsProto}//${window.location.host}/ws/${encodeURIComponent(taskId)}`;

  try {
    const ws = new WebSocket(wsUrl);
    state.ws = ws;

    ws.onmessage = (event) => {
      try {
        const data = JSON.parse(event.data);
        if (data.type === "ping") {
          if (ws.readyState === WebSocket.OPEN) {
            ws.send("pong");
          }
          return;
        }
        handleTaskPayload(taskId, data);
      } catch {
        // Ignore malformed frame
      }
    };

    ws.onerror = () => {
      if (!state.taskFinished) {
        startPollingFallback(taskId);
      }
    };

    ws.onclose = () => {
      if (!state.taskFinished) {
        startPollingFallback(taskId);
      }
    };
  } catch {
    startPollingFallback(taskId);
  }
}

async function analyzeUrl(rawUrl) {
  const url = rawUrl.trim();
  if (!url) {
    showAnalyzeError("Please paste a YouTube, Instagram, or Facebook URL.");
    els.urlInput.focus();
    return;
  }

  showAnalyzeError("");
  setAnalyzing(true);

  try {
    const res = await fetch("/api/analyze", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ url }),
    });
    const data = await res.json();
    if (!res.ok) {
      throw new Error(data.detail || "Unable to analyze this link.");
    }

    if (data.is_playlist) {
      renderPlaylistView(data);
    } else {
      renderSingleView(data);
    }
  } catch (err) {
    showAnalyzeError(err.message || "Network error while analyzing URL.");
  } finally {
    setAnalyzing(false);
  }
}

function triggerDownloadLaunchAnimation() {
  if (prefersReducedMotion) return;
  els.downloadPulseRing.classList.remove("is-launching");
  els.downloadBtnIcon.classList.remove("is-arrow-launching");
  void els.downloadPulseRing.offsetWidth;
  els.downloadPulseRing.classList.add("is-launching");
  els.downloadBtnIcon.classList.add("is-arrow-launching");
}

async function startSingleDownload() {
  if (!state.media || !state.selectedFormat || state.isDownloading) return;

  triggerDownloadLaunchAnimation();

  const resolvedMode = state.activeTab === "audio" ? "audio" : "video";
  const payload = {
    url: state.media.url,
    mode: resolvedMode,
    format_id: resolvedMode === "video" ? state.selectedFormat.format_id : null,
    acodec: resolvedMode === "video" ? state.selectedFormat.acodec : null,
    audio_bitrate: resolvedMode === "audio" ? (state.selectedFormat.audio_bitrate || "192") : "192",
    start_time: state.trimStart,
    end_time: state.duration > 0 ? state.trimEnd : null,
    total_duration: state.duration,
    title: state.media.title,
  };

  try {
    setDownloadBusy(true);
    const res = await fetch("/api/start-single", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await res.json();
    if (!res.ok) {
      throw new Error(data.detail || "Failed to start download.");
    }
    trackTaskProgress(data.task_id);
  } catch (err) {
    setDownloadBusy(false);
    updateProgressDock({
      status: "error",
      percent: 0,
      speed: "-- MB/s",
      speed_text: "-- MB/s",
      eta: "--:--",
      eta_text: "--",
      message: err.message || "Could not start download.",
    });
  }
}

async function startBatchDownload(mode) {
  if (!state.media || !state.media.is_playlist || state.isDownloading) return;
  const selectedItems = (state.media.items || [])
    .filter((it) => state.playlistSelected.has(it.index))
    .map((it) => ({ url: it.url, title: it.title }));

  if (selectedItems.length === 0) return;

  try {
    setDownloadBusy(true);
    const res = await fetch("/api/start-batch", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        items: selectedItems,
        mode,
        playlist_title: state.media.title || "DownAll_Playlist",
      }),
    });
    const data = await res.json();
    if (!res.ok) {
      throw new Error(data.detail || "Failed to start batch download.");
    }
    trackTaskProgress(data.task_id);
  } catch (err) {
    setDownloadBusy(false);
    updateProgressDock({
      status: "error",
      percent: 0,
      speed: "-- MB/s",
      eta: "--:--",
      message: err.message || "Could not start batch download.",
    });
  }
}

function init() {
  hydrateIcons();
  bindTrimmerEvents();

  els.pasteBtn.addEventListener("click", handlePasteClick);

  els.tabVideoBtn.addEventListener("click", () => switchFormatTab("video"));
  els.tabAudioBtn.addEventListener("click", () => switchFormatTab("audio"));

  els.analyzeForm.addEventListener("submit", (e) => {
    e.preventDefault();
    analyzeUrl(els.urlInput.value);
  });

  els.downloadSingleBtn.addEventListener("click", startSingleDownload);

  els.playlistToggleAllBtn.addEventListener("click", () => {
    const items = state.media?.items || [];
    const allSelected = items.length > 0 && state.playlistSelected.size === items.length;
    if (allSelected) {
      state.playlistSelected.clear();
    } else {
      items.forEach((it) => state.playlistSelected.add(it.index));
    }
    els.playlistItems.querySelectorAll("input[type='checkbox']").forEach((cb) => {
      const idx = parseInt(cb.dataset.itemIndex, 10);
      cb.checked = state.playlistSelected.has(idx);
    });
    updatePlaylistSelectionCounters();
  });

  els.batchMp4Btn.addEventListener("click", () => startBatchDownload("mp4"));
  els.batchMp3Btn.addEventListener("click", () => startBatchDownload("mp3"));

  els.progressCloseBtn.addEventListener("click", () => {
    els.progressDock.classList.add("hidden");
  });
}

init();