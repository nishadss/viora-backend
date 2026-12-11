from fastapi import FastAPI, HTTPException, BackgroundTasks
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
import yt_dlp
import tempfile
import shutil
import os

app = FastAPI(title="Viora Play Offline Converter API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["Content-Disposition", "Content-Length"],
)

@app.get("/health")
def health():
    return {"status": "ok"}

@app.get("/api/download")
def download(url: str, format: str = "mp4-1080", background_tasks: BackgroundTasks = None):
    tmp_dir = tempfile.mkdtemp(prefix="viora_")

    audio_map = {
        "mp3-320": ("mp3", "320"),
        "mp3-192": ("mp3", "192"),
        "mp3-128": ("mp3", "128"),
        "m4a-256": ("m4a", "256"),
        "wav-lossless": ("wav", "0"),
        "ogg-opus": ("vorbis", "192"),
    }

    height_map = {
        "mp4-2160": 2160,
        "mp4-1080": 1080,
        "mp4-720": 720,
        "mp4-480": 480,
        "mp4-360": 360,
    }

    ydl_opts = {
        "outtmpl": os.path.join(tmp_dir, "%(title).70s.%(ext)s"),
        "noplaylist": True,
        "quiet": True,
    }

    if format in audio_map:
        codec, quality = audio_map[format]
        ext_out = "ogg" if codec == "vorbis" else codec
        ydl_opts["format"] = "bestaudio/best"
        ydl_opts["postprocessors"] = [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": codec,
                "preferredquality": quality,
            }
        ]
    else:
        max_h = height_map.get(format, 1080)
        ext_out = "mp4"
        ydl_opts["format"] = (
            f"bestvideo[height<={max_h}]+bestaudio/"
            f"best[height<={max_h}]/best"
        )
        ydl_opts["merge_output_format"] = "mp4"

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=True)
            base_path = os.path.splitext(ydl.prepare_filename(info))[0]
            final_file = f"{base_path}.{ext_out}"
            if not os.path.exists(final_file):
                files = [os.path.join(tmp_dir, f) for f in os.listdir(tmp_dir)]
                if not files:
                    raise RuntimeError("Output file was not generated.")
                final_file = files[0]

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
