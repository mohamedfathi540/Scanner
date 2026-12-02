from ..OCRInterface import OCRInterface
from typing import Optional, List
import logging
import time
import threading

logger = logging.getLogger("uvicorn.error")


class GeminiOCRProvider(OCRInterface):
    """OCR provider using Google Gemini Vision AI with API key rotation."""

    is_vision_provider = True

    def __init__(self, api_key: str = None, model_id: str = "gemini-2.0-flash",
                 api_keys: List[str] = None):
        self.model_id = model_id

        # Build the key pool: prefer explicit list, fall back to single key
        self.api_keys: List[str] = []
        if api_keys:
            self.api_keys = [k.strip() for k in api_keys if k and k.strip()]
        if not self.api_keys and api_key:
            self.api_keys = [api_key.strip()]

        # Round-robin state (thread-safe)
        self._key_index = 0
        self._lock = threading.Lock()

        # Pre-build a client for the first key (lazy-rotated on errors)
        self.client = None
        if self.api_keys:
            self._build_client(0)

        if self.api_keys:
            logger.info(
                "GeminiOCRProvider initialized with %d API key(s), model=%s",
                len(self.api_keys), self.model_id,
            )
        else:
            logger.warning("GeminiOCRProvider: no API keys provided")

    # ── Internal helpers ────────────────────────────────────────────

    def _build_client(self, index: int):
        """Create a genai Client for the key at the given index."""
        from google import genai
        self.client = genai.Client(api_key=self.api_keys[index])
        self._key_index = index

    def _rotate_key(self) -> bool:
        """
        Advance to the next API key and rebuild the client.
        Returns True if a new key was activated, False if we've wrapped
        back to the starting key (all keys exhausted in this cycle).
        """
        if len(self.api_keys) <= 1:
            return False

        with self._lock:
            next_index = (self._key_index + 1) % len(self.api_keys)
            self._build_client(next_index)
            # Mask the key for logging (show first 10 + last 4 chars)
            key = self.api_keys[next_index]
            masked = key[:10] + "..." + key[-4:] if len(key) > 14 else "***"
            logger.info(
                "Rotated to Gemini API key %d/%d (%s)",
                next_index + 1, len(self.api_keys), masked,
            )
            return True

    # ── Main OCR method ─────────────────────────────────────────────

    def ocr_image(self, image_path: str, prompt: str = None,
                  max_output_tokens: int = 8192,
                  temperature: float = 0.2) -> Optional[str]:
        """
        Send image to Gemini Vision and return the model's text response.
        Includes retry logic with automatic key rotation on rate limits.
        """
        import os
        from google.genai import types

        if not self.client:
            logger.error("Gemini client is not initialized")
            return None

        if not self.model_id:
            logger.error("Gemini OCR model is not set")
            return None

        max_output_tokens = max_output_tokens or 8192
        temperature = temperature or 0.2

        # Read image bytes
        with open(image_path, "rb") as f:
            image_bytes = f.read()

        # Detect MIME type
        ext = os.path.splitext(image_path)[1].lower()
        mime_map = {
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".png": "image/png",
            ".webp": "image/webp",
            ".pdf": "application/pdf",
        }
        mime_type = mime_map.get(ext, "image/jpeg")

        generation_config = types.GenerateContentConfig(
            max_output_tokens=max_output_tokens,
            temperature=temperature,
        )

        # Total attempts = retries_per_key × number_of_keys
        retries_per_key = 2
        total_keys = len(self.api_keys)
        max_attempts = retries_per_key * total_keys
        starting_key_index = self._key_index

        for attempt in range(max_attempts):
            try:
                response = self.client.models.generate_content(
                    model=self.model_id,
                    contents=[
                        types.Content(
                            role="user",
                            parts=[
                                types.Part.from_bytes(
                                    data=image_bytes,
                                    mime_type=mime_type,
                                ),
                                types.Part(text=prompt or "Extract all text from this image."),
                            ],
                        )
                    ],
                    config=generation_config,
                )

                if not response or not response.text:
                    if attempt < max_attempts - 1:
                        logger.warning("Gemini OCR empty response, retrying...")
                        continue
                    return None

                # Check if response was truncated
                finish_reason = None
                if response.candidates and response.candidates[0].finish_reason:
                    finish_reason = response.candidates[0].finish_reason
                if finish_reason and str(finish_reason) in (
                    "MAX_TOKENS", "FINISH_REASON_MAX_TOKENS", "2"
                ):
                    logger.warning(
                        "Gemini OCR response truncated (finish_reason=%s, len=%d). "
                        "Retrying with higher token limit...",
                        finish_reason, len(response.text),
                    )
                    if attempt < max_attempts - 1:
                        generation_config = types.GenerateContentConfig(
                            max_output_tokens=max_output_tokens * 2,
                            temperature=temperature,
                        )
                        continue
                    logger.warning("Returning truncated OCR response after %d attempts", attempt + 1)

                return response.text

            except Exception as e:
                import re as _re
                is_rate_limit = (
                    "429" in str(e)
                    or "RESOURCE_EXHAUSTED" in str(e)
                    or "503" in str(e)
                    or "UNAVAILABLE" in str(e)
                )

                if is_rate_limit and attempt < max_attempts - 1:
                    # Try rotating to a different key first
                    rotated = self._rotate_key()

                    if rotated:
                        logger.info(
                            "Rate-limited on key %d/%d — rotated to next key (attempt %d/%d)",
                            (self._key_index) or total_keys, total_keys,
                            attempt + 1, max_attempts,
                        )
                        # Short pause before trying the new key
                        time.sleep(1)
                    else:
                        # Single key or wrapped around — do exponential backoff
                        wait_time = 4 * (2 ** (attempt % retries_per_key))
                        retry_match = _re.search(
                            r"retry in (\d+(?:\.\d+)?)s", str(e), _re.IGNORECASE
                        )
                        if retry_match:
                            try:
                                wait_time = min(float(retry_match.group(1)) + 1, 60)
                            except ValueError:
                                pass
                        logger.warning(
                            "Gemini OCR rate limit (single key). Retrying in %.1fs... (attempt %d/%d)",
                            wait_time, attempt + 1, max_attempts,
                        )
                        time.sleep(wait_time)
                    continue
                else:
                    logger.error("Gemini OCR error (attempt %d/%d): %s", attempt + 1, max_attempts, e)

                return None
