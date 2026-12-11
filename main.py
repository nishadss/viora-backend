from fastapi import FastAPI, HTTPException, BackgroundTasks
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
import yt_dlp
import tempfile
import shutil
import base64
import os

app = FastAPI(title="Viora Play Offline Converter API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["Content-Disposition", "Content-Length"],
)


@app.get("/")
@app.get("/health")
def health():
    return {
        "status": "ok",
        "yt_dlp": getattr(yt_dlp.version, "__version__", "unknown"),
        "cookies_loaded": bool(os.environ.get("YT_COOKIES", "").strip()),
    }


def _prepare_cookie_file(tmp_dir: str):
    raw = os.environ.get("YT_COOKIES", "").strip()
    if not raw:
        return None
    cookie_path = os.path.join(tmp_dir, "cookies.txt")
    if "# Netscape HTTP Cookie File" in raw or "	" in raw:
        content = raw
    else:
        try:
            content = base64.b64decode(raw).decode("utf-8", errors="ignore")
        except Exception:
            content = raw
    with open(cookie_path, "w", encoding="utf-8") as f:
        f.write(content)
    return cookie_path


@app.get("/api/download")
def download(url: str, format: str = "mp4-1080", background_tasks: BackgroundTasks = None):
    tmp_dir = tempfile.mkdtemp(prefix="viora_")

    audio_map = {
        "mp3-320": ("mp3", "320"),
        "mp3-256": ("mp3", "256"),
        "mp3-192": ("mp3", "192"),
        "mp3-128": ("mp3", "128"),
        "m4a-256": ("m4a", "256"),
        "wav-lossless": ("wav", "0"),
        "flac-lossless": ("flac", "0"),
        "ogg-opus": ("vorbis", "192"),
    }

    height_map = {
        "mp4-2160": 2160,
        "mp4-1440": 1440,
        "mp4-1080": 1080,
        "mp4-720": 720,
        "mp4-480": 480,
        "mp4-360": 360,
    }

    cookie_file = _prepare_cookie_file(tmp_dir)

    base_opts = {
        "outtmpl": os.path.join(tmp_dir, "%(title).70s.%(ext)s"),
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "geo_bypass": True,
        "socket_timeout": 30,
        "retries": 3,
    }

    if cookie_file:
        base_opts["cookiefile"] = cookie_file

    if format in audio_map:
        codec, quality = audio_map[format]
        ext_out = "ogg" if codec == "vorbis" else codec
        base_opts["format"] = "bestaudio/best"
        base_opts["postprocessors"] = [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": codec,
                "preferredquality": quality,
            }
        ]
    else:
        max_h = height_map.get(format, 1080)
        ext_out = "mp4"
        base_opts["format"] = (
            f"bestvideo[height<={max_h}][ext=mp4]+bestaudio[ext=m4a]/"
            f"bestvideo[height<={max_h}]+bestaudio/"
            f"best[height<={max_h}]/best"
        )
        base_opts["merge_output_format"] = "mp4"

    # Fallback client strategies for YouTube on cloud/datacenter IPs
    client_strategies = [
        {"youtube": {"player_client": ["android_vr", "tv"]}},
        {"youtube": {"player_client": ["ios", "mweb"]}},
        {"youtube": {"player_client": ["android", "web"]}},
        None,
    ]

    last_error = None
    final_file = None

    for strategy in client_strategies:
        opts = dict(base_opts)
        if strategy:
            opts["extractor_args"] = strategy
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
                        if f != "cookies.txt" and not f.endswith(".part")
                    ]
                    if media_files:
                        final_file = max(media_files, key=os.path.getsize)
            if final_file and os.path.exists(final_file):
                break
        except Exception as e:
            last_error = str(e)
            continue

    if not final_file or not os.path.exists(final_file):
        shutil.rmtree(tmp_dir, ignore_errors=True)
        err_msg = last_error or "Unable to download this media link."
        if "Sign in to confirm" in err_msg or "Failed to extract any player response" in err_msg:
            err_msg += " (Tip: Add YT_COOKIES environment variable in Render if YouTube blocks this server IP.)"
        raise HTTPException(status_code=400, detail=err_msg)

    if background_tasks:
        background_tasks.add_task(shutil.rmtree, tmp_dir, True)

    return FileResponse(
        path=final_file,
        filename=os.path.basename(final_file),
        media_type="application/octet-stream",
        content_disposition_type="attachment",
    )
