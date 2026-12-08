FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1

# Copy official Deno binary (recommended JS runtime for yt-dlp EJS challenges)
COPY --from=denoland/deno:bin /deno /usr/local/bin/deno

# Install system dependencies (FFmpeg for media processing)
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    shadowsocks-libev \
    && (setcap -r /usr/bin/ss-local 2>/dev/null || true) \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Install Python dependencies
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy application code
COPY . .

# Expose server port
EXPOSE 8000

# Start command
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
