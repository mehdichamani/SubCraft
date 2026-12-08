import asyncio
import base64
import logging
import os
import re
import tempfile
import atexit
import urllib.parse
import urllib.request
from typing import Optional, Tuple
import yt_dlp
from telegram import Bot
from app.config import settings

logger = logging.getLogger("clip_srt_bot")

_temp_cookie_files = set()

def _cleanup_temp_cookies():
    while _temp_cookie_files:
        try:
            path = _temp_cookie_files.pop()
            if os.path.exists(path):
                os.remove(path)
        except Exception as e:
            logger.error(f"Error cleaning up temp cookie file {path}: {e}")

atexit.register(_cleanup_temp_cookies)

def get_cookies_content(cookies_str: str) -> str:
    cookies_str = cookies_str.strip()
    if not cookies_str:
        return ""
    if '#' in cookies_str or '\t' in cookies_str:
        return cookies_str
    try:
        padded_str = cookies_str
        missing_padding = len(padded_str) % 4
        if missing_padding:
            padded_str += '=' * (4 - missing_padding)
        decoded_bytes = base64.b64decode(padded_str, validate=True)
        return decoded_bytes.decode('utf-8')
    except Exception:
        return cookies_str

from app.services.cookie_manager import cookie_manager
from app.services.proxy_manager import get_proxy_url

PROXY_RETRY_MARKERS = (
    "429", "403", "401", "too many requests", "forbidden", "unauthorized",
    "sign in to confirm", "not a bot", "confirm you're not a bot",
    "failed to extract any player response", "unable to download",
    "unable to extract", "video info extraction failed", "http error 5",
    # Instagram / TikTok login walls: HTML page returned instead of JSON
    "failed to parse json", "<!doctype", "login required", "checkpoint_required",
    "rate limit", "rate-limit", "temporarily blocked", "requested content is not available",
)

# Platforms known to be sensitive to datacenter-IP blocking. For these we always
# try the proxy after a failure, even when the error text is not a known marker.
PROXY_RETRY_HOSTS = (
    "youtube.com", "youtu.be", "instagram.com", "tiktok.com",
    "facebook.com", "fb.watch", "twitter.com", "x.com",
)

PROXY_MAX_ATTEMPTS = 2
PROXY_RETRY_DELAY_SECONDS = 4


def is_proxy_retryable_error(error: Exception) -> bool:
    """Returns True when a failure looks like an IP block/rate limit worth retrying via proxy."""
    text = str(error).lower()
    return any(marker in text for marker in PROXY_RETRY_MARKERS)


def should_retry_via_proxy(url: str, error: Exception) -> bool:
    """Retries known blocked platforms through the proxy regardless of the exact error text."""
    try:
        host = urllib.parse.urlsplit(url).netloc.lower()
    except Exception:
        host = ""
    if any(domain in host for domain in PROXY_RETRY_HOSTS):
        return True
    return is_proxy_retryable_error(error)


def is_instagram_url(url: str) -> bool:
    try:
        host = urllib.parse.urlsplit(url).netloc.lower()
    except Exception:
        return False
    return "instagram.com" in host


def save_remote_thumbnail(thumb_url: str, output_path: str) -> Optional[str]:
    """Best-effort download of a thumbnail image URL to output_path (no yt-dlp request)."""
    if not thumb_url:
        return None
    if os.path.exists(output_path) and os.path.getsize(output_path) > 0:
        return output_path
    try:
        req = urllib.request.Request(
            thumb_url,
            headers={'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'}
        )
        with urllib.request.urlopen(req, timeout=10) as resp, open(output_path, 'wb') as f:
            f.write(resp.read())
        if os.path.exists(output_path) and os.path.getsize(output_path) > 0:
            logger.info(f"Media poster saved to {output_path}")
            return output_path
    except Exception as e:
        logger.warning(f"Could not save remote thumbnail: {e}")
    return None

def _filter_cookie_domains(content: str, exclude_domains) -> str:
    """Drops Netscape cookie lines belonging to excluded domains (e.g. stale Instagram session)."""
    if not exclude_domains:
        return content
    kept = []
    for line in content.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith('#'):
            kept.append(line)
            continue
        domain = line.split('\t', 1)[0]
        if any(d in domain for d in exclude_domains):
            continue
        kept.append(line)
    return "\n".join(kept)


def _setup_cookie_file(ydl_opts: dict, exclude_domains=()) -> Optional[str]:
    """Applies cookie configuration to ydl_opts and returns temp_cookie_path if created."""
    temp_cookie_path = None
    
    # 1. Primary: Load active cookies from CookieManager (Web UI / DB / Storage)
    cookie_parts = []
    active_ui_cookies = cookie_manager.get_active_cookie_content()
    if active_ui_cookies:
        cookie_parts.append(active_ui_cookies)
    
    # 2. Secondary: Load cookies from environment variables if not already set or as supplement
    if settings.cookies:
        content = get_cookies_content(settings.cookies)
        if content and content not in cookie_parts:
            cookie_parts.append(content)
    if settings.youtube_cookies:
        content = get_cookies_content(settings.youtube_cookies)
        if content and content not in cookie_parts:
            cookie_parts.append(content)
    if settings.instagram_cookies:
        content = get_cookies_content(settings.instagram_cookies)
        if content and content not in cookie_parts:
            cookie_parts.append(content)
            
    if cookie_parts:
        combined_content = _filter_cookie_domains("\n".join(cookie_parts), exclude_domains)
        has_cookie_lines = any(
            line.strip() and not line.strip().startswith('#')
            for line in combined_content.splitlines()
        )
        if not has_cookie_lines:
            logger.info("No cookies left after excluding domains; continuing without a cookie file.")
            return None
        try:
            with tempfile.NamedTemporaryFile(delete=False, mode='w', suffix='.txt') as f:
                f.write(combined_content)
                temp_cookie_path = f.name
            _temp_cookie_files.add(temp_cookie_path)
            ydl_opts['cookiefile'] = temp_cookie_path
            logger.info("Using temporary cookie file created from CookieManager and environment variables.")
        except Exception as e:
            logger.error(f"Failed to create temporary cookie file: {e}")
    else:
        # Fallback to local cookie files if present
        for local_cookies in ['combined_cookies.txt', 'cookies.txt']:
            if os.path.exists(local_cookies):
                ydl_opts['cookiefile'] = local_cookies
                logger.info(f"Using local {local_cookies} file.")
                break
    return temp_cookie_path

URL_REGEX = re.compile(
    r'http[s]?://(?:[a-zA-Z]|[0-9]|[$-_@.&+]|[!*\\(\\),]|(?:%[0-9a-fA-F][0-9a-fA-F]))+'
)

YOUTUBE_ID_REGEX = re.compile(
    r'(?:youtu\.be/|youtube\.com/(?:watch\?(?:[^\s#]*&)?v=|shorts/|embed/|live/|v/))([A-Za-z0-9_-]{11})(?:[?&#]|$)'
)


def extract_youtube_video_id(url: str) -> Optional[str]:
    """Extracts the 11-char YouTube video id from common URL shapes."""
    if not url:
        return None
    match = YOUTUBE_ID_REGEX.search(url.strip())
    return match.group(1) if match else None


def download_youtube_thumbnail(video_id: str, output_path: str) -> Optional[str]:
    """Downloads a YouTube poster directly from the i.ytimg.com CDN (no yt-dlp request needed)."""
    for variant in ("maxresdefault.jpg", "hqdefault.jpg"):
        thumb_url = f"https://i.ytimg.com/vi/{video_id}/{variant}"
        try:
            req = urllib.request.Request(
                thumb_url,
                headers={'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'}
            )
            with urllib.request.urlopen(req, timeout=10) as resp, open(output_path, 'wb') as f:
                f.write(resp.read())
            if os.path.exists(output_path) and os.path.getsize(output_path) > 0:
                logger.info(f"YouTube poster downloaded directly from CDN ({variant}) to {output_path}")
                return output_path
        except Exception as e:
            logger.warning(f"CDN poster {variant} failed for {video_id}: {e}")
    return None


class DownloaderService:
    """Service to handle Telegram media downloads and web media downloads via yt-dlp."""

    @staticmethod
    def sanitize_filename(channel: Optional[str] = None, title: Optional[str] = None, ext: str = ".mkv") -> str:
        r"""
        Sanitizes channel and title into clean OS filename `{channel_name} - {title}{ext}` or `{title}{ext}`.
        Strips illegal characters (/, \, :, *, ?, ", <, >, |) and limits total base name length to ~100 chars.
        """
        ch_clean = (channel or "").strip()
        ti_clean = (title or "").strip()

        if not ch_clean:
            ch_clean = "Unknown Channel"
        if not ti_clean:
            ti_clean = "Video"

        if channel is None and ti_clean != "Video":
            raw_name = ti_clean
        else:
            raw_name = f"{ch_clean} - {ti_clean}"

        # Strip illegal characters: /, \, :, *, ?, ", <, >, |, control characters
        sanitized = re.sub(r'[/\\:*?"<>|]', '', raw_name)
        sanitized = re.sub(r'\s+', ' ', sanitized).strip()
        if not sanitized:
            sanitized = "Unknown Channel - Video"

        # Limit total file name length to ~100 characters max
        if len(sanitized) > 100:
            sanitized = sanitized[:100].strip()

        if not ext.startswith("."):
            ext = f".{ext}"

        return f"{sanitized}{ext}"

    @staticmethod
    def extract_url(text: str) -> Optional[str]:
        """Extracts the first valid HTTP/HTTPS URL from a text message."""
        if not text:
            return None
        match = URL_REGEX.search(text)
        return match.group(0) if match else None

    @staticmethod
    async def download_telegram_file(bot: Bot, file_id: str, destination_path: str) -> str:
        """Downloads a file directly from Telegram servers."""
        logger.info(f"Downloading Telegram file_id={file_id} to {destination_path}")
        tg_file = await bot.get_file(file_id)
        await tg_file.download_to_drive(custom_path=destination_path)
        logger.info(f"Telegram file saved to {destination_path}")
        return destination_path

    @staticmethod
    async def fetch_web_thumbnail(url: str, output_path: str) -> Optional[str]:
        """
        Fetches a poster before downloading the media payload.

        YouTube posters come straight from the i.ytimg.com CDN (no yt-dlp request).
        Other platforms are skipped here on purpose: an extra extract_info request
        doubles the load on Instagram/TikTok (which are already rate-limited) and
        used to break the whole request. Their poster is captured from the info
        returned by the real download instead (see download_web_media).
        """
        video_id = extract_youtube_video_id(url)
        if video_id:
            return download_youtube_thumbnail(video_id, output_path)
        return None

    @staticmethod
    async def download_web_media(url: str, output_dir: str) -> Tuple[str, str, str]:
        """
        Downloads video or audio from web URLs (YouTube, Twitter/X, TikTok, Instagram, etc.) using yt-dlp.
        Returns a tuple of (downloaded_path, title, channel).
        """
        os.makedirs(output_dir, exist_ok=True)
        outtmpl = os.path.join(output_dir, "%(id)s.%(ext)s")

        ydl_opts = {
            'verbose': True,
            'logger': logger,
            'format': 'bestvideo[ext=mp4]+bestaudio[ext=m4a]/bestvideo+bestaudio/best',
            'merge_output_format': 'mp4',
            'outtmpl': outtmpl,
            'noplaylist': True,
            'max_filesize': 50 * 1024 * 1024,  # 50 MB limit
            'http_headers': {
                'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/133.0.0.0 Safari/537.36',
                'Accept-Language': 'en-US,en;q=0.9',
            }
        }

        temp_cookie_path = _setup_cookie_file(ydl_opts)

        logger.info(f"Downloading media from URL: {url} via yt-dlp...")

        def _do_download(proxy_url: Optional[str] = None, extra_opts: Optional[dict] = None):
            opts = dict(ydl_opts)
            if extra_opts:
                opts.update(extra_opts)
            if proxy_url:
                opts['proxy'] = proxy_url
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=True)
                if not info:
                    raise RuntimeError(f"Could not extract info for URL {url}")

                if 'entries' in info and info['entries']:
                    info = info['entries'][0]

                title = info.get("title") or info.get("fulltitle") or "Video"
                channel = info.get("channel") or info.get("uploader") or info.get("uploader_id") or "Unknown Channel"

                # Poster comes from the info we already fetched, so no extra API request.
                thumb_url = info.get("thumbnail")
                if not thumb_url and info.get("thumbnails"):
                    thumb_url = info["thumbnails"][-1].get("url")
                if thumb_url:
                    save_remote_thumbnail(thumb_url, os.path.join(output_dir, "poster.jpg"))

                filename = ydl.prepare_filename(info)
                # If downloaded file has different extension (e.g. mkv/webm), locate actual downloaded file
                if os.path.exists(filename):
                    return filename, str(title), str(channel)

                # Search for file matching id
                file_id = info.get("id")
                if file_id:
                    for f in os.listdir(output_dir):
                        if file_id in f:
                            return os.path.join(output_dir, f), str(title), str(channel)

                raise RuntimeError(f"Could not locate downloaded file for {url}")

        try:
            downloaded_path, title, channel = await asyncio.to_thread(_do_download)
            logger.info(f"Web media downloaded successfully: {downloaded_path} (Title: {title}, Channel: {channel})")
            return downloaded_path, title, channel
        except Exception as e:
            logger.warning(f"Direct yt-dlp download failed for {url}: {e}")

            if not should_retry_via_proxy(url, e):
                logger.error(f"yt-dlp download failed for {url}: {e}")
                raise RuntimeError(f"Media download failed: {str(e)[:200]}")

            proxy_url = get_proxy_url()
            if not proxy_url:
                logger.error(f"yt-dlp download failed and no proxy is available for {url}: {e}")
                raise RuntimeError(f"Media download failed: {str(e)[:200]}")

            last_error: Exception = e
            for attempt in range(1, PROXY_MAX_ATTEMPTS + 1):
                if attempt > 1:
                    delay = PROXY_RETRY_DELAY_SECONDS * attempt
                    logger.warning(f"Waiting {delay}s before proxy retry {attempt}/{PROXY_MAX_ATTEMPTS} for {url}...")
                    await asyncio.sleep(delay)
                logger.warning(f"Retrying yt-dlp download via proxy ({proxy_url}) - attempt {attempt}/{PROXY_MAX_ATTEMPTS} for {url}...")
                try:
                    downloaded_path, title, channel = await asyncio.to_thread(_do_download, proxy_url)
                    logger.info(f"Web media downloaded successfully via proxy: {downloaded_path} (Title: {title}, Channel: {channel})")
                    return downloaded_path, title, channel
                except Exception as proxy_error:
                    last_error = proxy_error
                    logger.error(f"yt-dlp download via proxy failed (attempt {attempt}/{PROXY_MAX_ATTEMPTS}) for {url}: {proxy_error}")
                    # Only keep retrying when it still looks like a block/rate limit.
                    if not is_proxy_retryable_error(proxy_error):
                        break

            # Instagram: a rotated/stale session cookie causes 401/login-wall failures.
            # Public reels work without a session, so try once more with Instagram
            # cookies stripped while keeping YouTube/general cookies untouched.
            if is_instagram_url(url):
                logger.warning("Instagram still failed; retrying via proxy without Instagram session cookies...")
                no_ig_opts: dict = {}
                no_ig_cookie_path = _setup_cookie_file(no_ig_opts, exclude_domains=("instagram.com",))
                try:
                    downloaded_path, title, channel = await asyncio.to_thread(
                        _do_download, proxy_url, {'cookiefile': no_ig_cookie_path}
                    )
                    logger.info(f"Web media downloaded successfully via proxy without Instagram cookies: {downloaded_path} (Title: {title}, Channel: {channel})")
                    return downloaded_path, title, channel
                except Exception as no_cookie_error:
                    last_error = no_cookie_error
                    logger.error(f"Cookie-less Instagram download via proxy failed for {url}: {no_cookie_error}")
                finally:
                    if no_ig_cookie_path:
                        try:
                            if os.path.exists(no_ig_cookie_path):
                                os.remove(no_ig_cookie_path)
                            _temp_cookie_files.discard(no_ig_cookie_path)
                        except Exception as e:
                            logger.error(f"Failed to remove temporary cookie file {no_ig_cookie_path}: {e}")

            raise RuntimeError(f"Media download failed: {str(last_error)[:200]}")
        finally:
            if temp_cookie_path:
                try:
                    if os.path.exists(temp_cookie_path):
                        os.remove(temp_cookie_path)
                    _temp_cookie_files.discard(temp_cookie_path)
                except Exception as e:
                    logger.error(f"Failed to remove temporary cookie file {temp_cookie_path}: {e}")


