"""
Proxy manager for yt-dlp.

Supports two configuration styles via environment variables:

1. ``YTDLP_PROXY``: a ready-to-use proxy URL (e.g. ``socks5h://127.0.0.1:1080``
   or ``http://user:pass@host:port``). Takes precedence.
2. ``SHADOWSOCKS_URL``: an ``ss://`` link. A local ``ss-local`` SOCKS5 client is
   started on demand (``SHADOWSOCKS_LOCAL_PORT``, default 1080) and yt-dlp is
   pointed at it.

The proxy is only used as a fallback: downloads always try a direct connection
first and retry through the proxy when YouTube returns 429/403/bot-check errors.
"""
import atexit
import base64
import logging
import os
import shutil
import subprocess
import threading
import time
from typing import Any, Dict, Optional
from urllib.parse import unquote, urlsplit

from app.config import settings

logger = logging.getLogger("clip_srt_bot")

_lock = threading.Lock()
_process: Optional[subprocess.Popen] = None
_proxy_url: Optional[str] = None
_missing_client_warned = False


def _decode_base64(value: str) -> str:
    """Decodes URL-safe or standard base64, tolerating missing padding."""
    padded = value + "=" * ((4 - len(value) % 4) % 4)
    try:
        return base64.urlsafe_b64decode(padded).decode("utf-8")
    except Exception:
        return base64.b64decode(padded).decode("utf-8")


def parse_shadowsocks_url(url: str) -> Optional[Dict[str, Any]]:
    """
    Parses both legacy (``ss://base64(method:password@host:port)``) and
    SIP002 (``ss://base64(method:password)@host:port``) Shadowsocks URLs.
    """
    if not url:
        return None
    raw = url.strip()
    if not raw.lower().startswith("ss://"):
        return None

    raw = raw[5:].split("#", 1)[0]
    # Plugins (e.g. obfs-local) are not supported; drop the query string.
    raw = raw.split("?", 1)[0]

    if "@" in raw:
        userinfo, host_port = raw.rsplit("@", 1)
    else:
        try:
            decoded = _decode_base64(raw)
        except Exception:
            return None
        if "@" not in decoded:
            return None
        userinfo, host_port = decoded.rsplit("@", 1)

    # Userinfo can be either base64(method:password) or plain percent-encoded.
    credentials = None
    try:
        decoded_userinfo = _decode_base64(userinfo)
        if ":" in decoded_userinfo:
            credentials = decoded_userinfo
    except Exception:
        credentials = None
    if credentials is None:
        credentials = unquote(userinfo)

    if ":" not in credentials:
        return None
    method, password = credentials.split(":", 1)

    try:
        parsed = urlsplit("//" + host_port)
        host = parsed.hostname
        port = parsed.port
    except ValueError:
        return None

    if not host or not port:
        return None

    return {
        "host": host,
        "port": int(port),
        "method": method.strip(),
        "password": password,
    }


def _stop_process() -> None:
    global _process
    proc = _process
    _process = None
    if proc and proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass


atexit.register(_stop_process)


def ensure_shadowsocks_running() -> Optional[str]:
    """Starts ``ss-local`` if needed and returns its SOCKS5 URL, or None on failure."""
    global _process, _proxy_url, _missing_client_warned

    with _lock:
        if _proxy_url and _process and _process.poll() is None:
            return _proxy_url

        ss_url = (settings.shadowsocks_url or "").strip()
        if not ss_url:
            return None

        config = parse_shadowsocks_url(ss_url)
        if not config:
            logger.error("SHADOWSOCKS_URL is set but could not be parsed.")
            return None

        ss_local = shutil.which("ss-local")
        if not ss_local:
            if not _missing_client_warned:
                logger.error(
                    "SHADOWSOCKS_URL is set but the 'ss-local' binary was not found in the container."
                )
                _missing_client_warned = True
            return None

        local_port = int(getattr(settings, "shadowsocks_local_port", 1080) or 1080)
        cmd = [
            ss_local,
            "-s", config["host"],
            "-p", str(config["port"]),
            "-k", config["password"],
            "-m", config["method"],
            "-b", "127.0.0.1",
            "-l", str(local_port),
        ]

        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            time.sleep(1.5)
            if proc.poll() is not None:
                logger.error("ss-local exited immediately (exit code %s).", proc.returncode)
                return None
        except Exception as e:
            logger.error(f"Failed to start ss-local: {e}")
            return None

        _process = proc
        _proxy_url = f"socks5h://127.0.0.1:{local_port}"
        logger.info(
            "Started Shadowsocks client for %s:%s (method %s) on %s.",
            config["host"], config["port"], config["method"], _proxy_url,
        )
        return _proxy_url


def get_proxy_url() -> Optional[str]:
    """Returns the configured proxy URL, starting Shadowsocks if necessary."""
    explicit = (settings.ytdlp_proxy or "").strip()
    if explicit:
        return explicit
    return ensure_shadowsocks_running()
