import asyncio
import hashlib
import ipaddress
import logging
import re
import shutil
import subprocess
import threading
import time
import urllib.parse
import uuid
import zipfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx
import yt_dlp
from fastapi import BackgroundTasks, FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

# Configure structured logging (strictly no emojis)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("downall")

BASE_DIR = Path(__file__).resolve().parent.parent
FRONTEND_DIR = BASE_DIR / "frontend"
DOWNLOADS_DIR = BASE_DIR / "downloads"
PREVIEW_CACHE_DIR = DOWNLOADS_DIR / "_previews"

DOWNLOADS_DIR.mkdir(parents=True, exist_ok=True)
PREVIEW_CACHE_DIR.mkdir(parents=True, exist_ok=True)
FRONTEND_DIR.mkdir(parents=True, exist_ok=True)

ALLOWED_DOMAINS = (
    "youtube.com",
    "youtu.be",
    "instagram.com",
    "facebook.com",
    "fb.watch",
)

ALLOWED_PREVIEW_DOMAINS = (
    "googlevideo.com",
    "cdninstagram.com",
    "fbcdn.net",
    "youtube.com",
    "instagram.com",
    "facebook.com",
)

ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*m")
SAFE_FILENAME_RE = re.compile(r"[^a-zA-Z0-9 ._-]")

ANALYZE_CACHE_TTL_SECONDS = 600  # 10 minutes
JANITOR_INTERVAL_SECONDS = 600  # 10 minutes
FILE_MAX_AGE_SECONDS = 1800  # 30 minutes
MAX_PLAYLIST_ITEMS = 50

executor = ThreadPoolExecutor(max_workers=3)

# In-memory TTL cache for URL analysis
_analyze_cache: Dict[str, tuple[float, Dict[str, Any]]] = {}
_cache_lock = threading.Lock()

# In-memory task registry & WebSocket subscriber queues
_tasks: Dict[str, Dict[str, Any]] = {}
_tasks_lock = threading.Lock()
_ws_subscribers: Dict[str, List[asyncio.Queue]] = {}
_main_loop: Optional[asyncio.AbstractEventLoop] = None

# Preview mux recipe cache and per-preview async locks
_preview_recipes: Dict[str, Dict[str, Any]] = {}
_preview_locks: Dict[str, asyncio.Lock] = {}
_preview_meta_lock = threading.Lock()


class YtdlpCaptureLogger:
    """Captures yt-dlp error lines while silencing noisy terminal output."""

    def __init__(self) -> None:
        self.last_error: str = ""

    def debug(self, msg: str) -> None:
        pass

    def info(self, msg: str) -> None:
        pass

    def warning(self, msg: str) -> None:
        pass

    def error(self, msg: str) -> None:
        self.last_error = strip_ansi(msg)


class AnalyzeRequest(BaseModel):
    url: str = Field(..., min_length=4, max_length=2048)


class SingleDownloadRequest(BaseModel):
    url: str = Field(..., min_length=4, max_length=2048)
    mode: str = Field(..., pattern="^(video|mp3|audio)$")
    format_id: Optional[str] = Field(default=None, max_length=64)
    acodec: Optional[str] = Field(default=None, max_length=64)
    audio_bitrate: Optional[str] = Field(default="192", pattern="^(320|192|128|native_m4a)$")
    start_time: Optional[float] = Field(default=0.0, ge=0.0)
    end_time: Optional[float] = Field(default=None, ge=0.0)
    total_duration: Optional[float] = Field(default=None, ge=0.0)
    title: Optional[str] = Field(default=None, max_length=300)


class BatchItem(BaseModel):
    url: str = Field(..., min_length=4, max_length=2048)
    title: Optional[str] = Field(default="Video", max_length=300)


class BatchDownloadRequest(BaseModel):
    items: List[BatchItem] = Field(..., min_length=1, max_length=50)
    mode: str = Field(..., pattern="^(mp4|mp3)$")
    playlist_title: Optional[str] = Field(default="DownAll_Playlist", max_length=200)


def strip_ansi(text: Optional[str]) -> str:
    if not text:
        return ""
    return ANSI_ESCAPE_RE.sub("", str(text)).strip()


def sanitize_filename(name: Optional[str], fallback: str = "download") -> str:
    raw = (name or "").strip()
    cleaned = SAFE_FILENAME_RE.sub("", raw).strip(" ._-")
    cleaned = re.sub(r"\s+", " ", cleaned)[:80].strip()
    return cleaned if cleaned else fallback


def format_duration(seconds: Optional[float]) -> str:
    if seconds is None or seconds < 0:
        return "00:00"
    total = int(round(seconds))
    hrs, rem = divmod(total, 3600)
    mins, secs = divmod(rem, 60)
    if hrs > 0:
        return f"{hrs:02d}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"


def format_bytes_label(num_bytes: Optional[int], fallback: str = "Size varies") -> str:
    if not num_bytes or num_bytes <= 0:
        return fallback
    kb = num_bytes / 1024.0
    mb = kb / 1024.0
    if mb >= 1024.0:
        return f"~{mb / 1024.0:.2f} GB"
    if mb >= 1.0:
        return f"~{mb:.1f} MB"
    return f"~{max(1, round(kb))} KB"


def format_speed(speed_bps: Optional[float], fallback_str: Optional[str] = None) -> str:
    if speed_bps is not None and speed_bps > 0:
        mb_s = speed_bps / (1024 * 1024)
        if mb_s >= 1.0:
            return f"{mb_s:.1f} MB/s"
        kb_s = speed_bps / 1024
        return f"{kb_s:.0f} KB/s"
    cleaned = strip_ansi(fallback_str)
    if cleaned and "Unknown" not in cleaned:
        return cleaned.replace("MiB/s", "MB/s").replace("KiB/s", "KB/s")
    return "-- MB/s"


def format_eta(eta_sec: Optional[float], fallback_str: Optional[str] = None) -> str:
    if eta_sec is not None and eta_sec >= 0:
        return format_duration(eta_sec)
    cleaned = strip_ansi(fallback_str)
    if cleaned and "Unknown" not in cleaned:
        return cleaned
    return "--:--"


def format_eta_text(eta_sec: Optional[float], fallback_str: Optional[str] = None) -> str:
    if eta_sec is not None and eta_sec >= 0:
        sec = int(round(eta_sec))
        if sec < 60:
            return f"{sec}s left"
        mins, rem = divmod(sec, 60)
        if mins < 60:
            return f"{mins}m {rem}s left"
        hrs, rem_m = divmod(mins, 60)
        return f"{hrs}h {rem_m}m left"
    cleaned = strip_ansi(fallback_str)
    if cleaned and "Unknown" not in cleaned:
        return f"{cleaned} left"
    return "--"


def _check_ssrf_hostname(raw_url: str, allowlist: tuple[str, ...]) -> tuple[urllib.parse.ParseResult, str]:
    url = raw_url.strip()
    if not url:
        raise HTTPException(status_code=400, detail="Please enter a media URL.")

    try:
        parsed = urllib.parse.urlparse(url)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid URL format.")

    if parsed.scheme.lower() not in ("http", "https"):
        raise HTTPException(
            status_code=400,
            detail="Only http and https URLs are allowed.",
        )

    hostname = (parsed.hostname or "").lower().rstrip(".")
    if not hostname:
        raise HTTPException(status_code=400, detail="URL is missing a valid domain name.")

    if hostname in ("localhost", "localhost.localdomain"):
        raise HTTPException(status_code=400, detail="Local and private network URLs are blocked.")
    try:
        ipaddress.ip_address(hostname)
        raise HTTPException(status_code=400, detail="Direct IP address URLs are blocked.")
    except ValueError:
        pass

    matched_domain = None
    for domain in allowlist:
        if hostname == domain or hostname.endswith("." + domain):
            matched_domain = domain
            break

    if not matched_domain:
        raise HTTPException(
            status_code=400,
            detail="Unsupported domain. Allowed platforms: YouTube, Instagram, and Facebook.",
        )

    return parsed, matched_domain


def validate_and_normalize_url(raw_url: str) -> tuple[str, str]:
    """
    Strictly validates URL scheme and hostname against an explicit allowlist
    to prevent SSRF, local network probing, and non-HTTP schemes.
    Returns (normalized_url, platform_name).
    """
    parsed, matched_domain = _check_ssrf_hostname(raw_url, ALLOWED_DOMAINS)

    if matched_domain in ("youtube.com", "youtu.be"):
        platform = "YouTube"
    elif matched_domain == "instagram.com":
        platform = "Instagram"
    else:
        platform = "Facebook"

    query_pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    tracking_keys = {"si", "igsh", "igshid", "fbclid", "utm_source", "utm_medium", "utm_campaign"}
    filtered_pairs = [(k, v) for k, v in query_pairs if k.lower() not in tracking_keys]
    clean_query = urllib.parse.urlencode(filtered_pairs)
    normalized = urllib.parse.urlunparse(
        (
            parsed.scheme.lower(),
            parsed.netloc.lower(),
            parsed.path,
            parsed.params,
            clean_query,
            "",
        )
    )
    return normalized, platform


def validate_preview_url(raw_url: str) -> tuple[str, str]:
    """
    Validates CDN media URLs for GET /api/preview against the CDN allowlist.
    Returns (clean_url, referer_header).
    """
    _, matched_domain = _check_ssrf_hostname(raw_url, ALLOWED_PREVIEW_DOMAINS)
    if matched_domain in ("googlevideo.com", "youtube.com"):
        referer = "https://www.youtube.com/"
    elif matched_domain in ("cdninstagram.com", "instagram.com"):
        referer = "https://www.instagram.com/"
    else:
        referer = "https://www.facebook.com/"
    return raw_url.strip(), referer


def map_ytdlp_error(exc: Exception) -> str:
    msg = strip_ansi(str(exc)).lower()
    if any(k in msg for k in ("private", "login", "sign in", "cookies", "authentication", "logged-in")):
        return "This media is private or requires login authentication on the source platform."
    if "age" in msg and ("restrict" in msg or "confirm" in msg or "verify" in msg):
        return "This content is age-restricted by the source platform."
    if any(k in msg for k in ("geo", "not available in your country", "country")):
        return "This media is geo-blocked in your current region."
    if any(k in msg for k in ("unavailable", "removed", "deleted", "does not exist", "copyright", "terminated")):
        return "This media is unavailable or has been removed."
    if any(k in msg for k in ("429", "too many requests", "rate limit")):
        return "Rate limited by the source platform. Please wait a moment and try again."
    if any(k in msg for k in ("unsupported url", "no video formats", "unable to extract")):
        return "Could not extract playable media from this URL. Verify the link is a public video, reel, or playlist."
    return "Failed to process this link. Ensure it points to a public YouTube, Instagram, or Facebook video or playlist."


def validate_task_uuid(task_id: str) -> uuid.UUID:
    try:
        return uuid.UUID(task_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid task identifier.")


def get_safe_task_dir(task_id: str) -> Path:
    parsed = validate_task_uuid(task_id)
    downloads_root = DOWNLOADS_DIR.resolve()
    task_dir = (downloads_root / str(parsed)).resolve()
    if not task_dir.is_relative_to(downloads_root) or task_dir == downloads_root:
        raise HTTPException(status_code=400, detail="Invalid task path.")
    return task_dir


def cleanup_task_dir(task_dir: Path) -> None:
    try:
        if task_dir.exists() and task_dir.is_dir():
            shutil.rmtree(task_dir, ignore_errors=True)
            logger.info("Cleaned up task directory: %s", task_dir.name)
    except Exception as exc:
        logger.warning("Cleanup warning for %s: %s", task_dir, exc)


def _publish_task_update(task_id: str, snapshot: Dict[str, Any]) -> None:
    if _main_loop is None or _main_loop.is_closed():
        return

    def _enqueue() -> None:
        queues = _ws_subscribers.get(task_id, [])
        for q in list(queues):
            try:
                q.put_nowait(snapshot)
            except asyncio.QueueFull:
                pass

    _main_loop.call_soon_threadsafe(_enqueue)


def _build_snapshot(state: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "status": state["status"],
        "percent": round(float(state.get("percent", 0.0)), 1),
        "speed": state.get("speed", "-- MB/s"),
        "speed_text": state.get("speed_text", state.get("speed", "-- MB/s")),
        "eta": state.get("eta", "--:--"),
        "eta_text": state.get("eta_text", "--"),
        "current_item": state.get("current_item", 1),
        "total_items": state.get("total_items", 1),
        "filename": state.get("filename", ""),
        "message": state.get("message", ""),
        "failed_items": list(state.get("failed_items", [])),
    }


def update_task_state(task_id: str, **updates: Any) -> Dict[str, Any]:
    with _tasks_lock:
        state = _tasks.get(task_id)
        if state is None:
            return {}
        state.update(updates)
        state["updated_at"] = time.time()
        snapshot = _build_snapshot(state)
    _publish_task_update(task_id, snapshot)
    return snapshot


def get_task_snapshot(task_id: str) -> Optional[Dict[str, Any]]:
    with _tasks_lock:
        state = _tasks.get(task_id)
        if state is None:
            return None
        return _build_snapshot(state)


def _normalize_codec_name(vcodec: Optional[str]) -> str:
    if not vcodec or vcodec == "none":
        return "Unknown"
    vc = vcodec.lower()
    if vc.startswith("av01") or "av1" in vc:
        return "AV1"
    if vc.startswith("vp9") or vc.startswith("vp09"):
        return "VP9"
    if vc.startswith("avc1") or "h264" in vc:
        return "H.264"
    if vc.startswith("hev1") or vc.startswith("hvc1") or "hevc" in vc or "h265" in vc:
        return "H.265"
    return vcodec.split(".")[0].upper()


def _codec_preference_rank(codec_label: str, ext: Optional[str]) -> int:
    rank = 0
    if codec_label == "H.264":
        rank += 30
    elif codec_label == "VP9":
        rank += 20
    elif codec_label == "AV1":
        rank += 10
    if ext == "mp4":
        rank += 5
    return rank


def _resolution_bucket(width: Optional[int], height: Optional[int], fps: Optional[float]) -> Optional[tuple[str, str, int, int]]:
    if not height and not width:
        return None
    if width and height:
        effective_height = min(width, height)
    else:
        effective_height = height or width or 0

    fps_val = int(round(fps)) if fps else 30

    if effective_height >= 2000:
        return ("2160p", "2160p 4K UHD", 2160, fps_val)
    if effective_height >= 1350:
        return ("1440p", "1440p QHD", 1440, fps_val)
    if effective_height >= 1000:
        if fps_val >= 50:
            return ("1080p60", "1080p60 Full HD", 1080, fps_val)
        return ("1080p", "1080p Full HD", 1080, fps_val)
    if effective_height >= 680:
        return ("720p", "720p HD", 720, fps_val)
    if effective_height >= 450:
        return ("480p", "480p SD", 480, fps_val)
    if effective_height >= 340:
        return ("360p", "360p Data Saver", 360, fps_val)
    if effective_height >= 220:
        return ("240p", "240p Low", 240, fps_val)
    if effective_height > 0:
        return ("144p", "144p Lite", 144, fps_val)
    return None


def _estimate_size_bytes(fmt: Dict[str, Any], duration: Optional[float]) -> Optional[int]:
    size_bytes = fmt.get("filesize") or fmt.get("filesize_approx")
    if not size_bytes and duration and fmt.get("tbr"):
        size_bytes = (float(fmt["tbr"]) * 1000.0 / 8.0) * float(duration)
    if size_bytes and size_bytes > 0:
        if fmt.get("acodec") == "none" and duration:
            size_bytes += (128000.0 / 8.0) * float(duration)
        return int(round(float(size_bytes)))
    return None


def _pick_best_thumbnail(info: Dict[str, Any]) -> str:
    thumbs = info.get("thumbnails") or []
    best_url = ""
    best_score = -1
    for t in thumbs:
        t_url = t.get("url")
        if not t_url:
            continue
        w = t.get("width") or 0
        h = t.get("height") or 0
        score = w * h if (w and h) else (t.get("preference") or 0)
        if score >= best_score:
            best_score = score
            best_url = t_url
    return best_url or info.get("thumbnail") or ""


def _pick_preview_streams(info: Dict[str, Any], platform: str) -> tuple[str, Optional[Dict[str, Any]]]:
    """
    Chooses the fastest playable preview source WITH BOTH video and audio.
    Returns ("proxy", {"url": ...}) if a combined progressive H.264/AAC MP4 exists,
    or ("mux", recipe_dict) when video and audio are split (YouTube / Instagram DASH)
    or when the video uses VP9/AV1/HLS so FFmpeg can mux a browser-playable MP4.
    """
    formats = info.get("formats") or []
    combined_candidates = []
    video_candidates = []
    audio_candidates = []

    for f in formats:
        vcodec = f.get("vcodec")
        acodec = f.get("acodec")
        f_url = f.get("url")
        proto = (f.get("protocol") or "").lower()
        if not f_url:
            continue
        ext = (f.get("ext") or "").lower()
        has_v = bool(vcodec and vcodec != "none")
        has_a = bool(acodec and acodec != "none")
        is_direct_http = proto in ("", "http", "https")

        if has_v and has_a and is_direct_http and ext == "mp4":
            vc = vcodec.lower()
            height = f.get("height") or 0
            codec_score = 100 if ("avc1" in vc or "h264" in vc) else 10
            res_score = 60 if 300 <= height <= 720 else (40 if 0 < height < 300 else 20)
            combined_candidates.append((codec_score + res_score, f))
        elif has_v and ext != "mhtml":
            vc = vcodec.lower()
            height = f.get("height") or 0
            http_score = 500 if is_direct_http else 50
            codec_score = 200 if ("avc1" in vc or "h264" in vc) else 20
            ext_score = 50 if ext == "mp4" else 10
            if height == 360:
                res_score = 60
            elif height == 480:
                res_score = 55
            elif height == 240:
                res_score = 45
            elif height == 720:
                res_score = 40
            elif 0 < height <= 720:
                res_score = 30
            else:
                res_score = 5
            video_candidates.append((http_score + codec_score + ext_score + res_score, f))
        elif has_a and not has_v:
            ac = acodec.lower()
            http_score = 500 if is_direct_http else 50
            codec_score = 200 if ("mp4a" in ac or "aac" in ac or ext == "m4a") else 30
            abr = int(f.get("abr") or f.get("tbr") or 0)
            # Prefer moderate bitrate (~128k) for instant preview muxing
            abr_score = 50 if 60 <= abr <= 160 else 20
            audio_candidates.append((http_score + codec_score + abr_score, f))

    if combined_candidates:
        combined_candidates.sort(key=lambda x: x[0], reverse=True)
        best = combined_candidates[0][1]
        return ("proxy", {"url": best["url"]})

    if video_candidates:
        video_candidates.sort(key=lambda x: x[0], reverse=True)
        best_v = video_candidates[0][1]
        best_a = None
        if audio_candidates:
            audio_candidates.sort(key=lambda x: x[0], reverse=True)
            best_a = audio_candidates[0][1]

        vc = (best_v.get("vcodec") or "").lower()
        ac = (best_a.get("acodec") or "").lower() if best_a else ""
        is_h264 = "avc1" in vc or "h264" in vc
        is_aac = (not best_a) or ("mp4a" in ac or "aac" in ac or (best_a.get("ext") or "").lower() == "m4a")

        headers = dict(best_v.get("http_headers") or {})
        if not headers.get("Referer"):
            if platform == "YouTube":
                headers["Referer"] = "https://www.youtube.com/"
            elif platform == "Instagram":
                headers["Referer"] = "https://www.instagram.com/"
            else:
                headers["Referer"] = "https://www.facebook.com/"

        return (
            "mux",
            {
                "video_url": best_v["url"],
                "audio_url": best_a["url"] if best_a else "",
                "can_stream_copy": is_h264 and is_aac,
                "duration": float(info.get("duration") or 0.0),
                "headers": headers,
                "created_at": time.time(),
            },
        )

    return ("none", None)


def _extract_formats(info: Dict[str, Any]) -> List[Dict[str, Any]]:
    raw_formats = info.get("formats") or []
    duration = info.get("duration")
    buckets: Dict[str, tuple[int, Dict[str, Any]]] = {}

    for f in raw_formats:
        vcodec = f.get("vcodec")
        if not vcodec or vcodec == "none":
            continue
        ext = (f.get("ext") or "").lower()
        if ext in ("mhtml", "3gp"):
            continue
        bucket = _resolution_bucket(f.get("width"), f.get("height"), f.get("fps"))
        if not bucket:
            bucket = ("Source", "Standard MP4", 720, int(round(f.get("fps") or 30)))

        label, quality_label, tier_height, fps_val = bucket
        codec_label = _normalize_codec_name(vcodec)
        pref_score = _codec_preference_rank(codec_label, ext)
        tbr = f.get("tbr") or 0
        score = pref_score * 10000 + int(tbr)

        existing = buckets.get(label)
        if existing is None or score > existing[0]:
            size_bytes = _estimate_size_bytes(f, duration)
            size_mb = round(size_bytes / (1024.0 * 1024.0), 1) if size_bytes else None
            size_label = format_bytes_label(size_bytes)
            buckets[label] = (
                score,
                {
                    "format_id": str(f.get("format_id")),
                    "resolution": label,
                    "quality_label": quality_label,
                    "height": tier_height,
                    "fps": fps_val,
                    "codec": codec_label,
                    "vcodec": vcodec,
                    "acodec": f.get("acodec") or "none",
                    "ext": ext or "mp4",
                    "filesize_bytes": size_bytes or 0,
                    "filesize_mb": size_mb,
                    "filesize_label": size_label,
                    "recommended": False,
                    "type": "video",
                },
            )

    order_priority = {
        "2160p": 10,
        "1440p": 9,
        "1080p60": 8,
        "1080p": 7,
        "720p": 6,
        "480p": 5,
        "360p": 4,
        "240p": 3,
        "144p": 2,
        "Source": 1,
    }
    parsed = [entry[1] for entry in buckets.values()]
    parsed.sort(key=lambda item: order_priority.get(item["resolution"], 0), reverse=True)

    recommended_set = False
    for target in ("1080p", "1080p60", "720p", "480p", "360p", "240p", "144p", "Source"):
        for item in parsed:
            if item["resolution"] == target:
                item["recommended"] = True
                recommended_set = True
                break
        if recommended_set:
            break
    if not recommended_set and parsed:
        parsed[0]["recommended"] = True

    return parsed


def _extract_audio_formats(info: Dict[str, Any]) -> List[Dict[str, Any]]:
    duration = float(info.get("duration") or 0.0)
    raw_formats = info.get("formats") or []

    # Find best native M4A audio stream size if available
    best_m4a_bytes = 0
    best_any_audio_bytes = 0
    for f in raw_formats:
        vcodec = f.get("vcodec")
        acodec = f.get("acodec")
        if vcodec not in (None, "none") or not acodec or acodec == "none":
            continue
        sb = f.get("filesize") or f.get("filesize_approx")
        if not sb and duration > 0 and f.get("tbr"):
            sb = (float(f["tbr"]) * 1000.0 / 8.0) * duration
        if sb and sb > best_any_audio_bytes:
            best_any_audio_bytes = int(round(float(sb)))
        if (f.get("ext") or "").lower() == "m4a" and sb and sb > best_m4a_bytes:
            best_m4a_bytes = int(round(float(sb)))

    if not best_m4a_bytes:
        best_m4a_bytes = best_any_audio_bytes or (int(round((128000.0 / 8.0) * duration)) if duration > 0 else 0)

    def _mp3_bytes(kbps: int) -> int:
        if duration > 0:
            return int(round((kbps * 1000.0 / 8.0) * duration))
        return best_any_audio_bytes

    tiers = [
        ("320", "Studio Master MP3", "320 kbps • Embedded ID3 cover art", "MP3", "320 kbps", _mp3_bytes(320), False),
        ("192", "High Quality MP3", "192 kbps • Embedded ID3 cover art", "MP3", "192 kbps", _mp3_bytes(192), True),
        ("128", "Standard MP3", "128 kbps • Embedded ID3 cover art", "MP3", "128 kbps", _mp3_bytes(128), False),
        ("native_m4a", "Original M4A", "Direct AAC stream • Instant, zero re-encoding", "M4A", "Direct AAC", best_m4a_bytes, False),
    ]

    result = []
    for key, label, sublabel, codec, bitrate, size_bytes, rec in tiers:
        size_mb = round(size_bytes / (1024.0 * 1024.0), 1) if size_bytes > 0 else None
        result.append(
            {
                "id": key,
                "audio_bitrate": key,
                "label": label,
                "sublabel": sublabel,
                "codec": codec,
                "bitrate": bitrate,
                "filesize_bytes": size_bytes,
                "filesize_mb": size_mb,
                "filesize_label": format_bytes_label(size_bytes, fallback=bitrate),
                "recommended": rec,
                "type": "audio",
            }
        )
    return result


def _build_playlist_item_url(entry: Dict[str, Any], platform: str) -> str:
    raw_url = entry.get("webpage_url") or entry.get("url") or ""
    if raw_url.startswith("http://") or raw_url.startswith("https://"):
        return raw_url
    vid_id = entry.get("id") or raw_url
    if platform == "YouTube" and vid_id:
        return f"https://www.youtube.com/watch?v={vid_id}"
    return raw_url


def _analyze_sync(normalized_url: str, platform: str) -> Dict[str, Any]:
    ydl_logger = YtdlpCaptureLogger()
    parsed = urllib.parse.urlparse(normalized_url)
    is_yt_playlist_url = platform == "YouTube" and (
        "/playlist" in parsed.path.lower() or "list=" in parsed.query.lower()
    )

    ydl_opts: Dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "ignoreerrors": True,
        "geo_bypass": True,
        "extract_flat": "in_playlist",
        "playlistend": MAX_PLAYLIST_ITEMS,
        "socket_timeout": 10,
        "extractor_retries": 1,
        "logger": ydl_logger,
    }

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(normalized_url, download=False)

    if not info:
        if ydl_logger.last_error:
            raise yt_dlp.utils.DownloadError(ydl_logger.last_error)
        raise ValueError("Unable to extract media information.")

    if info.get("_type") == "playlist":
        entries = info.get("entries") or []
        items = []
        for idx, entry in enumerate(entries[:MAX_PLAYLIST_ITEMS], start=1):
            if not entry:
                continue
            item_url = _build_playlist_item_url(entry, platform)
            if not item_url:
                continue
            dur = entry.get("duration")
            thumb = _pick_best_thumbnail(entry)
            if not thumb and platform == "YouTube" and entry.get("id"):
                thumb = f"https://i.ytimg.com/vi/{entry['id']}/hqdefault.jpg"
            items.append(
                {
                    "index": idx,
                    "title": entry.get("title") or f"Track {idx}",
                    "duration": dur,
                    "duration_str": format_duration(dur),
                    "thumbnail": thumb,
                    "url": item_url,
                }
            )

        if not items:
            raise ValueError("Playlist contains no accessible items.")

        playlist_thumb = _pick_best_thumbnail(info) or (items[0]["thumbnail"] if items else "")
        return {
            "is_playlist": True,
            "platform": platform,
            "url": normalized_url,
            "title": info.get("title") or "Untitled Playlist",
            "uploader": info.get("uploader") or info.get("channel") or platform,
            "thumbnail": playlist_thumb,
            "thumbnail_url": playlist_thumb,
            "item_count": len(items),
            "items": items,
        }

    # Single video response
    duration = info.get("duration")
    video_formats = _extract_formats(info)
    audio_formats = _extract_audio_formats(info)
    preview_kind, preview_data = _pick_preview_streams(info, platform)
    thumbnail = _pick_best_thumbnail(info)

    proxied_preview_url = ""
    if preview_kind == "proxy" and preview_data:
        proxied_preview_url = f"/api/preview?url={urllib.parse.quote(preview_data['url'], safe='')}"
    elif preview_kind == "mux" and preview_data:
        preview_id = hashlib.sha256(normalized_url.encode("utf-8")).hexdigest()[:16]
        with _preview_meta_lock:
            _preview_recipes[preview_id] = preview_data
        proxied_preview_url = f"/api/preview-mux/{preview_id}"

    default_audio = next((a for a in audio_formats if a["id"] == "192"), audio_formats[0])

    return {
        "is_playlist": False,
        "platform": platform,
        "url": normalized_url,
        "title": info.get("title") or "Untitled Media",
        "uploader": info.get("uploader") or info.get("channel") or platform,
        "duration": float(duration) if duration else 0.0,
        "duration_str": format_duration(duration),
        "thumbnail": thumbnail,
        "thumbnail_url": thumbnail,
        "preview_url": proxied_preview_url,
        "video_formats": video_formats,
        "formats": video_formats,
        "audio_formats": audio_formats,
        "audio_option": {
            "id": "mp3",
            "label": "MP3 Audio (192 kbps) - ID3 Metadata & Cover Art",
            "codec": "MP3",
            "bitrate": "192 kbps",
            "filesize_bytes": default_audio["filesize_bytes"],
            "filesize_mb": default_audio["filesize_mb"],
            "filesize_label": default_audio["filesize_label"],
        },
    }


def _find_output_file(
    directory: Path,
    exclude_exts: tuple[str, ...] = (".part", ".ytdl", ".jpg", ".jpeg", ".png", ".webp", ".aria2"),
) -> Optional[Path]:
    candidates = [
        p
        for p in directory.iterdir()
        if p.is_file() and not p.name.endswith(exclude_exts) and not p.name.startswith(".")
    ]
    if not candidates:
        return None
    candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return candidates[0]


def _apply_fast_ffmpeg_trim(
    src_path: Path,
    dst_path: Path,
    start_sec: float,
    end_sec: float,
    is_audio: bool,
    audio_bitrate: str,
) -> None:
    """
    Trims media using -ss and -to BEFORE -i with zero-reencode -c copy first,
    falling back to fast re-encoding only if stream copy fails.
    """
    ss = f"{start_sec:.3f}"
    to = f"{end_sec:.3f}"

    copy_cmd = [
        "ffmpeg",
        "-y",
        "-ss", ss,
        "-to", to,
        "-i", str(src_path),
        "-map", "0",
        "-c", "copy",
        "-avoid_negative_ts", "make_zero",
        str(dst_path),
    ]
    res = subprocess.run(copy_cmd, capture_output=True, text=True)
    if res.returncode == 0 and dst_path.exists() and dst_path.stat().st_size > 1024:
        return

    logger.info("Stream-copy trim fell back to re-encode for %s", src_path.name)
    if dst_path.exists():
        dst_path.unlink(missing_ok=True)

    if is_audio:
        if dst_path.suffix.lower() == ".mp3":
            br = audio_bitrate if audio_bitrate in ("320", "192", "128") else "192"
            fb_cmd = [
                "ffmpeg",
                "-y",
                "-ss", ss,
                "-to", to,
                "-i", str(src_path),
                "-map", "0:a",
                "-map", "0:v?",
                "-c:a", "libmp3lame",
                "-b:a", f"{br}k",
                "-c:v", "copy",
                "-disposition:v:0", "attached_pic",
                "-avoid_negative_ts", "make_zero",
                str(dst_path),
            ]
        else:
            fb_cmd = [
                "ffmpeg",
                "-y",
                "-ss", ss,
                "-to", to,
                "-i", str(src_path),
                "-map", "0:a",
                "-map", "0:v?",
                "-c:a", "aac",
                "-b:a", "192k",
                "-c:v", "copy",
                "-disposition:v:0", "attached_pic",
                "-avoid_negative_ts", "make_zero",
                str(dst_path),
            ]
    else:
        fb_cmd = [
            "ffmpeg",
            "-y",
            "-ss", ss,
            "-to", to,
            "-i", str(src_path),
            "-c:v", "libx264",
            "-preset", "ultrafast",
            "-crf", "23",
            "-c:a", "aac",
            "-avoid_negative_ts", "make_zero",
            str(dst_path),
        ]

    fb_res = subprocess.run(fb_cmd, capture_output=True, text=True)
    if fb_res.returncode != 0 or not dst_path.exists() or dst_path.stat().st_size == 0:
        raise RuntimeError("FFmpeg trimming failed for the selected time range.")


def _apply_speed_download_opts(ydl_opts: Dict[str, Any]) -> None:
    ydl_opts["concurrent_fragment_downloads"] = 8
    ydl_opts["buffersize"] = 1024 * 64
    ydl_opts["http_chunk_size"] = 10485760
    ydl_opts["socket_timeout"] = 15
    if shutil.which("aria2c"):
        ydl_opts["external_downloader"] = "aria2c"
        ydl_opts["external_downloader_args"] = {"aria2c": ["-x", "16", "-s", "16", "-k", "1M"]}


def _run_single_download(task_id: str, req: SingleDownloadRequest, normalized_url: str) -> None:
    task_dir = get_safe_task_dir(task_id)
    task_dir.mkdir(parents=True, exist_ok=True)
    safe_base = sanitize_filename(req.title, fallback="downall_media")
    ydl_logger = YtdlpCaptureLogger()

    update_task_state(
        task_id,
        status="starting",
        percent=0.0,
        speed="-- MB/s",
        speed_text="-- MB/s",
        eta="--:--",
        eta_text="--",
        current_item=1,
        total_items=1,
        message="Fetching ultra-fast streams...",
    )

    def progress_hook(d: Dict[str, Any]) -> None:
        st = d.get("status")
        if st == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            downloaded = d.get("downloaded_bytes") or 0
            if total > 0:
                pct = min(98.0, max(0.0, (downloaded / total) * 100.0))
            else:
                pct_str = strip_ansi(d.get("_percent_str")).replace("%", "").strip()
                try:
                    pct = min(98.0, max(0.0, float(pct_str)))
                except ValueError:
                    pct = 0.0

            speed_val = format_speed(d.get("speed"), d.get("_speed_str"))
            eta_val = format_eta(d.get("eta"), d.get("_eta_str"))
            eta_txt = format_eta_text(d.get("eta"), d.get("_eta_str"))
            update_task_state(
                task_id,
                status="downloading",
                percent=pct,
                speed=speed_val,
                speed_text=speed_val,
                eta=eta_val,
                eta_text=eta_txt,
                message="Downloading streams at max speed...",
            )
        elif st == "finished":
            update_task_state(
                task_id,
                status="processing",
                percent=98.5,
                speed="-- MB/s",
                speed_text="-- MB/s",
                eta="00:01",
                eta_text="1s left",
                message="Processing media...",
            )

    def postprocessor_hook(d: Dict[str, Any]) -> None:
        if d.get("status") in ("started", "processing"):
            pp_name = d.get("postprocessor") or "FFmpeg"
            if "Thumbnail" in pp_name or "Metadata" in pp_name:
                msg = "Embedding cover art..."
            elif "ExtractAudio" in pp_name:
                msg = "Encoding high-bitrate audio..."
            else:
                msg = "Merging video and audio..."
            update_task_state(
                task_id,
                status="processing",
                percent=99.0,
                speed="-- MB/s",
                speed_text="-- MB/s",
                eta="00:01",
                eta_text="1s left",
                message=msg,
            )

    ydl_opts: Dict[str, Any] = {
        "outtmpl": str(task_dir / "raw_%(id)s.%(ext)s"),
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "logger": ydl_logger,
        "progress_hooks": [progress_hook],
        "postprocessor_hooks": [postprocessor_hook],
    }
    _apply_speed_download_opts(ydl_opts)

    is_audio = req.mode in ("mp3", "audio")
    audio_bitrate = req.audio_bitrate or "192"

    if is_audio:
        if audio_bitrate == "native_m4a":
            ydl_opts["format"] = "bestaudio[ext=m4a]/bestaudio/best"
            ydl_opts["writethumbnail"] = True
            ydl_opts["postprocessors"] = [
                {"key": "FFmpegThumbnailsConvertor", "format": "jpg"},
                {"key": "FFmpegMetadata", "add_metadata": True},
                {"key": "EmbedThumbnail"},
            ]
        else:
            quality = audio_bitrate if audio_bitrate in ("320", "192", "128") else "192"
            ydl_opts["format"] = "bestaudio/best"
            ydl_opts["writethumbnail"] = True
            ydl_opts["postprocessors"] = [
                {"key": "FFmpegThumbnailsConvertor", "format": "jpg"},
                {"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": quality},
                {"key": "FFmpegMetadata", "add_metadata": True},
                {"key": "EmbedThumbnail"},
            ]
    else:
        fmt_id = (req.format_id or "").strip()
        if fmt_id:
            if req.acodec and req.acodec != "none":
                ydl_opts["format"] = (
                    f"{fmt_id}/bestvideo[ext=mp4]+bestaudio[ext=m4a]/"
                    "bestvideo+bestaudio/best[ext=mp4]/best"
                )
            else:
                ydl_opts["format"] = (
                    f"{fmt_id}+bestaudio[ext=m4a]/{fmt_id}+bestaudio/"
                    "bestvideo[ext=mp4]+bestaudio[ext=m4a]/bestvideo+bestaudio/best[ext=mp4]/best"
                )
        else:
            ydl_opts["format"] = "bestvideo[ext=mp4]+bestaudio[ext=m4a]/bestvideo+bestaudio/best[ext=mp4]/best"
        ydl_opts["merge_output_format"] = "mp4"

    # Determine whether trimming is requested
    start_val = float(req.start_time or 0.0)
    total_dur = float(req.total_duration or 0.0)
    end_val = req.end_time
    apply_trim = False
    if start_val > 0.5:
        apply_trim = True
    elif total_dur > 0 and end_val is not None and end_val < (total_dur - 0.5):
        apply_trim = True

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(normalized_url, download=True)

        extracted_title = sanitize_filename(
            (info or {}).get("title") or req.title,
            fallback=safe_base,
        )
        out_file = _find_output_file(task_dir)
        if not out_file or not out_file.exists():
            raise RuntimeError(ydl_logger.last_error or "Output file was not produced after processing.")

        ext = out_file.suffix.lower()
        if not ext:
            if is_audio:
                ext = ".m4a" if audio_bitrate == "native_m4a" else ".mp3"
            else:
                ext = ".mp4"

        if not is_audio and ext in (".m4a", ".mp3", ".opus", ".aac", ".ogg", ".wav"):
            raise RuntimeError("Source platform returned audio-only for a video request. Try another quality option.")

        if apply_trim:
            effective_end = (
                float(end_val)
                if (end_val is not None and end_val > start_val)
                else (total_dur if total_dur > start_val else start_val + 10.0)
            )
            if effective_end <= start_val:
                effective_end = start_val + 1.0

            update_task_state(
                task_id,
                status="processing",
                percent=99.2,
                speed="-- MB/s",
                speed_text="-- MB/s",
                eta="00:01",
                eta_text="1s left",
                message="Trimming clip...",
            )
            trimmed_path = task_dir / f"trimmed_{uuid.uuid4().hex[:8]}{ext}"
            _apply_fast_ffmpeg_trim(out_file, trimmed_path, start_val, effective_end, is_audio, audio_bitrate)
            out_file.unlink(missing_ok=True)
            out_file = trimmed_path

        final_name = f"{extracted_title}{ext}"
        final_path = task_dir / final_name
        if out_file != final_path:
            if final_path.exists():
                final_path.unlink()
            out_file.rename(final_path)

        with _tasks_lock:
            if task_id in _tasks:
                _tasks[task_id]["file_path"] = str(final_path)
                _tasks[task_id]["filename"] = final_name

        update_task_state(
            task_id,
            status="completed",
            percent=100.0,
            speed="-- MB/s",
            speed_text="-- MB/s",
            eta="00:00",
            eta_text="Ready",
            filename=final_name,
            message="Ready!",
        )
    except Exception as exc:
        logger.error("Task %s failed: %s", task_id, exc)
        user_msg = map_ytdlp_error(exc) if isinstance(exc, yt_dlp.utils.DownloadError) else str(exc)
        update_task_state(
            task_id,
            status="error",
            percent=0.0,
            speed="-- MB/s",
            speed_text="-- MB/s",
            eta="--:--",
            eta_text="--",
            message=user_msg,
        )


def _run_batch_download(task_id: str, req: BatchDownloadRequest, validated_items: List[tuple[str, str]]) -> None:
    task_dir = get_safe_task_dir(task_id)
    staging_dir = task_dir / "items"
    staging_dir.mkdir(parents=True, exist_ok=True)

    total_items = len(validated_items)
    failed_items: List[Dict[str, str]] = []
    downloaded_files: List[Path] = []

    update_task_state(
        task_id,
        status="starting",
        percent=0.0,
        speed="-- MB/s",
        speed_text="-- MB/s",
        eta="--:--",
        eta_text="--",
        current_item=1,
        total_items=total_items,
        message=f"Fetching ultra-fast streams ({total_items} items)...",
    )

    for idx, (item_url, raw_title) in enumerate(validated_items, start=1):
        item_dir = staging_dir / f"item_{idx:02d}"
        item_dir.mkdir(parents=True, exist_ok=True)
        safe_title = sanitize_filename(raw_title, fallback=f"item_{idx:02d}")
        ydl_logger = YtdlpCaptureLogger()

        def make_progress_hook(current_idx: int, title_label: str):
            def hook(d: Dict[str, Any]) -> None:
                if d.get("status") == "downloading":
                    total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                    downloaded = d.get("downloaded_bytes") or 0
                    if total > 0:
                        item_pct = min(100.0, max(0.0, (downloaded / total) * 100.0))
                    else:
                        pct_str = strip_ansi(d.get("_percent_str")).replace("%", "").strip()
                        try:
                            item_pct = min(100.0, max(0.0, float(pct_str)))
                        except ValueError:
                            item_pct = 0.0

                    overall_pct = min(98.0, ((current_idx - 1) + (item_pct / 100.0)) / total_items * 100.0)
                    sp = format_speed(d.get("speed"), d.get("_speed_str"))
                    et = format_eta(d.get("eta"), d.get("_eta_str"))
                    et_txt = format_eta_text(d.get("eta"), d.get("_eta_str"))
                    update_task_state(
                        task_id,
                        status="downloading",
                        percent=overall_pct,
                        speed=sp,
                        speed_text=sp,
                        eta=et,
                        eta_text=et_txt,
                        current_item=current_idx,
                        total_items=total_items,
                        message=f"Downloading ({current_idx}/{total_items}): {title_label}",
                    )
                elif d.get("status") == "finished":
                    overall_pct = min(98.0, (current_idx / total_items) * 100.0)
                    update_task_state(
                        task_id,
                        status="processing",
                        percent=overall_pct,
                        speed="-- MB/s",
                        speed_text="-- MB/s",
                        eta="--:--",
                        eta_text="--",
                        current_item=current_idx,
                        total_items=total_items,
                        message=f"Processing ({current_idx}/{total_items}): {title_label}",
                    )

            return hook

        ydl_opts: Dict[str, Any] = {
            "outtmpl": str(item_dir / "raw_%(id)s.%(ext)s"),
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "logger": ydl_logger,
            "progress_hooks": [make_progress_hook(idx, safe_title)],
        }
        _apply_speed_download_opts(ydl_opts)

        if req.mode == "mp3":
            ydl_opts["format"] = "bestaudio/best"
            ydl_opts["writethumbnail"] = True
            ydl_opts["postprocessors"] = [
                {"key": "FFmpegThumbnailsConvertor", "format": "jpg"},
                {"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "192"},
                {"key": "FFmpegMetadata", "add_metadata": True},
                {"key": "EmbedThumbnail"},
            ]
        else:
            ydl_opts["format"] = "bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/bestvideo[height<=1080]+bestaudio/best[ext=mp4]/best"
            ydl_opts["merge_output_format"] = "mp4"

        try:
            update_task_state(
                task_id,
                status="downloading",
                current_item=idx,
                total_items=total_items,
                message=f"Starting ({idx}/{total_items}): {safe_title}",
            )
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(item_url, download=True)

            out_file = _find_output_file(item_dir)
            if not out_file or not out_file.exists():
                raise RuntimeError(ydl_logger.last_error or "No output file produced.")

            actual_title = sanitize_filename((info or {}).get("title") or safe_title, fallback=f"item_{idx:02d}")
            ext = out_file.suffix.lower() or (".mp3" if req.mode == "mp3" else ".mp4")
            numbered_name = f"{idx:02d} - {actual_title}{ext}"
            dest_path = staging_dir / numbered_name
            out_file.rename(dest_path)
            downloaded_files.append(dest_path)
        except Exception as exc:
            reason = map_ytdlp_error(exc) if isinstance(exc, yt_dlp.utils.DownloadError) else str(exc)
            logger.warning("Batch %s skipped item %d (%s): %s", task_id, idx, safe_title, exc)
            failed_items.append({"title": raw_title or safe_title, "reason": reason})
        finally:
            shutil.rmtree(item_dir, ignore_errors=True)

    if not downloaded_files:
        shutil.rmtree(staging_dir, ignore_errors=True)
        update_task_state(
            task_id,
            status="error",
            percent=0.0,
            speed="-- MB/s",
            speed_text="-- MB/s",
            eta="--:--",
            eta_text="--",
            current_item=total_items,
            total_items=total_items,
            failed_items=failed_items,
            message="All selected playlist items failed to download (private, restricted, or unavailable).",
        )
        return

    update_task_state(
        task_id,
        status="processing",
        percent=99.0,
        speed="-- MB/s",
        speed_text="-- MB/s",
        eta="00:01",
        eta_text="1s left",
        current_item=total_items,
        total_items=total_items,
        failed_items=failed_items,
        message=f"Bundling {len(downloaded_files)} files into ZIP archive...",
    )

    playlist_base = sanitize_filename(req.playlist_title, fallback="DownAll_Playlist")
    zip_name = f"{playlist_base}_{req.mode.upper()}.zip"
    zip_path = task_dir / zip_name

    try:
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_STORED) as zf:
            for fpath in downloaded_files:
                zf.write(fpath, arcname=fpath.name)
            if failed_items:
                summary_lines = [
                    "DownAll Playlist Download Summary",
                    "================================",
                    f"Completed: {len(downloaded_files)} of {total_items}",
                    f"Skipped / Failed: {len(failed_items)}",
                    "",
                    "Skipped Items:",
                ]
                for fi in failed_items:
                    summary_lines.append(f"- {fi['title']}: {fi['reason']}")
                zf.writestr("download_summary.txt", "\n".join(summary_lines), compress_type=zipfile.ZIP_DEFLATED)

        shutil.rmtree(staging_dir, ignore_errors=True)

        with _tasks_lock:
            if task_id in _tasks:
                _tasks[task_id]["file_path"] = str(zip_path)
                _tasks[task_id]["filename"] = zip_name

        summary_note = (
            f"ZIP ready ({len(downloaded_files)} downloaded, {len(failed_items)} skipped)."
            if failed_items
            else f"Ready! ({len(downloaded_files)} files bundled)"
        )
        update_task_state(
            task_id,
            status="completed",
            percent=100.0,
            speed="-- MB/s",
            speed_text="-- MB/s",
            eta="00:00",
            eta_text="Ready",
            current_item=total_items,
            total_items=total_items,
            filename=zip_name,
            failed_items=failed_items,
            message=summary_note,
        )
    except Exception as exc:
        logger.error("Batch %s ZIP creation failed: %s", task_id, exc)
        update_task_state(
            task_id,
            status="error",
            percent=0.0,
            speed="-- MB/s",
            speed_text="-- MB/s",
            eta="--:--",
            eta_text="--",
            failed_items=failed_items,
            message="Failed to package playlist files into ZIP archive.",
        )


async def _janitor_loop() -> None:
    while True:
        await asyncio.sleep(JANITOR_INTERVAL_SECONDS)
        now = time.time()
        try:
            for entry in DOWNLOADS_DIR.iterdir():
                if entry.name == "_previews":
                    for pfile in entry.iterdir():
                        if pfile.is_file() and (now - pfile.stat().st_mtime) > FILE_MAX_AGE_SECONDS:
                            pfile.unlink(missing_ok=True)
                    continue
                if entry.is_dir():
                    age = now - entry.stat().st_mtime
                    if age > FILE_MAX_AGE_SECONDS:
                        shutil.rmtree(entry, ignore_errors=True)
                        logger.info("Janitor removed expired directory: %s", entry.name)
            with _preview_meta_lock:
                expired_previews = [
                    pid for pid, rec in _preview_recipes.items()
                    if now - rec.get("created_at", now) > FILE_MAX_AGE_SECONDS
                ]
                for pid in expired_previews:
                    _preview_recipes.pop(pid, None)
                    _preview_locks.pop(pid, None)
            with _tasks_lock:
                expired_ids = [
                    tid for tid, data in _tasks.items()
                    if now - data.get("updated_at", now) > FILE_MAX_AGE_SECONDS * 2
                ]
                for tid in expired_ids:
                    _tasks.pop(tid, None)
            with _cache_lock:
                expired_urls = [
                    u for u, (ts, _) in _analyze_cache.items()
                    if now - ts > ANALYZE_CACHE_TTL_SECONDS
                ]
                for u in expired_urls:
                    _analyze_cache.pop(u, None)
        except Exception as exc:
            logger.warning("Janitor pass encountered error: %s", exc)


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _main_loop
    _main_loop = asyncio.get_running_loop()

    ffmpeg_path = shutil.which("ffmpeg")
    if ffmpeg_path:
        logger.info("FFmpeg detected at startup: %s", ffmpeg_path)
    else:
        logger.warning("FFmpeg NOT found in PATH. Merging, trimming, and MP3 conversion will fail.")

    aria2_path = shutil.which("aria2c")
    if aria2_path:
        logger.info("aria2c detected at startup: %s", aria2_path)
    else:
        logger.info("aria2c not found; using yt-dlp native 8-thread concurrent fragments.")

    janitor_task = asyncio.create_task(_janitor_loop())
    yield
    janitor_task.cancel()
    try:
        await janitor_task
    except asyncio.CancelledError:
        pass


app = FastAPI(title="DownAll", version="2.0.0", lifespan=lifespan)


@app.post("/api/analyze")
async def analyze_url(req: AnalyzeRequest) -> Dict[str, Any]:
    normalized_url, platform = validate_and_normalize_url(req.url)

    now = time.time()
    with _cache_lock:
        cached = _analyze_cache.get(normalized_url)
        if cached and (now - cached[0]) < ANALYZE_CACHE_TTL_SECONDS:
            payload = dict(cached[1])
            payload["cached"] = True
            return payload

    loop = asyncio.get_running_loop()
    try:
        result = await loop.run_in_executor(executor, _analyze_sync, normalized_url, platform)
    except HTTPException:
        raise
    except Exception as exc:
        logger.warning("Analyze failed for %s: %s", normalized_url, exc)
        raise HTTPException(status_code=400, detail=map_ytdlp_error(exc))

    with _cache_lock:
        _analyze_cache[normalized_url] = (time.time(), result)

    response_payload = dict(result)
    response_payload["cached"] = False
    return response_payload


@app.get("/api/preview")
async def proxy_preview_stream(request: Request, url: str = Query(..., min_length=8, max_length=4096)) -> StreamingResponse:
    """
    HTTP Range-streaming proxy for YouTube, Instagram, and Facebook media streams
    to bypass browser CORS/Referer/403 restrictions cleanly.
    """
    clean_url, referer = validate_preview_url(url)

    upstream_headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
        "Referer": referer,
        "Accept": "*/*",
    }
    range_header = request.headers.get("range")
    if range_header:
        upstream_headers["Range"] = range_header

    client = httpx.AsyncClient(follow_redirects=True, timeout=httpx.Timeout(15.0, read=60.0))
    upstream = None
    try:
        req = client.build_request("GET", clean_url, headers=upstream_headers)
        upstream = await client.send(req, stream=True)
        if upstream.status_code >= 400:
            await upstream.aclose()
            await client.aclose()
            raise HTTPException(status_code=502, detail="Upstream CDN denied preview stream.")
    except HTTPException:
        raise
    except Exception as exc:
        if upstream is not None:
            await upstream.aclose()
        await client.aclose()
        logger.warning("Preview proxy error: %s", exc)
        raise HTTPException(status_code=502, detail="Unable to stream preview from source CDN.")

    status_code = 206 if upstream.status_code == 206 else 200
    content_type = upstream.headers.get("content-type", "video/mp4")
    if not content_type.startswith("video/") and not content_type.startswith("audio/"):
        content_type = "video/mp4"

    resp_headers = {
        "Accept-Ranges": "bytes",
        "Cache-Control": "no-store",
    }
    for h_name in ("content-length", "content-range"):
        val = upstream.headers.get(h_name)
        if val:
            resp_headers[h_name.title()] = val

    async def _stream_generator():
        try:
            async for chunk in upstream.aiter_bytes(chunk_size=65536):
                yield chunk
        finally:
            await upstream.aclose()
            await client.aclose()

    return StreamingResponse(
        _stream_generator(),
        status_code=status_code,
        headers=resp_headers,
        media_type=content_type,
    )


def _run_preview_mux_sync(recipe: Dict[str, Any], dest_path: Path) -> None:
    video_url = recipe["video_url"]
    audio_url = recipe.get("audio_url") or ""
    validate_preview_url(video_url)
    if audio_url:
        validate_preview_url(audio_url)

    headers = recipe.get("headers") or {}
    ua = headers.get(
        "User-Agent",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    )
    referer = headers.get("Referer", "")

    def _input_args(src_url: str) -> List[str]:
        args = ["-user_agent", ua]
        if referer:
            args.extend(["-headers", f"Referer: {referer}\r\n"])
        args.extend(["-i", src_url])
        return args

    duration = float(recipe.get("duration") or 0.0)
    cap_args = ["-t", "600"] if duration > 1200.0 else []

    PREVIEW_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    tmp_path = dest_path.with_suffix(".tmp.mp4")

    def _build_cmd(stream_copy: bool) -> List[str]:
        cmd = ["ffmpeg", "-y", "-loglevel", "error"]
        cmd.extend(_input_args(video_url))
        if audio_url:
            cmd.extend(_input_args(audio_url))
            cmd.extend(["-map", "0:v:0", "-map", "1:a:0"])
        else:
            cmd.extend(["-map", "0:v:0"])
        cmd.extend(cap_args)
        if stream_copy:
            cmd.extend(["-c", "copy"])
        else:
            cmd.extend(["-c:v", "libx264", "-preset", "ultrafast", "-crf", "26"])
            if audio_url:
                cmd.extend(["-c:a", "aac", "-b:a", "128k"])
        cmd.extend(["-movflags", "+faststart", str(tmp_path)])
        return cmd

    try:
        ran_copy = False
        if recipe.get("can_stream_copy"):
            ran_copy = True
            res = subprocess.run(_build_cmd(True), capture_output=True, text=True, timeout=60)
            if res.returncode == 0 and tmp_path.exists() and tmp_path.stat().st_size > 1024:
                tmp_path.replace(dest_path)
                return
            tmp_path.unlink(missing_ok=True)

        res = subprocess.run(_build_cmd(False), capture_output=True, text=True, timeout=90)
        if res.returncode != 0 or not tmp_path.exists() or tmp_path.stat().st_size <= 1024:
            err = (res.stderr or "").strip()
            raise RuntimeError(f"Preview mux failed (copy_tried={ran_copy}): {err[:200]}")
        tmp_path.replace(dest_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


@app.get("/api/preview-mux/{preview_id}")
async def get_muxed_preview(preview_id: str) -> FileResponse:
    """
    Muxes adaptive video + audio streams (e.g. YouTube or Instagram DASH) into a
    single faststart MP4 with audio so HTML5 <video> plays and scrubs smoothly.
    """
    if not re.fullmatch(r"[0-9a-f]{16}", preview_id):
        raise HTTPException(status_code=400, detail="Invalid preview identifier.")

    with _preview_meta_lock:
        recipe = _preview_recipes.get(preview_id)
        if recipe is None:
            raise HTTPException(status_code=404, detail="Preview expired or not found.")
        lock = _preview_locks.get(preview_id)
        if lock is None:
            lock = asyncio.Lock()
            _preview_locks[preview_id] = lock

    dest_path = (PREVIEW_CACHE_DIR / f"{preview_id}.mp4").resolve()
    if not dest_path.is_relative_to(PREVIEW_CACHE_DIR.resolve()):
        raise HTTPException(status_code=400, detail="Invalid preview path.")

    async with lock:
        if not dest_path.exists() or dest_path.stat().st_size <= 1024:
            loop = asyncio.get_running_loop()
            try:
                await loop.run_in_executor(executor, _run_preview_mux_sync, recipe, dest_path)
            except HTTPException:
                raise
            except Exception as exc:
                logger.warning("Preview mux error for %s: %s", preview_id, exc)
                raise HTTPException(status_code=502, detail="Unable to prepare video preview.")

    return FileResponse(
        path=str(dest_path),
        media_type="video/mp4",
        headers={"Cache-Control": "no-store"},
    )


@app.post("/api/start-single")
async def start_single_download(req: SingleDownloadRequest) -> Dict[str, str]:
    normalized_url, _ = validate_and_normalize_url(req.url)
    task_id = str(uuid.uuid4())
    with _tasks_lock:
        _tasks[task_id] = {
            "status": "starting",
            "percent": 0.0,
            "speed": "-- MB/s",
            "speed_text": "-- MB/s",
            "eta": "--:--",
            "eta_text": "--",
            "current_item": 1,
            "total_items": 1,
            "filename": "",
            "file_path": "",
            "message": "Fetching ultra-fast streams...",
            "failed_items": [],
            "updated_at": time.time(),
        }
    executor.submit(_run_single_download, task_id, req, normalized_url)
    return {"task_id": task_id}


@app.post("/api/start-batch")
async def start_batch_download(req: BatchDownloadRequest) -> Dict[str, str]:
    validated_items: List[tuple[str, str]] = []
    for item in req.items:
        norm_url, _ = validate_and_normalize_url(item.url)
        validated_items.append((norm_url, item.title or "Video"))

    task_id = str(uuid.uuid4())
    with _tasks_lock:
        _tasks[task_id] = {
            "status": "starting",
            "percent": 0.0,
            "speed": "-- MB/s",
            "speed_text": "-- MB/s",
            "eta": "--:--",
            "eta_text": "--",
            "current_item": 1,
            "total_items": len(validated_items),
            "filename": "",
            "file_path": "",
            "message": "Fetching ultra-fast streams...",
            "failed_items": [],
            "updated_at": time.time(),
        }
    executor.submit(_run_batch_download, task_id, req, validated_items)
    return {"task_id": task_id}


@app.get("/api/status/{task_id}")
async def get_task_status(task_id: str) -> Dict[str, Any]:
    validate_task_uuid(task_id)
    snapshot = get_task_snapshot(task_id)
    if snapshot is None:
        raise HTTPException(status_code=404, detail="Task not found.")
    return snapshot


@app.get("/api/file/{task_id}")
async def download_task_file(task_id: str, background_tasks: BackgroundTasks) -> FileResponse:
    task_dir = get_safe_task_dir(task_id)
    with _tasks_lock:
        state = _tasks.get(task_id)
        recorded_path = state.get("file_path") if state else ""
        recorded_name = state.get("filename") if state else ""

    file_path: Optional[Path] = None
    if recorded_path:
        candidate = Path(recorded_path).resolve()
        if candidate.is_relative_to(task_dir.resolve()) and candidate.is_file():
            file_path = candidate

    if file_path is None and task_dir.exists():
        file_path = _find_output_file(task_dir)

    if file_path is None or not file_path.exists():
        raise HTTPException(status_code=404, detail="Requested file is no longer available.")

    download_name = recorded_name or file_path.name
    ext = file_path.suffix.lower()
    if ext == ".mp3":
        media_type = "audio/mpeg"
    elif ext == ".m4a":
        media_type = "audio/mp4"
    elif ext == ".zip":
        media_type = "application/zip"
    else:
        media_type = "video/mp4"

    background_tasks.add_task(cleanup_task_dir, task_dir)
    return FileResponse(
        path=str(file_path),
        filename=download_name,
        media_type=media_type,
        background=background_tasks,
    )


@app.websocket("/ws/{task_id}")
async def task_websocket(websocket: WebSocket, task_id: str) -> None:
    try:
        validate_task_uuid(task_id)
    except HTTPException:
        await websocket.close(code=1008)
        return

    await websocket.accept()
    queue: asyncio.Queue = asyncio.Queue(maxsize=64)
    _ws_subscribers.setdefault(task_id, []).append(queue)

    async def _receive_loop() -> None:
        try:
            while True:
                msg = await websocket.receive_text()
                if msg == "ping":
                    await websocket.send_json({"type": "pong"})
                elif msg == "pong":
                    pass
        except Exception:
            return

    recv_task = asyncio.create_task(_receive_loop())
    try:
        initial = get_task_snapshot(task_id)
        if initial is not None:
            await websocket.send_json(initial)
            if initial["status"] in ("completed", "error"):
                return

        while not recv_task.done():
            get_task = asyncio.create_task(queue.get())
            done, _ = await asyncio.wait(
                [get_task, recv_task],
                timeout=15.0,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if not done:
                get_task.cancel()
                await websocket.send_json({"type": "ping"})
                continue
            if recv_task in done:
                get_task.cancel()
                break
            payload = get_task.result()
            await websocket.send_json(payload)
            if payload.get("status") in ("completed", "error"):
                break
    except WebSocketDisconnect:
        pass
    except Exception as exc:
        logger.debug("WebSocket closed for %s: %s", task_id, exc)
    finally:
        if not recv_task.done():
            recv_task.cancel()
        subs = _ws_subscribers.get(task_id, [])
        if queue in subs:
            subs.remove(queue)
        if not subs:
            _ws_subscribers.pop(task_id, None)


# Mount static frontend at root after all API and WebSocket routes
app.mount("/", StaticFiles(directory=str(FRONTEND_DIR), html=True), name="frontend")
