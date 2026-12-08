import asyncio
import logging
import threading
import time
from typing import Optional

import requests
from groq import Groq

try:
    from google import genai
except ImportError:
    genai = None

from app.config import settings
from app.services.proxy_manager import get_proxy_url
from app.utils.srt import clean_srt_response, parse_srt_blocks

logger = logging.getLogger("clip_srt_bot")


def mask_key(key: str) -> str:
    """Masks an API key for safe logging output."""
    if not key:
        return "None"
    if len(key) <= 10:
        return key[:2] + "..." + key[-2:]
    return key[:6] + "..." + key[-4:]


GEMINI_DEFAULT_MODEL = "gemini-3.5-flash-lite"
GEMINI_MAX_ATTEMPTS = 3


def is_transient_gemini_error(exc: Exception) -> bool:
    """Returns True for retryable Gemini errors (503 high demand, 429, timeouts)."""
    text = str(exc).lower()
    markers = (
        "503", "429", "500", "unavailable", "high demand",
        "overloaded", "resource_exhausted", "deadline", "timed out", "timeout",
    )
    return any(marker in text for marker in markers)


def get_gemini_model_name() -> str:
    """Resolves the configured Gemini model, falling back to a supported default."""
    return (getattr(settings, "gemini_model", "") or GEMINI_DEFAULT_MODEL).strip()


async def generate_gemini_text(api_key: str, prompt: str) -> str:
    """
    Calls Gemini with exponential backoff for transient errors.
    Model is resolved from GEMINI_MODEL (default: gemini-3.5-flash-lite).
    """
    if genai is None:
        raise RuntimeError("google-genai is not installed.")

    model_name = get_gemini_model_name()

    def _call() -> str:
        client = genai.Client(api_key=api_key)
        response = client.models.generate_content(model=model_name, contents=prompt)
        return response.text

    last_exception: Optional[Exception] = None
    for attempt in range(GEMINI_MAX_ATTEMPTS):
        try:
            return await asyncio.to_thread(_call)
        except Exception as e:
            last_exception = e
            if attempt < GEMINI_MAX_ATTEMPTS - 1 and is_transient_gemini_error(e):
                delay = 2 ** attempt
                logger.warning(
                    f"Gemini model {model_name} transient error (attempt {attempt + 1}/{GEMINI_MAX_ATTEMPTS}): {e}. Retrying in {delay}s..."
                )
                await asyncio.sleep(delay)
                continue
            raise

    raise last_exception  # type: ignore[misc]


GOOGLE_TRANSLATE_URL = "https://clients5.google.com/translate_a/t"
GOOGLE_MAX_ATTEMPTS = 3
GOOGLE_CHUNK_CHAR_LIMIT = 3000


def is_google_rate_limit(exc: Exception) -> bool:
    """Returns True for Google anti-bot / rate-limit responses."""
    text = str(exc).lower()
    return "429" in text or "too many requests" in text or "sorry" in text


def google_translate_text(text: str, proxies: Optional[dict] = None) -> str:
    """
    Calls Google's public `clients5` dictionary endpoint (the one Chrome uses),
    which is far more tolerant than the `translate.google.com/m` page that
    deep-translator hit (that page now returns HTTP 429 /sorry for datacenter IPs).
    """
    response = requests.get(
        GOOGLE_TRANSLATE_URL,
        params={
            "client": "dict-chrome-ex",
            "sl": "auto",
            "tl": "fa",
            "q": text,
        },
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/133.0.0.0 Safari/537.36",
            "Accept-Language": "en-US,en;q=0.9",
        },
        proxies=proxies,
        timeout=30,
    )
    if response.status_code == 429:
        raise RuntimeError("Google Translate HTTP 429 Too Many Requests")
    response.raise_for_status()

    try:
        data = response.json()
    except ValueError as e:
        raise RuntimeError(f"Google Translate returned non-JSON response: {e}")

    parts = []
    if isinstance(data, list):
        for item in data:
            if isinstance(item, list) and item and isinstance(item[0], str):
                parts.append(item[0])
            elif isinstance(item, str):
                parts.append(item)

    translated = "".join(parts).strip()
    if not translated:
        raise RuntimeError("Google Translate returned an empty translation")
    return translated


class TranslationService:
    """Service for translating SRT subtitles into Persian using Google Translate or AI models (Gemini/Groq)."""

    _counter_lock = threading.Lock()
    _key_index = 0

    def __init__(self, api_key: Optional[str] = None):
        self.explicit_key = api_key

    @classmethod
    def get_next_gemini_api_key(cls) -> Optional[str]:
        """Gets the next API key in round-robin order from configured Gemini keys."""
        keys = settings.get_gemini_api_keys()
        if not keys:
            return None
        with cls._counter_lock:
            key = keys[cls._key_index % len(keys)]
            cls._key_index = (cls._key_index + 1) % len(keys)
            return key

    async def translate_to_persian(self, srt_content: str, engine: str = "ai") -> str:
        """
        Translates input SRT content into Persian (Farsi).
        
        Args:
            srt_content: Raw SRT subtitle content.
            engine: "google" for Google Translate, or "ai" for Gemini AI (with Groq fallback).
        """
        if not srt_content.strip():
            raise ValueError("Input SRT content is empty.")

        if engine == "google":
            return await self.translate_with_google(srt_content)
        else:
            return await self.translate_with_ai(srt_content)

    async def translate_with_google(self, srt_content: str) -> str:
        """
        Translates SRT content to Persian block-by-block using Google's public
        `clients5` dictionary endpoint (the one used by Chrome), which is much more
        tolerant than the `translate.google.com/m` page that deep-translator hit.
        Falls back to the SOCKS/Shadowsocks proxy when the direct call is blocked.
        Preserves exact timestamps and indices while preventing hallucinations/truncation.
        """
        blocks = parse_srt_blocks(srt_content)
        if not blocks:
            raise ValueError("Failed to parse SRT blocks for Google Translation.")

        logger.info(f"Translating {len(blocks)} subtitle blocks using Google Translate endpoint...")

        def _do_google_translate(blocks_list, proxies=None):
            delimiter = "\n⟦§⟧\n"

            # Group blocks into chunks of at most GOOGLE_CHUNK_CHAR_LIMIT characters
            chunks = []
            current_chunk = []
            current_length = 0

            for b in blocks_list:
                clean_text = b["text"].replace(delimiter.strip(), " ").strip()
                if not clean_text:
                    clean_text = "..."

                added_length = len(clean_text) + len(delimiter)
                if current_chunk and (current_length + added_length > GOOGLE_CHUNK_CHAR_LIMIT):
                    chunks.append(current_chunk)
                    current_chunk = [clean_text]
                    current_length = len(clean_text)
                else:
                    current_chunk.append(clean_text)
                    current_length += added_length

            if current_chunk:
                chunks.append(current_chunk)

            logger.info(f"Split {len(blocks_list)} blocks into {len(chunks)} Google Translate chunk(s) (<= {GOOGLE_CHUNK_CHAR_LIMIT} chars each).")

            translated_texts = []
            for idx, chunk in enumerate(chunks):
                if idx > 0:
                    time.sleep(0.8)  # Delay between chunks to be gentle with Google

                joined_text = delimiter.join(chunk)
                res = None
                for attempt in range(GOOGLE_MAX_ATTEMPTS):
                    try:
                        res = google_translate_text(joined_text, proxies=proxies)
                        break
                    except Exception as ex:
                        if attempt < GOOGLE_MAX_ATTEMPTS - 1 and is_google_rate_limit(ex):
                            delay = 3 * (attempt + 1)
                            logger.warning(
                                f"Google Translate rate-limited (attempt {attempt + 1}/{GOOGLE_MAX_ATTEMPTS}); retrying in {delay}s..."
                            )
                            time.sleep(delay)
                            continue
                        raise

                if not res:
                    translated_texts.extend(chunk)
                    continue

                parts = res.split("⟦§⟧")
                if len(parts) == len(chunk):
                    translated_texts.extend([p.strip() for p in parts])
                else:
                    # In case Google altered delimiters, fall back to line splitting or chunk
                    lines = [line.strip() for line in res.splitlines() if line.strip() and line.strip() != "⟦§⟧"]
                    if len(lines) == len(chunk):
                        translated_texts.extend(lines)
                    elif len(chunk) == 1:
                        translated_texts.append(res.strip())
                    else:
                        translated_texts.extend([res.strip()] * len(chunk))

            translated_blocks = []
            for idx, b in enumerate(blocks_list):
                trans_text = translated_texts[idx] if idx < len(translated_texts) else b["text"]
                translated_blocks.append(
                    f"{b['index']}\n{b['time']}\n{trans_text}\n"
                )
            return "\n".join(translated_blocks)

        try:
            result = await asyncio.to_thread(_do_google_translate, blocks)
            logger.info("Persian subtitle translation completed successfully via Google Translate.")
            return result
        except Exception as e:
            logger.warning(f"Google Translate direct attempt failed: {e}")
            if not is_google_rate_limit(e):
                raise RuntimeError(f"Google Translate error: {e}")

            proxy_url = get_proxy_url()
            if not proxy_url:
                raise RuntimeError(
                    "سرویس ترجمه گوگل از این سرور در دسترس نیست (محدودیت IP). "
                    "لطفاً از موتور هوش مصنوعی برای ترجمه استفاده کنید."
                )

            proxies = {"http": proxy_url, "https": proxy_url}
            logger.warning(f"Retrying Google Translate through proxy ({proxy_url})...")
            try:
                result = await asyncio.to_thread(_do_google_translate, blocks, proxies)
                logger.info("Persian subtitle translation completed successfully via Google Translate (proxy).")
                return result
            except Exception as proxy_error:
                logger.error(f"Google Translate via proxy failed: {proxy_error}")
                raise RuntimeError(f"Google Translate error: {proxy_error}")

    async def translate_with_ai(self, srt_content: str) -> str:
        """
        Translates input SRT content into fluent Persian (Farsi) using Gemini AI first.
        Preserves exact timestamps and line numbering.
        Falls back to Groq API (openai/gpt-oss-120b) if Gemini is unavailable or fails.
        """
        system_prompt = (
            "You are a professional subtitle translator.\n"
            "Translate the text in the SRT subtitle file into fluent, natural, and modern Persian (Farsi).\n\n"
            "STRICT INSTRUCTIONS:\n"
            "1. Keep exact same numeric sequence and timestamp ranges (`HH:MM:SS,mmm --> HH:MM:SS,mmm`).\n"
            "2. Translate only the subtitle text lines into Persian.\n"
            "3. Do NOT alter timestamps or subtitle block structure.\n"
            "4. Output ONLY valid SRT content without any markdown intro/outro or explanations."
        )

        user_prompt = f"INPUT SRT:\n{srt_content}"

        # 1. Primary: Gemini AI (preferred for Persian quality)
        gemini_keys = settings.get_gemini_api_keys()
        gemini_last_error: Optional[Exception] = None
        if gemini_keys and genai is not None:
            max_attempts = len(gemini_keys)
            full_prompt = f"{system_prompt}\n\n{user_prompt}"
            for attempt in range(max_attempts):
                api_key = self.get_next_gemini_api_key()
                if not api_key:
                    break

                masked = mask_key(api_key)
                logger.info(f"Sending SRT content to Gemini using key [{masked}] (attempt {attempt + 1}/{max_attempts})...")

                try:
                    raw_response = await generate_gemini_text(api_key, full_prompt)
                    if raw_response:
                        clean_srt = clean_srt_response(raw_response)
                        logger.info(f"Persian subtitle translation completed successfully via Gemini AI with key [{masked}].")
                        return clean_srt
                except Exception as e:
                    logger.warning(f"Gemini translation failed with key [{masked}]: {e}")
                    gemini_last_error = e
        else:
            logger.info("No Gemini API keys configured; using Groq for translation.")

        # 2. Fallback: Groq API
        groq_key = self.explicit_key or settings.groq_api_key
        model_name = settings.groq_translate_model or "openai/gpt-oss-120b"
        if groq_key:
            masked = mask_key(groq_key)
            logger.info(f"Fallback: Sending SRT content to Groq API ({model_name}) using key [{masked}]...")

            def _do_groq_translate(key: str):
                client = Groq(api_key=key)
                response = client.chat.completions.create(
                    model=model_name,
                    messages=[
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt},
                    ],
                    temperature=0.3,
                )
                return response.choices[0].message.content

            try:
                raw_response = await asyncio.to_thread(_do_groq_translate, groq_key)
                if raw_response:
                    clean_srt = clean_srt_response(raw_response)
                    logger.info("Persian subtitle translation completed successfully via Groq fallback.")
                    return clean_srt
            except Exception as e:
                logger.warning(f"Groq API translation failed with key [{masked}]: {e}")
                if gemini_last_error is not None:
                    raise RuntimeError(
                        f"Translation failed on both Gemini and Groq. "
                        f"Last Gemini error: {gemini_last_error}; Groq error: {e}"
                    )
                raise RuntimeError(f"Groq translation error: {e}")

        if gemini_last_error is not None:
            raise RuntimeError(
                f"Gemini translation failed and no GROQ_API_KEY is configured. Last Gemini error: {gemini_last_error}"
            )

        raise RuntimeError("No valid API key (GEMINI_API_KEY or GROQ_API_KEY) configured for translation.")

    async def generate_persian_subject(self, srt_content: str) -> str:
        """
        Analyzes the first 10 text blocks of input SRT content and generates a short Persian subject/headline.
        Uses Gemini AI first, with fallback to Groq.
        """
        if not srt_content.strip():
            return "خلاصه ویدیو"

        blocks = parse_srt_blocks(srt_content)
        if not blocks:
            return "خلاصه ویدیو"

        first_10_texts = [b["text"].strip() for b in blocks[:10] if b.get("text")]
        if not first_10_texts:
            return "خلاصه ویدیو"

        sample_text = "\n".join(first_10_texts)

        system_prompt = (
            "You are an expert Persian copywriter and content strategist.\n"
            "Analyze the following transcript excerpt (the first spoken lines) and summarize the core subject/topic into a short, attractive, engaging headline in Persian (Farsi).\n\n"
            "STRICT INSTRUCTIONS:\n"
            "1. Output ONLY the Persian title (3 to 7 words max).\n"
            "2. Do NOT use markdown, emojis, quotes, prefixes, intros, or explanations.\n"
            "3. Ensure the subject is fluent and grammatically correct Persian."
        )
        user_prompt = f"TRANSCRIPT EXCERPT:\n{sample_text}"

        groq_key = self.explicit_key or settings.groq_api_key
        model_name = settings.groq_translate_model or "openai/gpt-oss-120b"

        def _clean_subject(text: str) -> str:
            cleaned = text.strip().strip('"\'`').replace('\n', ' ')
            if cleaned.startswith("موضوع:"):
                cleaned = cleaned[6:].strip()
            elif cleaned.startswith("عنوان:"):
                cleaned = cleaned[6:].strip()
            return cleaned or "خلاصه ویدیو"

        # 1. Primary: Gemini AI
        gemini_keys = settings.get_gemini_api_keys()
        if gemini_keys and genai is not None:
            max_attempts = len(gemini_keys)
            full_prompt = f"{system_prompt}\n\n{user_prompt}"
            for attempt in range(max_attempts):
                api_key = self.get_next_gemini_api_key()
                if not api_key:
                    break

                masked = mask_key(api_key)
                logger.info(f"Generating Persian subject via Gemini using key [{masked}] (attempt {attempt + 1}/{max_attempts})...")

                try:
                    raw_response = await generate_gemini_text(api_key, full_prompt)
                    if raw_response:
                        subj = _clean_subject(raw_response)
                        logger.info(f"Generated Persian subject via Gemini: {subj}")
                        return subj
                except Exception as e:
                    logger.warning(f"Gemini subject generation failed with key [{masked}]: {e}")

        # 2. Fallback: Groq
        if groq_key:
            masked = mask_key(groq_key)
            logger.info(f"Fallback: Generating Persian subject via Groq API ({model_name})...")

            def _do_groq_subject(key: str):
                client = Groq(api_key=key)
                response = client.chat.completions.create(
                    model=model_name,
                    messages=[
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt},
                    ],
                    temperature=0.3,
                )
                return response.choices[0].message.content

            try:
                raw_response = await asyncio.to_thread(_do_groq_subject, groq_key)
                if raw_response:
                    subj = _clean_subject(raw_response)
                    logger.info(f"Generated Persian subject via Groq fallback: {subj}")
                    return subj
            except Exception as e:
                logger.warning(f"Groq subject generation failed: {e}")

        return "خلاصه ویدیو"


