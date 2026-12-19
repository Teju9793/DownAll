import asyncio
import io
import json
import socket
import subprocess
import sys
import time
import zipfile
from pathlib import Path

import httpx
import websockets
from mutagen.id3 import ID3

WORKSPACE = Path(__file__).resolve().parent.parent
BACKEND_DIR = WORKSPACE / "backend"
DOWNLOADS_DIR = WORKSPACE / "downloads"


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


PORT = _find_free_port()
BASE_URL = f"http://127.0.0.1:{PORT}"
WS_BASE = f"ws://127.0.0.1:{PORT}"

TEST_YT_URL = "https://www.youtube.com/watch?v=jNQXAC9IVRw"


async def wait_for_server(client: httpx.AsyncClient, timeout: float = 20.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            r = await client.get(f"{BASE_URL}/")
            if r.status_code == 200:
                return
        except Exception:
            pass
        await asyncio.sleep(0.4)
    raise RuntimeError("Server failed to start within timeout.")


async def wait_for_task_ws(task_id: str, timeout: float = 120.0) -> dict:
    ws_url = f"{WS_BASE}/ws/{task_id}"
    last_payload = {}
    saw_speed_eta_fields = False
    async with websockets.connect(ws_url, open_timeout=10) as ws:
        deadline = time.time() + timeout
        while time.time() < deadline:
            remaining = max(1.0, deadline - time.time())
            raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
            data = json.loads(raw)
            if data.get("type") == "ping":
                await ws.send("pong")
                continue
            if "speed_text" in data and "eta_text" in data:
                saw_speed_eta_fields = True
            last_payload = data
            st = data.get("status")
            print(
                f"  [WS {task_id[:8]}] status={st} percent={data.get('percent')}% "
                f"speed={data.get('speed_text')} eta={data.get('eta_text')} msg={data.get('message')}"
            )
            if st in ("completed", "error"):
                assert saw_speed_eta_fields, "WebSocket updates missing speed_text / eta_text"
                return data
    raise TimeoutError(f"Task {task_id} timed out; last={last_payload}")


async def main() -> int:
    log_path = BACKEND_DIR / "_verify_server.log"
    log_file = open(log_path, "w+", encoding="utf-8")
    server_proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "main:app", "--host", "127.0.0.1", "--port", str(PORT)],
        cwd=str(BACKEND_DIR),
        stdout=log_file,
        stderr=subprocess.STDOUT,
        text=True,
    )

    try:
        async with httpx.AsyncClient(timeout=60.0) as client:
            await wait_for_server(client)
            print("PASS: Server started and GET / returned 200 OK")

            for asset in ("/", "/tailwind.css", "/styles.css", "/app.js", "/icons.js", "/fx.js"):
                resp = await client.get(f"{BASE_URL}{asset}")
                assert resp.status_code == 200, f"{asset} returned {resp.status_code}"
            print("PASS: Static frontend files (including compiled tailwind.css and fx.js) served cleanly")

            # SSRF checks on /api/analyze and /api/preview
            for bad_url in (
                "http://127.0.0.1:8000",
                "http://localhost/admin",
                "file:///etc/passwd",
                "https://evil.example.com/video",
            ):
                resp = await client.post(f"{BASE_URL}/api/analyze", json={"url": bad_url})
                assert resp.status_code == 400, f"Expected 400 for {bad_url}, got {resp.status_code}"

                prev_resp = await client.get(f"{BASE_URL}/api/preview", params={"url": bad_url})
                assert prev_resp.status_code == 400, f"Expected 400 on /api/preview for {bad_url}, got {prev_resp.status_code}"
            print("PASS: SSRF protection rejected all blocked URLs on /api/analyze and /api/preview")

            # Path traversal & UUID checks
            resp = await client.get(f"{BASE_URL}/api/file/..%2F..%2Fbackend%2Fmain.py")
            assert resp.status_code in (400, 404)
            resp = await client.get(f"{BASE_URL}/api/status/not-a-uuid")
            assert resp.status_code == 400
            print("PASS: UUID validation and path traversal protection verified")

            # Analyze real YouTube video
            t0 = time.perf_counter()
            resp = await client.post(f"{BASE_URL}/api/analyze", json={"url": TEST_YT_URL})
            analyze_sec = time.perf_counter() - t0
            assert resp.status_code == 200, f"Analyze failed: {resp.status_code} {resp.text}"
            meta = resp.json()
            assert meta["platform"] == "YouTube"
            assert meta["is_playlist"] is False
            assert meta["title"]
            assert meta["thumbnail_url"]
            assert len(meta["video_formats"]) >= 1
            audio_ids = [a["id"] for a in meta["audio_formats"]]
            assert audio_ids == ["320", "192", "128", "native_m4a"], f"Unexpected audio_formats: {audio_ids}"
            assert meta["cached"] is False
            print(
                f"PASS: Analyzed '{meta['title']}' in {analyze_sec:.2f}s "
                f"({len(meta['video_formats'])} video, {len(meta['audio_formats'])} audio formats)"
            )

            # Verify TTL cache hit latency
            t_cache = time.perf_counter()
            resp_cached = await client.post(f"{BASE_URL}/api/analyze", json={"url": TEST_YT_URL})
            cache_ms = (time.perf_counter() - t_cache) * 1000.0
            assert resp_cached.status_code == 200
            assert resp_cached.json()["cached"] is True
            print(f"PASS: TTL cache hit returned cached=true in {cache_ms:.1f}ms")

            # Verify preview endpoint (/api/preview-mux/... or /api/preview?url=...) has Range + BOTH video and audio
            preview_url = meta["preview_url"]
            assert preview_url.startswith("/api/preview"), f"Unexpected preview_url: {preview_url}"
            bad_mux = await client.get(f"{BASE_URL}/api/preview-mux/nothex")
            assert bad_mux.status_code == 400
            prev_full = await client.get(f"{BASE_URL}{preview_url}")
            assert prev_full.status_code == 200, f"Full preview returned {prev_full.status_code}"
            prev_range = await client.get(
                f"{BASE_URL}{preview_url}",
                headers={"Range": "bytes=0-65535"},
            )
            assert prev_range.status_code in (200, 206), f"Range preview returned {prev_range.status_code}"
            assert prev_range.headers.get("accept-ranges") == "bytes"
            assert len(prev_range.content) > 1000
            prev_probe = subprocess.run(
                ["ffprobe", "-v", "error", "-show_entries", "stream=codec_type", "-of", "json", "pipe:0"],
                input=prev_full.content,
                capture_output=True,
                check=True,
            )
            prev_streams = {s["codec_type"] for s in json.loads(prev_probe.stdout.decode("utf-8")).get("streams", [])}
            assert "video" in prev_streams and "audio" in prev_streams, f"Preview missing A/V streams: {prev_streams}"
            print(f"PASS: Preview {preview_url} verified (HTTP {prev_range.status_code}, Accept-Ranges=bytes, streams={sorted(prev_streams)})")

            # Test 320kbps MP3 download with ID3 cover art
            mp3_start = await client.post(
                f"{BASE_URL}/api/start-single",
                json={
                    "url": TEST_YT_URL,
                    "mode": "audio",
                    "audio_bitrate": "320",
                    "start_time": 0,
                    "end_time": meta["duration"],
                    "total_duration": meta["duration"],
                    "title": meta["title"],
                },
            )
            assert mp3_start.status_code == 200
            mp3_task_id = mp3_start.json()["task_id"]
            mp3_result = await wait_for_task_ws(mp3_task_id)
            assert mp3_result["status"] == "completed", f"MP3 failed: {mp3_result}"

            st_resp = await client.get(f"{BASE_URL}/api/status/{mp3_task_id}")
            assert st_resp.status_code == 200
            assert "speed_text" in st_resp.json() and "eta_text" in st_resp.json()

            mp3_dir = DOWNLOADS_DIR / mp3_task_id
            file_resp = await client.get(f"{BASE_URL}/api/file/{mp3_task_id}")
            assert file_resp.status_code == 200
            assert mp3_result["filename"].endswith(".mp3")
            tags = ID3(io.BytesIO(file_resp.content))
            assert any(k.startswith("APIC") for k in tags.keys()), "Missing APIC cover art"
            print(f"PASS: 320kbps MP3 downloaded ({len(file_resp.content)} bytes) with ID3 & APIC cover art")

            await asyncio.sleep(0.5)
            assert not mp3_dir.exists(), "MP3 task folder not cleaned up"

            # Test Trimmed Native M4A download (2s -> 8s)
            m4a_start = await client.post(
                f"{BASE_URL}/api/start-single",
                json={
                    "url": TEST_YT_URL,
                    "mode": "audio",
                    "audio_bitrate": "native_m4a",
                    "start_time": 2.0,
                    "end_time": 8.0,
                    "total_duration": meta["duration"],
                    "title": f"{meta['title']} audio clip",
                },
            )
            assert m4a_start.status_code == 200
            m4a_task_id = m4a_start.json()["task_id"]
            m4a_result = await wait_for_task_ws(m4a_task_id)
            assert m4a_result["status"] == "completed", f"M4A failed: {m4a_result}"

            m4a_file_resp = await client.get(f"{BASE_URL}/api/file/{m4a_task_id}")
            assert m4a_file_resp.status_code == 200
            assert len(m4a_file_resp.content) > 5000
            print(f"PASS: Trimmed M4A downloaded ({len(m4a_file_resp.content)} bytes) as {m4a_result['filename']}")
            await asyncio.sleep(0.5)
            assert not (DOWNLOADS_DIR / m4a_task_id).exists()

            # Test Trimmed Video MP4 download (2s -> 8s)
            fmt = meta["video_formats"][0]
            mp4_start = await client.post(
                f"{BASE_URL}/api/start-single",
                json={
                    "url": TEST_YT_URL,
                    "mode": "video",
                    "format_id": fmt["format_id"],
                    "acodec": fmt["acodec"],
                    "start_time": 2.0,
                    "end_time": 8.0,
                    "total_duration": meta["duration"],
                    "title": f"{meta['title']} clip",
                },
            )
            assert mp4_start.status_code == 200
            mp4_task_id = mp4_start.json()["task_id"]
            mp4_result = await wait_for_task_ws(mp4_task_id)
            assert mp4_result["status"] == "completed", f"Trimmed MP4 failed: {mp4_result}"

            mp4_file_resp = await client.get(f"{BASE_URL}/api/file/{mp4_task_id}")
            assert mp4_file_resp.status_code == 200
            probe = subprocess.run(
                [
                    "ffprobe",
                    "-v", "error",
                    "-show_entries", "format=duration:stream=codec_type",
                    "-of", "json",
                    "pipe:0",
                ],
                input=mp4_file_resp.content,
                capture_output=True,
                check=True,
            )
            probe_data = json.loads(probe.stdout.decode("utf-8"))
            trimmed_dur = float(probe_data["format"]["duration"])
            stream_types = {s["codec_type"] for s in probe_data.get("streams", [])}
            assert "video" in stream_types and "audio" in stream_types
            assert 4.0 <= trimmed_dur <= 9.0, f"Unexpected trimmed duration: {trimmed_dur}"
            print(f"PASS: Trimmed MP4 verified ({len(mp4_file_resp.content)} bytes, duration={trimmed_dur:.2f}s, streams={sorted(stream_types)})")
            await asyncio.sleep(0.5)
            assert not (DOWNLOADS_DIR / mp4_task_id).exists()

            # Test Resilient Batch ZIP
            batch_start = await client.post(
                f"{BASE_URL}/api/start-batch",
                json={
                    "items": [
                        {"url": TEST_YT_URL, "title": meta["title"]},
                        {"url": "https://www.youtube.com/watch?v=invalid0000", "title": "Broken Test Item"},
                    ],
                    "mode": "mp3",
                    "playlist_title": "VerifyBatch",
                },
            )
            assert batch_start.status_code == 200
            batch_task_id = batch_start.json()["task_id"]
            batch_result = await wait_for_task_ws(batch_task_id)
            assert batch_result["status"] == "completed"
            assert len(batch_result["failed_items"]) == 1

            zip_resp = await client.get(f"{BASE_URL}/api/file/{batch_task_id}")
            assert zip_resp.status_code == 200
            with zipfile.ZipFile(io.BytesIO(zip_resp.content), "r") as zf:
                names = zf.namelist()
                assert "download_summary.txt" in names
                assert any(n.endswith(".mp3") for n in names)
            print(f"PASS: Resilient Batch ZIP verified (files={names})")
            await asyncio.sleep(0.5)
            assert not (DOWNLOADS_DIR / batch_task_id).exists()

        print("\nALL BACKEND VERIFICATION TESTS PASSED!")
        return 0
    finally:
        server_proc.terminate()
        try:
            server_proc.wait(timeout=5)
        except Exception:
            server_proc.kill()
        log_file.close()
        if log_path.exists():
            print("\n--- Server Startup/Runtime Log ---")
            print(log_path.read_text(encoding="utf-8", errors="replace"))
            log_path.unlink(missing_ok=True)


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
