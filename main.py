from fastapi import FastAPI, HTTPException, BackgroundTasks, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse, Response
import yt_dlp
import httpx
import tempfile
import threading
import shutil
import base64
import time
import uuid
import os

app = FastAPI(title="Viora Play Studio Backend v2")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["Content-Disposition", "Content-Length", "Content-Range", "Accept-Ranges"],
)

# In-memory job tracker & audio stream cache
JOBS = {}
STREAM_CACHE = {}

AUDIO_MAP = {
    "mp3-320": ("mp3", "320", True),
    "mp3-256": ("mp3", "256", True),
    "mp3-192": ("mp3", "192", True),
    "mp3-128": ("mp3", "128", True),
    "m4a-256": ("m4a", "256", False),       # Direct M4A: Instant, no FFmpeg CPU encode!
    "wav-lossless": ("wav", "0", True),
    "flac-lossless": ("flac", "0", True),
    "ogg-opus": ("vorbis", "192", True),
}

HEIGHT_MAP = {
    "mp4-2160": 2160,
    "mp4-1440": 1440,
    "mp4-1080": 1080,
    "mp4-720": 720,
    "mp4-480": 480,
    "mp4-360": 360,
}

CLIENT_STRATEGIES = [
    {"youtube": {"player_client": ["android_vr", "tv"]}},
    {"youtube": {"player_client": ["ios", "mweb"]}},
    {"youtube": {"player_client": ["android", "web"]}},
    None,
]


def _cleanup_expired():
    now = time.time()
    # Clean jobs older than 20 minutes
    stale_jobs = [jid for jid, j in list(JOBS.items()) if now - j.get("created_at", 0) > 1200]
    for jid in stale_jobs:
        j = JOBS.pop(jid, None)
        if j and j.get("tmp_dir"):
            shutil.rmtree(j["tmp_dir"], ignore_errors=True)
    # Clean stream cache older than 40 minutes
    stale_streams = [sid for sid, s in list(STREAM_CACHE.items()) if now - s.get("created_at", 0) > 2400]
    for sid in stale_streams:
        STREAM_CACHE.pop(sid, None)


def _prepare_cookie_file(tmp_dir: str):
    raw = os.environ.get("YT_COOKIES", "").strip()
    if not raw:
        return None
    cookie_path = os.path.join(tmp_dir, "cookies.txt")
    if "# Netscape HTTP Cookie File" in raw or "\t" in raw:
        content = raw
    else:
        try:
            content = base64.b64decode(raw).decode("utf-8", errors="ignore")
        except Exception:
            content = raw
    with open(cookie_path, "w", encoding="utf-8") as f:
        f.write(content)
    return cookie_path


@app.get("/")
@app.get("/health")
def health():
    _cleanup_expired()
    return {
        "status": "ok",
        "version": "2.0",
        "yt_dlp": getattr(yt_dlp.version, "__version__", "unknown"),
        "cookies_loaded": bool(os.environ.get("YT_COOKIES", "").strip()),
    }


# ==================== BACKGROUND AUDIO STREAMING (iPhone & Android Lock-Screen Ready) ====================
@app.get("/api/audio-meta")
def audio_meta(url: str):
    _cleanup_expired()
    tmp_dir = tempfile.mkdtemp(prefix="viora_meta_")
    cookie_file = _prepare_cookie_file(tmp_dir)

    base_opts = {
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "geo_bypass": True,
        "socket_timeout": 15,
        "retries": 2,
        # Prefer M4A/AAC so iPhone Safari plays smoothly even when screen is locked
        "format": "bestaudio[ext=m4a]/bestaudio[acodec^=mp4a]/bestaudio[protocol^=http]/bestaudio/best",
    }
    if cookie_file:
        base_opts["cookiefile"] = cookie_file

    last_error = None
    extracted = None

    try:
        for strategy in CLIENT_STRATEGIES:
            opts = dict(base_opts)
            if strategy:
                opts["extractor_args"] = strategy
            try:
                with yt_dlp.YoutubeDL(opts) as ydl:
                    info = ydl.extract_info(url, download=False)
                    stream_url = info.get("url")
                    if not stream_url and info.get("requested_formats"):
                        for rf in info["requested_formats"]:
                            if rf.get("acodec") and rf.get("acodec") != "none":
                                stream_url = rf.get("url")
                                break
                    if stream_url:
                        ext = (info.get("ext") or "m4a").lower()
                        mime = "audio/mp4" if ext in ("m4a", "mp4", "aac") else (
                            "audio/webm" if ext == "webm" else "audio/mpeg"
                        )
                        extracted = {
                            "stream_url": stream_url,
                            "http_headers": info.get("http_headers") or {},
                            "content_type": mime,
                            "title": info.get("title") or "Background Audio",
                            "uploader": info.get("uploader") or info.get("channel") or "Viora Play Studio",
                            "thumbnail": info.get("thumbnail") or "",
                            "duration": info.get("duration") or 0,
                            "created_at": time.time(),
                        }
                        break
            except Exception as e:
                last_error = str(e)
                continue
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    if not extracted:
        raise HTTPException(status_code=400, detail=last_error or "Could not extract audio stream.")

    sid = uuid.uuid4().hex[:14]
    STREAM_CACHE[sid] = extracted
    return {
        "sid": sid,
        "title": extracted["title"],
        "uploader": extracted["uploader"],
        "thumbnail": extracted["thumbnail"],
        "duration": extracted["duration"],
        "content_type": extracted["content_type"],
        "stream_path": f"/api/stream/{sid}",
    }


@app.api_route("/api/stream/{sid}", methods=["GET", "HEAD"])
async def stream_audio(sid: str, request: Request):
    item = STREAM_CACHE.get(sid)
    if not item:
        raise HTTPException(status_code=404, detail="Stream session expired. Tap BG Play again.")

    headers = {
        k: v for k, v in (item.get("http_headers") or {}).items()
        if k.lower() not in ("host", "accept-encoding", "content-length")
    }
    range_header = request.headers.get("range")
    if range_header:
        headers["Range"] = range_header

    if request.method == "HEAD":
        async with httpx.AsyncClient(follow_redirects=True, timeout=20.0) as client:
            r = await client.head(item["stream_url"], headers=headers)
            resp_headers = {
                "Accept-Ranges": "bytes",
                "Content-Type": r.headers.get("content-type", item["content_type"]),
            }
            if "content-length" in r.headers:
                resp_headers["Content-Length"] = r.headers["content-length"]
            return Response(status_code=200, headers=resp_headers)

    client = httpx.AsyncClient(follow_redirects=True, timeout=None)
    req = client.build_request("GET", item["stream_url"], headers=headers)
    upstream = await client.send(req, stream=True)

    if upstream.status_code >= 400:
        await upstream.aclose()
        await client.aclose()
        raise HTTPException(status_code=502, detail=f"Upstream audio error ({upstream.status_code})")

    resp_headers = {
        "Accept-Ranges": "bytes",
        "Content-Type": upstream.headers.get("content-type", item["content_type"]),
        "Cache-Control": "no-store",
    }
    if "content-length" in upstream.headers:
        resp_headers["Content-Length"] = upstream.headers["content-length"]
    if "content-range" in upstream.headers:
        resp_headers["Content-Range"] = upstream.headers["content-range"]

    async def body_iter():
        try:
            async for chunk in upstream.aiter_bytes(chunk_size=65536):
                yield chunk
        finally:
            await upstream.aclose()
            await client.aclose()

    return StreamingResponse(
        body_iter(),
        status_code=upstream.status_code,
        headers=resp_headers,
    )


# ==================== FAST ASYNC DOWNLOAD JOBS (No Timeout + Real Progress!) ====================
def _run_download_core(url: str, fmt: str, tmp_dir: str, progress_cb=None):
    cookie_file = _prepare_cookie_file(tmp_dir)

    def _progress_hook(d):
        if not progress_cb:
            return
        st = d.get("status")
        if st == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            downloaded = d.get("downloaded_bytes") or 0
            if total > 0:
                pct = int(10 + (downloaded / total) * 72)
                progress_cb(min(82, pct), f"Downloading media... {int((downloaded / total) * 100)}%")
            else:
                progress_cb(45, "Downloading stream...")
        elif st == "finished":
            progress_cb(86, "Processing & packaging file...")

    def _post_hook(d):
        if not progress_cb:
            return
        if d.get("status") == "started":
            progress_cb(90, "Converting format (almost done)...")
        elif d.get("status") == "finished":
            progress_cb(98, "Finalizing file...")

    base_opts = {
        "outtmpl": os.path.join(tmp_dir, "%(title).65s.%(ext)s"),
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "geo_bypass": True,
        "socket_timeout": 15,
        "retries": 2,
        "fragment_retries": 2,
        "concurrent_fragment_downloads": 4,
        "progress_hooks": [_progress_hook],
        "postprocessor_hooks": [_post_hook],
    }

    if cookie_file:
        base_opts["cookiefile"] = cookie_file

    if fmt in AUDIO_MAP:
        codec, quality, needs_encode = AUDIO_MAP[fmt]
        ext_out = "ogg" if codec == "vorbis" else codec
        if not needs_encode and codec == "m4a":
            # Native M4A: Zero re-encoding -> 5x-10x faster on Render Free CPU!
            base_opts["format"] = "bestaudio[ext=m4a]/bestaudio[acodec^=mp4a]/bestaudio/best"
        else:
            # Always grab small audio-only stream first (never download heavy video for MP3)
            base_opts["format"] = "bestaudio[ext=m4a]/bestaudio/best"
            base_opts["postprocessors"] = [
                {
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": codec,
                    "preferredquality": quality,
                }
            ]
            if codec == "mp3":
                # Fast FFmpeg encoding for low-CPU cloud server
                base_opts["postprocessor_args"] = {
                    "ffmpeg": ["-threads", "2", "-compression_level", "0"]
                }
    else:
        max_h = HEIGHT_MAP.get(fmt, 1080)
        ext_out = "mp4"
        base_opts["format"] = (
            f"bestvideo[height<={max_h}][ext=mp4]+bestaudio[ext=m4a]/"
            f"bestvideo[height<={max_h}]+bestaudio/"
            f"best[height<={max_h}]/best"
        )
        base_opts["merge_output_format"] = "mp4"

    last_error = None
    final_file = None

    for idx, strategy in enumerate(CLIENT_STRATEGIES):
        opts = dict(base_opts)
        if strategy:
            opts["extractor_args"] = strategy
        if progress_cb:
            progress_cb(8, "Connecting to media source..." if idx == 0 else f"Trying alternate route ({idx + 1})...")
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=True)
                base_path = os.path.splitext(ydl.prepare_filename(info))[0]
                candidate = f"{base_path}.{ext_out}"
                if os.path.exists(candidate):
                    final_file = candidate
                else:
                    media_files = [
                        os.path.join(tmp_dir, f)
                        for f in os.listdir(tmp_dir)
                        if f != "cookies.txt" and not f.endswith(".part") and not f.endswith(".ytdl")
                    ]
                    if media_files:
                        final_file = max(media_files, key=os.path.getsize)
            if final_file and os.path.exists(final_file):
                return final_file
        except Exception as e:
            last_error = str(e)
            continue

    err_msg = last_error or "Unable to download this media link."
    if "Sign in to confirm" in err_msg or "Failed to extract any player response" in err_msg:
        err_msg += " (Tip: Add YT_COOKIES in Render if YouTube restricts this server IP.)"
    raise RuntimeError(err_msg)


def _worker_job(job_id: str, url: str, fmt: str):
    job = JOBS.get(job_id)
    if not job:
        return
    try:
        def update_prog(pct, stage):
            job["progress"] = pct
            job["stage"] = stage

        final_file = _run_download_core(url, fmt, job["tmp_dir"], progress_cb=update_prog)
        job["status"] = "ready"
        job["progress"] = 100
        job["stage"] = "Ready! Starting save..."
        job["filepath"] = final_file
        job["filename"] = os.path.basename(final_file)
    except Exception as e:
        job["status"] = "error"
        job["progress"] = 0
        job["error"] = str(e)
        shutil.rmtree(job["tmp_dir"], ignore_errors=True)


@app.api_route("/api/job/start", methods=["GET", "POST"])
def start_job(url: str, format: str = "mp4-1080"):
    _cleanup_expired()
    job_id = uuid.uuid4().hex[:12]
    tmp_dir = tempfile.mkdtemp(prefix="viora_job_")
    JOBS[job_id] = {
        "status": "processing",
        "progress": 5,
        "stage": "Queued on server...",
        "filename": None,
        "filepath": None,
        "tmp_dir": tmp_dir,
        "error": None,
        "created_at": time.time(),
    }
    t = threading.Thread(target=_worker_job, args=(job_id, url, format), daemon=True)
    t.start()
    return {"job_id": job_id}


@app.get("/api/job/status/{job_id}")
def job_status(job_id: str):
    job = JOBS.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Download session expired. Please retry.")
    return {
        "status": job["status"],
        "progress": job["progress"],
        "stage": job["stage"],
        "filename": job["filename"],
        "error": job["error"],
        "download_path": f"/api/job/file/{job_id}" if job["status"] == "ready" else None,
    }


@app.get("/api/job/file/{job_id}")
def job_file(job_id: str):
    job = JOBS.get(job_id)
    if not job or job["status"] != "ready" or not job["filepath"] or not os.path.exists(job["filepath"]):
        raise HTTPException(status_code=404, detail="File expired or not ready.")
    return FileResponse(
        path=job["filepath"],
        filename=job["filename"],
        media_type="application/octet-stream",
        content_disposition_type="attachment",
    )


# Legacy direct download route (kept for compatibility)
@app.get("/api/download")
def download_legacy(url: str, format: str = "mp4-1080", background_tasks: BackgroundTasks = None):
    tmp_dir = tempfile.mkdtemp(prefix="viora_")
    try:
        final_file = _run_download_core(url, format, tmp_dir)
        if background_tasks:
            background_tasks.add_task(shutil.rmtree, tmp_dir, True)
        return FileResponse(
            path=final_file,
            filename=os.path.basename(final_file),
            media_type="application/octet-stream",
            content_disposition_type="attachment",
        )
    except Exception as e:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise HTTPException(status_code=400, detail=str(e))
