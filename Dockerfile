FROM python:3.11-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    curl \
    unzip \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -U -r requirements.txt
RUN pip install --no-cache-dir -U --pre "yt-dlp[default,deno]"
RUN command -v deno >/dev/null 2>&1 || (curl -fsSL https://deno.land/install.sh | DENO_INSTALL=/usr/local sh)
RUN deno --version && yt-dlp --version

COPY main.py .

EXPOSE 8000
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
