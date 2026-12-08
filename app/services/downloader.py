import asyncio
import base64
import logging
import os
import re
import tempfile
import atexit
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
    "429", "403", "too many requests", "forbidden",
    "sign in to confirm", "not a bot", "confirm you're not a bot",
    "failed to extract any player response", "unable to download",
    "unable to extract", "http error 5",
)


def is_proxy_retryable_error(error: Exception) -> bool:
    """Returns True when a failure looks like a YouTube IP block/rate limit worth retrying via proxy."""
    text = str(error).lower()
    return any(marker in text for marker in PROXY_RETRY_MARKERS)

def _setup_cookie_file(ydl_opts: dict) -> Optional[str]:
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
        try:
            combined_content = "\n".join(cookie_parts)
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
        Fetches web media thumbnail without downloading the video payload.
        Saves thumbnail image to output_path and returns output_path if successful.
        For YouTube, the poster is fetched straight from i.ytimg.com CDN without an extra yt-dlp request.
        """
        video_id = extract_youtube_video_id(url)
        if video_id:
            return download_youtube_thumbnail(video_id, output_path)

        ydl_opts = {
            'verbose': True,
            'skip_download': True,
            'logger': logger,
            'http_headers': {
                'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/133.0.0.0 Safari/537.36',
                'Accept-Language': 'en-US,en;q=0.9',
            }
        }
        temp_cookie_path = _setup_cookie_file(ydl_opts)

        def _get_thumb():
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(url, download=False)
                if not info:
                    return None
                thumb_url = info.get('thumbnail')
                if not thumb_url and info.get('thumbnails'):
                    thumb_url = info['thumbnails'][-1].get('url')
                if not thumb_url:
                    return None

                req = urllib.request.Request(
                    thumb_url,
                    headers={'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'}
                )
                with urllib.request.urlopen(req, timeout=10) as resp, open(output_path, 'wb') as f:
                    f.write(resp.read())

                if os.path.exists(output_path) and os.path.getsize(output_path) > 0:
                    logger.info(f"Web thumbnail downloaded successfully to {output_path}")
                    return output_path
                return None

        try:
            return await asyncio.to_thread(_get_thumb)
        except Exception as e:
            logger.warning(f"Could not fetch web thumbnail for {url}: {e}")
            return None
        finally:
            if temp_cookie_path:
                try:
                    if os.path.exists(temp_cookie_path):
                        os.remove(temp_cookie_path)
                    _temp_cookie_files.discard(temp_cookie_path)
                except Exception as e:
                    logger.error(f"Failed to remove temporary cookie file {temp_cookie_path}: {e}")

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

        def _do_download(proxy_url: Optional[str] = None):
            opts = dict(ydl_opts)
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

            proxy_url = get_proxy_url() if is_proxy_retryable_error(e) else None
            if not proxy_url:
                logger.error(f"yt-dlp download failed for {url}: {e}")
                raise RuntimeError(f"Media download failed: {str(e)[:200]}")

            logger.warning(f"Retrying yt-dlp download via proxy ({proxy_url}) for {url}...")
            try:
                downloaded_path, title, channel = await asyncio.to_thread(_do_download, proxy_url)
                logger.info(f"Web media downloaded successfully via proxy: {downloaded_path} (Title: {title}, Channel: {channel})")
                return downloaded_path, title, channel
            except Exception as proxy_error:
                logger.error(f"yt-dlp download via proxy failed for {url}: {proxy_error}")
                raise RuntimeError(f"Media download failed: {str(proxy_error)[:200]}")
        finally:
            if temp_cookie_path:
                try:
                    if os.path.exists(temp_cookie_path):
                        os.remove(temp_cookie_path)
                    _temp_cookie_files.discard(temp_cookie_path)
                except Exception as e:
                    logger.error(f"Failed to remove temporary cookie file {temp_cookie_path}: {e}")


