from fastapi import FastAPI, HTTPException, BackgroundTasks, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse, Response
import yt_dlp
import httpx
import subprocess
import tempfile
import threading
import shutil
import base64
import time
import uuid
import os

app = FastAPI(title="Viora Play Studio Backend v3")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["Content-Disposition", "Content-Length", "Content-Range", "Accept-Ranges"],
)

JOBS = {}
STREAM_CACHE = {}

AUDIO_MAP = {
    "mp3-320": ("mp3", "320", True),
    "mp3-256": ("mp3", "256", True),
    "mp3-192": ("mp3", "192", True),
    "mp3-128": ("mp3", "128", True),
    "m4a-256": ("m4a", "256", False),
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

SECRET_COOKIE_PATHS = [
    "/etc/secrets/cookies.txt",
    "/etc/secrets/yt_cookies.txt",
    "/app/cookies.txt",
]


def _get_deno_version():
    deno_bin = shutil.which("deno")
    if not deno_bin:
        return None
    try:
        out = subprocess.check_output([deno_bin, "--version"], text=True, timeout=5)
        return out.splitlines()[0].strip()
    except Exception:
        return deno_bin


def _normalize_cookies_text(raw: str) -> str:
    text = raw.strip()
    if not text:
        return ""
    # If base64-encoded (no tabs and no Netscape header)
    if "# Netscape HTTP Cookie File" not in text and "\t" not in text and "\\t" not in text:
        try:
            decoded = base64.b64decode(text).decode("utf-8", errors="ignore").strip()
            if "\t" in decoded or "youtube.com" in decoded:
                text = decoded
        except Exception:
            pass
    # Convert literal escaped \n / \t if pasted in escaped form
    if "\\n" in text and "\n" not in text:
        text = text.replace("\\r\\n", "\n").replace("\\n", "\n")
    if "\\t" in text and "\t" not in text:
        text = text.replace("\\t", "\t")
    # Normalize CRLF -> LF for Linux
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return text


def _count_valid_cookie_lines(text: str) -> int:
    count = 0
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if len(s.split("\t")) >= 7:
            count += 1
    return count


def _load_raw_cookies():
    for path in SECRET_COOKIE_PATHS:
        if os.path.isfile(path):
            try:
                with open(path, "r", encoding="utf-8", errors="ignore") as f:
                    content = _normalize_cookies_text(f.read())
                if content:
                    return "secret_file", content
            except Exception:
                pass
    env_raw = os.environ.get("YT_COOKIES", "").strip()
    if env_raw:
        content = _normalize_cookies_text(env_raw)
        if content:
            return "env_var", content
    return "none", ""


def _prepare_cookie_file(tmp_dir: str):
    source, content = _load_raw_cookies()
    if not content:
        return None, 0
    valid_lines = _count_valid_cookie_lines(content)
    if valid_lines == 0:
        # Don't pass a broken/single-line cookie file to yt-dlp (causes HTTP 400 / Failed to extract)
        return None, 0
    cookie_path = os.path.join(tmp_dir, "cookies.txt")
    with open(cookie_path, "w", encoding="utf-8", newline="\n") as f:
        if not content.startswith("# Netscape HTTP Cookie File"):
            f.write("# Netscape HTTP Cookie File\n")
        f.write(content)
        if not content.endswith("\n"):
            f.write("\n")
    return cookie_path, valid_lines


def _build_strategies(cookie_file: str):
    # In yt-dlp 2026+, default clients (tv_samsung/web_embedded/web with Deno) respect cookies properly.
    # Avoid android_vr/ios with cookies because those clients ignore/drop cookies!
    strategies = []
    if cookie_file:
        strategies.append(("default+cookies", True, None))
        strategies.append(("tv_samsung+web_embedded+cookies", True, {"youtube": {"player_client": ["tv_samsung", "web_embedded", "web"]}}))
        strategies.append(("tv+web_safari+cookies", True, {"youtube": {"player_client": ["tv", "web_safari", "mweb"]}}))
    # Fallback without cookies (in case cookies expired or video is public)
    strategies.append(("default_no_cookies", False, None))
    strategies.append(("tv_samsung_visionos", False, {"youtube": {"player_client": ["tv_samsung", "visionos"]}}))
    return strategies


def _cleanup_expired():
    now = time.time()
    stale_jobs = [jid for jid, j in list(JOBS.items()) if now - j.get("created_at", 0) > 1200]
    for jid in stale_jobs:
        j = JOBS.pop(jid, None)
        if j and j.get("tmp_dir"):
            shutil.rmtree(j["tmp_dir"], ignore_errors=True)
    stale_streams = [sid for sid, s in list(STREAM_CACHE.items()) if now - s.get("created_at", 0) > 2400]
    for sid in stale_streams:
        STREAM_CACHE.pop(sid, None)


@app.get("/")
@app.get("/health")
def health():
    _cleanup_expired()
    src, content = _load_raw_cookies()
    valid_lines = _count_valid_cookie_lines(content) if content else 0
    return {
        "status": "ok",
        "version": "3.0",
        "yt_dlp": getattr(yt_dlp.version, "__version__", "unknown"),
        "deno": _get_deno_version(),
        "cookies_source": src,
        "cookies_loaded": valid_lines > 0,
        "valid_cookie_lines": valid_lines,
    }


# ==================== BACKGROUND AUDIO STREAMING (Lock-Screen Ready) ====================
@app.get("/api/audio-meta")
def audio_meta(url: str):
    _cleanup_expired()
    tmp_dir = tempfile.mkdtemp(prefix="viora_meta_")
    cookie_file, valid_lines = _prepare_cookie_file(tmp_dir)

    base_opts = {
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "geo_bypass": True,
        "socket_timeout": 15,
        "retries": 2,
        "format": "bestaudio[ext=m4a]/bestaudio[acodec^=mp4a]/bestaudio[protocol^=http]/bestaudio/best",
    }

    last_error = None
    extracted = None

    try:
        for label, use_cookies, ext_args in _build_strategies(cookie_file):
            opts = dict(base_opts)
            if use_cookies and cookie_file:
                opts["cookiefile"] = cookie_file
            if ext_args:
                opts["extractor_args"] = ext_args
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
                last_error = f"[{label}] {e}"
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

    return StreamingResponse(body_iter(), status_code=upstream.status_code, headers=resp_headers)


# ==================== FAST ASYNC DOWNLOAD JOBS ====================
def _run_download_core(url: str, fmt: str, tmp_dir: str, progress_cb=None):
    cookie_file, valid_lines = _prepare_cookie_file(tmp_dir)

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

    if fmt in AUDIO_MAP:
        codec, quality, needs_encode = AUDIO_MAP[fmt]
        ext_out = "ogg" if codec == "vorbis" else codec
        if not needs_encode and codec == "m4a":
            base_opts["format"] = "bestaudio[ext=m4a]/bestaudio[acodec^=mp4a]/bestaudio/best"
        else:
            base_opts["format"] = "bestaudio[ext=m4a]/bestaudio/best"
            base_opts["postprocessors"] = [
                {
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": codec,
                    "preferredquality": quality,
                }
            ]
            if codec == "mp3":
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

    for idx, (label, use_cookies, ext_args) in enumerate(_build_strategies(cookie_file)):
        opts = dict(base_opts)
        if use_cookies and cookie_file:
            opts["cookiefile"] = cookie_file
        if ext_args:
            opts["extractor_args"] = ext_args
        if progress_cb:
            progress_cb(8, "Connecting to media source..." if idx == 0 else f"Trying route {idx + 1} ({label})...")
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
            last_error = f"[{label}] {e}"
            continue

    err_msg = last_error or "Unable to download this media link."
    if valid_lines == 0:
        err_msg += " (Note: 0 valid cookie lines loaded! Upload cookies.txt as a Render Secret File at /etc/secrets/cookies.txt.)"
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
