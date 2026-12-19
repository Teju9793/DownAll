import socket
import subprocess
import sys
import time
from pathlib import Path
from playwright.sync_api import sync_playwright

WORKSPACE = Path(__file__).resolve().parent.parent
BACKEND_DIR = WORKSPACE / "backend"


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def main() -> None:
    port = _find_free_port()
    base_url = f"http://127.0.0.1:{port}"
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "main:app", "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(BACKEND_DIR),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.STDOUT,
    )
    time.sleep(2.5)
    errors = []
    warnings = []
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch()
            for width, height, label in [(360, 800, "mobile-360"), (1280, 800, "desktop-1280")]:
                page = browser.new_page(viewport={"width": width, "height": height})
                page.on("pageerror", lambda err: errors.append(f"[{label}] pageerror: {err}"))
                page.on(
                    "console",
                    lambda msg: (
                        errors.append(f"[{label}] console.{msg.type}: {msg.text}")
                        if msg.type == "error"
                        else warnings.append(f"[{label}] console.warning: {msg.text}")
                        if msg.type == "warning"
                        else None
                    ),
                )

                page.goto(f"{base_url}/", wait_until="networkidle")
                overflow = page.evaluate(
                    "document.documentElement.scrollWidth > document.documentElement.clientWidth"
                )
                assert not overflow, f"Horizontal overflow detected on {label} initial load"

                # Analyze real YouTube video
                page.fill("#urlInput", "https://www.youtube.com/watch?v=jNQXAC9IVRw")
                page.click("#analyzeBtn")
                page.wait_for_selector("#singleView:not(.hidden)", timeout=30000)

                title_text = page.inner_text("#singleTitle")
                assert "Me at the zoo" in title_text, f"Unexpected title: {title_text}"

                # Verify preview video points to /api/preview* and loads metadata cleanly
                video_src = page.get_attribute("#previewVideo", "src") or ""
                assert video_src.startswith("/api/preview"), f"Preview video src unexpected: {video_src}"
                page.wait_for_function(
                    "() => { const v = document.getElementById('previewVideo'); return v && v.readyState >= 1 && v.videoWidth > 0; }",
                    timeout=25000,
                )

                # Wait for 350ms stagger-enter animation to finish before measuring bounding boxes
                page.locator("#trimHandleStart").scroll_into_view_if_needed()
                page.wait_for_timeout(450)

                # Verify 28px x 28px trimmer handles
                box = page.locator("#trimHandleStart").bounding_box()
                assert box and round(box["width"]) == 28 and round(box["height"]) == 28, f"Handle box: {box}"

                # Capture initial video format size badge and CTA label
                initial_cta = page.inner_text("#downloadSingleBtnLabel")
                initial_badge = page.locator("#formatsList [data-size-badge]").first.inner_text()

                # Drag trim start handle to ~50% of track to verify real-time dynamic size update
                track_box = page.locator("#trimTrackWrapper").bounding_box()
                assert track_box is not None
                start_cx = box["x"] + box["width"] / 2
                start_cy = box["y"] + box["height"] / 2
                page.mouse.move(start_cx, start_cy)
                page.mouse.down()
                page.mouse.move(track_box["x"] + track_box["width"] * 0.5, start_cy, steps=6)
                page.mouse.up()

                trimmed_cta = page.inner_text("#downloadSingleBtnLabel")
                trimmed_badge = page.locator("#formatsList [data-size-badge]").first.inner_text()
                assert trimmed_cta != initial_cta, f"CTA label did not update on trim: {trimmed_cta}"
                assert trimmed_badge != initial_badge, f"Format size badge did not update on trim: {initial_badge} -> {trimmed_badge}"

                # Switch to Audio Only (MP3 / M4A) tab and verify 4 multi-quality audio options
                page.click("#tabAudioBtn")
                audio_cards = page.locator("#formatsList .format-card").count()
                assert audio_cards == 4, f"Expected 4 audio format cards, got {audio_cards}"
                audio_320_badge = page.locator('[data-format-key="audio:320"] [data-size-badge]').inner_text()
                assert "~" in audio_320_badge, f"Audio 320kbps size badge missing estimate: {audio_320_badge}"

                # Click 320kbps MP3 and verify CTA updates
                page.click('[data-format-key="audio:320"]')
                cta_320 = page.inner_text("#downloadSingleBtnLabel")
                assert "320 kbps" in cta_320, f"Expected 320 kbps in CTA: {cta_320}"

                # Verify zero horizontal overflow after all interactions
                overflow_after = page.evaluate(
                    "document.documentElement.scrollWidth > document.documentElement.clientWidth"
                )
                assert not overflow_after, f"Horizontal overflow detected on {label} after interactions"

                print(
                    f"PASS: UI verified on {label} "
                    f"(proxy=True, trimSize={initial_badge}->{trimmed_badge}, audioCards={audio_cards}, overflow=False)"
                )
                page.close()
            browser.close()

        real_errors = [e for e in errors if "favicon.ico" not in e]
        assert not real_errors, f"Browser errors found: {real_errors}"
        assert not any("tailwindcss" in w.lower() for w in warnings), f"Tailwind warning still present: {warnings}"
        print("PASS: Zero JS/console errors and zero Tailwind CDN warnings across mobile and desktop viewports")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()


if __name__ == "__main__":
    main()
