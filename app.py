import logging
import os
import shutil
import tempfile
import uuid
from pathlib import Path
from urllib.parse import urlparse

from flask import (Flask, jsonify, request, send_file,
                   send_from_directory, Response, stream_with_context)
from yt_dlp import YoutubeDL
from yt_dlp.utils import DownloadError

# --- ADDED SUPABASE IMPORTS ---
from supabase import create_client, Client

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("downloader")

BASE_DIR = Path(__file__).resolve().parent
PUBLIC_DIR = BASE_DIR 

WORK_DIR = Path(tempfile.gettempdir()) / "downloads"
WORK_DIR.mkdir(parents=True, exist_ok=True)

ALLOWED_HOSTS = ("youtube.com", "youtu.be", "youtube-nocookie.com", "tiktok.com")
MAX_FILESIZE_MB = int(os.environ.get("MAX_FILESIZE_MB", "500"))
ON_VERCEL = bool(os.environ.get("VERCEL"))

app = Flask(__name__, static_folder=str(PUBLIC_DIR), static_url_path="")

# --- SUPABASE CONFIG ---
SUPABASE_URL = os.environ.get("SUPABASE_URL")
SUPABASE_KEY = os.environ.get("SUPABASE_KEY")
supabase: Client = None

if SUPABASE_URL and SUPABASE_KEY:
    try:
        supabase = create_client(SUPABASE_URL, SUPABASE_KEY)
        log.info("Supabase connected successfully.")
    except Exception as e:
        log.error(f"Failed to connect to Supabase: {e}")
else:
    log.warning("Supabase credentials missing. Database logging disabled.")

def find_ffmpeg():
    env = os.environ.get("FFMPEG_LOCATION")
    if env:
        return env
    found = shutil.which("ffmpeg")
    if found:
        return found
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None

FFMPEG = find_ffmpeg()

def validate_url(raw):
    parsed = urlparse((raw or "").strip())
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in ("http", "https") or not host:
        raise ValueError("Please enter a valid link.")
    if not any(host == d or host.endswith("." + d) for d in ALLOWED_HOSTS):
        raise ValueError("Only YouTube or TikTok links are supported.")
    return parsed.geturl()

def validate_quality(raw):
    if raw == "audio":
        return raw
    if raw and raw.isdigit() and 100 <= int(raw) <= 4320:
        return raw
    raise ValueError("Invalid quality selected.")

def build_format(quality):
    if quality == "audio":
        return "bestaudio[ext=m4a]/bestaudio/best"
    h = int(quality)
    if FFMPEG:
        return f"bestvideo[height<={h}][ext=mp4]+bestaudio[ext=m4a]/best[height<={h}][ext=mp4]/best[height<={h}]"
    return f"best[height<={h}][ext=mp4]/best[height<={h}]"

def base_opts():
    return {"quiet": True, "no_warnings": True, "noplaylist": True, "socket_timeout": 20}

@app.after_request
def add_headers(resp):
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type"
    resp.headers["Access-Control-Expose-Headers"] = "Content-Disposition"
    return resp

@app.route("/")
def index():
    return send_from_directory(PUBLIC_DIR, "index.html")

@app.route("/api/info", methods=["POST", "OPTIONS"])
def get_info():
    if request.method == "OPTIONS":
        return "", 204
    data = request.get_json(silent=True) or {}
    try:
        url = validate_url(data.get("url"))
    except ValueError as e:
        return jsonify({"error": str(e)}), 400

    try:
        with YoutubeDL(base_opts()) as ydl:
            info = ydl.extract_info(url, download=False)
    except Exception as e:
        return jsonify({"error": str(e)}), 422

    heights = sorted({f["height"] for f in info.get("formats", [])
                      if f.get("vcodec") != "none" and f.get("height")}, reverse=True)
    formats = [{"id": str(h), "label": f"{h}p (MP4)"} for h in heights]
    formats.append({"id": "audio", "label": "Audio only (MP3)" if FFMPEG else "Audio only (M4A)"})

    return jsonify({
        "title": info.get("title"),
        "thumbnail": info.get("thumbnail"),
        "uploader": info.get("uploader"),
        "formats": formats,
    })

@app.route("/api/download")
def download():
    try:
        url = validate_url(request.args.get("url"))
        quality = validate_quality(request.args.get("quality"))
    except ValueError as e:
        return jsonify({"error": str(e)}), 400

    job_dir = WORK_DIR / uuid.uuid4().hex
    job_dir.mkdir(parents=True)

    opts = base_opts()
    opts.update({
        "format": build_format(quality),
        "outtmpl": str(job_dir / "media.%(ext)s"),
        "merge_output_format": "mp4",
        "max_filesize": MAX_FILESIZE_MB * 1024 * 1024,
        "concurrent_fragment_downloads": 10,
    })
    if FFMPEG:
        opts["ffmpeg_location"] = FFMPEG
        if quality == "audio":
            opts["postprocessors"] = [{"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "192"}]

    try:
        with YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)
    except Exception as e:
        return jsonify({"error": str(e)}), 422

    files = [p for p in job_dir.glob("media.*") if p.suffix != ".part"]
    if not files:
        return jsonify({"error": "File too large or missing."}), 413
    file_path = max(files, key=lambda p: p.stat().st_size)

    title = "".join(c for c in (info.get("title") or "video") if c not in '\\/:*?"<>|').strip() or "video"

    # --- LOG TO SUPABASE ---
    if supabase:
        try:
            supabase.table("downloads").insert({
                "video_url": url,
                "title": title,
                "quality": quality
            }).execute()
            log.info("Saved download log to Supabase")
        except Exception as e:
            log.error(f"Failed to log to Supabase: {e}")
            
    # Use Stream to prevent Vercel memory limits
    def generate():
        with open(file_path, 'rb') as f:
            while chunk := f.read(1024 * 1024):
                yield chunk

    return Response(
        stream_with_context(generate()),
        headers={
            "Content-Disposition": f'attachment; filename="{title}{file_path.suffix}"',
            "Content-Type": "video/mp4" if not quality == "audio" else "audio/mpeg"
        }
    )

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=False)
