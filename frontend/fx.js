// DownAll visual effects layer. Purely presentational: it never calls the API,
// never touches app.js state, and only observes/decorates the DOM app.js produces.

const reduceMotion = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
const finePointer = window.matchMedia("(hover: hover) and (pointer: fine)").matches;
const EASE = "cubic-bezier(0.22, 1, 0.36, 1)";
const $ = (id) => document.getElementById(id);

/* 1. Spotlight (--mouse-x/--mouse-y) + gentle tilt on the preview card, rAF-throttled */
if (finePointer) {
    let raf = 0;
    let last = null;
    const SPOT = ".glass-panel, .format-card, #playlistItems > label";

    const apply = () => {
        raf = 0;
        if (!last) return;
        const { e, target } = last;
        const rect = target.getBoundingClientRect();
        const x = e.clientX - rect.left;
        const y = e.clientY - rect.top;
        target.style.setProperty("--mouse-x", `${x}px`);
        target.style.setProperty("--mouse-y", `${y}px`);

        const tilt = target.closest("[data-tilt]");
        if (tilt && !reduceMotion) {
            if (e.target.closest("video, button, input")) {
                tilt.style.transform = "";
                return;
            }
            const r = tilt.getBoundingClientRect();
            const px = (e.clientX - r.left) / r.width - 0.5;
            const py = (e.clientY - r.top) / r.height - 0.5;
            tilt.classList.add("is-tilting");
            tilt.style.transform = `perspective(900px) rotateX(${(-py * 3).toFixed(2)}deg) rotateY(${(px * 3).toFixed(2)}deg) translateY(-4px)`;
        }
    };

    document.addEventListener(
        "pointermove",
        (e) => {
            const target = e.target.closest && e.target.closest(SPOT);
            if (!target) return;
            last = { e, target };
            if (!raf) raf = requestAnimationFrame(apply);
        },
        { passive: true }
    );

    document.addEventListener(
        "pointerout",
        (e) => {
            const tilt = e.target.closest && e.target.closest("[data-tilt]");
            if (tilt && !tilt.contains(e.relatedTarget)) {
                tilt.classList.remove("is-tilting");
                tilt.style.transform = "";
            }
        },
        { passive: true }
    );
}

/* 2. Platform detection chips (visual only; app.js validation untouched) */
const urlInput = $("urlInput");
const chips = document.querySelectorAll("#platformChips [data-platform]");
function detectPlatform(value) {
    const v = String(value || "").toLowerCase();
    if (/(^|\/\/|\.)(youtube\.com|youtu\.be)/.test(v)) return "youtube";
    if (/(^|\/\/|\.)instagram\.com/.test(v)) return "instagram";
    if (/(^|\/\/|\.)(facebook\.com|fb\.watch|fb\.com)/.test(v)) return "facebook";
    return "";
}
function syncChips() {
    const p = detectPlatform(urlInput.value);
    chips.forEach((c) => c.classList.toggle("is-detected", c.dataset.platform === p));
}
urlInput.addEventListener("input", syncChips);
urlInput.addEventListener("change", syncChips);
// The Paste button sets .value programmatically (no input event), so re-check on focus too.
urlInput.addEventListener("focus", syncChips);

/* 3. Value bump when trim length / estimated sizes change */
function bump(el) {
    if (!el || reduceMotion) return;
    el.classList.remove("is-bump");
    void el.offsetWidth;
    el.classList.add("is-bump");
}
const pill = $("trimLengthPill");
if (pill) new MutationObserver(() => bump(pill)).observe(pill, { childList: true, characterData: true, subtree: true });
const formats = $("formatsList");
if (formats) {
    new MutationObserver((muts) => {
        const seen = new Set();
        muts.forEach((m) => {
            const el = (m.target.nodeType === 3 ? m.target.parentElement : m.target)?.closest?.("[data-size-badge]");
            if (el && !seen.has(el)) {
                seen.add(el);
                bump(el);
            }
        });
    }).observe(formats, { characterData: true, subtree: true });
}

/* 4. Download launch: shockwave + orb curving into the dock. Cosmetic only; the
      click is observed in capture phase and never prevented or re-dispatched. */
function launchOrb(fromEl) {
    if (reduceMotion || !fromEl || fromEl.disabled) return;
    const r = fromEl.getBoundingClientRect();
    const sx = r.left + r.width / 2;
    const sy = r.top + r.height / 2;
    const tx = window.innerWidth / 2;
    const ty = window.innerHeight - 64;

    const wave = document.createElement("div");
    wave.className = "shockwave";
    wave.style.left = `${sx}px`;
    wave.style.top = `${sy}px`;
    document.body.appendChild(wave);
    wave.animate(
        [{ transform: "scale(1)", opacity: 0.8 }, { transform: "scale(9)", opacity: 0 }],
        { duration: 520, easing: EASE }
    ).onfinish = () => wave.remove();

    const orb = document.createElement("div");
    orb.className = "launch-orb";
    document.body.appendChild(orb);
    const dx = tx - sx;
    const dy = ty - sy;
    const bow = Math.min(160, Math.abs(dx) * 0.4 + 90); // curve outward before dropping in
    orb.animate(
        [
            { transform: `translate(${sx}px, ${sy}px) scale(0.6)`, opacity: 0 },
            { transform: `translate(${sx + dx * 0.25 + bow}px, ${sy + dy * 0.1 - 70}px) scale(1.1)`, opacity: 1, offset: 0.35 },
            { transform: `translate(${sx + dx * 0.7 + bow * 0.4}px, ${sy + dy * 0.6}px) scale(0.9)`, opacity: 1, offset: 0.7 },
            { transform: `translate(${tx}px, ${ty}px) scale(0.3)`, opacity: 0 },
        ],
        { duration: 780, easing: "cubic-bezier(0.45, 0, 0.2, 1)" }
    ).onfinish = () => orb.remove();
}
["downloadSingleBtn", "batchMp4Btn", "batchMp3Btn"].forEach((id) => {
    const btn = $(id);
    if (btn) btn.addEventListener("click", () => launchOrb(btn), { capture: true });
});

/* 5. Completion: react to the state app.js already renders from backend status.
      app.js swaps the status icon to an emerald check ONLY when payload.status === "completed". */
const dock = $("progressDock");
const statusIcon = $("progressStatusIcon");
let wasComplete = false;

function confetti() {
    if (reduceMotion) return;
    const r = dock.getBoundingClientRect();
    const cx = r.left + r.width / 2;
    const cy = r.top + r.height / 2;
    const colors = ["#F43F5E", "#F59E0B", "#8B5CF6", "#0EA5E9", "#10B981"];
    for (let i = 0; i < 25; i++) {
        const bit = document.createElement("i");
        bit.className = "confetti-bit";
        const size = 6 + Math.random() * 6;
        const round = i % 3 === 0;
        bit.style.cssText = `left:${cx}px;top:${cy}px;width:${size}px;height:${round ? size : size * 0.5}px;background:${colors[i % 5]};border-radius:${round ? "50%" : "2px"}`;
        document.body.appendChild(bit);
        const ang = Math.random() * Math.PI * 2;
        const dist = 90 + Math.random() * 150;
        const x = Math.cos(ang) * dist * 1.3;
        const y = Math.sin(ang) * dist - 60;
        const rot = (Math.random() - 0.5) * 720;
        bit.animate(
            [
                { transform: "translate(0,0) rotate(0deg)", opacity: 1 },
                { transform: `translate(${x}px, ${y}px) rotate(${rot / 2}deg)`, opacity: 1, offset: 0.55 },
                { transform: `translate(${x * 1.15}px, ${y + 120}px) rotate(${rot}deg)`, opacity: 0 },
            ],
            { duration: 1500, easing: "cubic-bezier(0.2, 0.7, 0.3, 1)" }
        ).onfinish = () => bit.remove();
    }
}

function syncDockState() {
    const html = statusIcon.innerHTML;
    const complete = html.includes("text-emerald-400");
    const failed = html.includes("text-rose-400");
    dock.classList.toggle("is-complete", complete);
    dock.classList.toggle("is-error", failed);
    if (complete && !wasComplete) confetti();
    wasComplete = complete;
}
if (dock && statusIcon) {
    new MutationObserver(syncDockState).observe(statusIcon, { childList: true });
}