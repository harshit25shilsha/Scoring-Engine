import json
import time

from groq import BadRequestError, Groq, RateLimitError

from app.config import settings
from app.config.logging import logger
from app.core.groq_rate_limit import wait_for_groq_slot
from app.core.token_budget import track_token_usage

GROQ_MODEL = settings.GROQ_MODEL


class GroqClient:
    def __init__(self):
        self.client = Groq(api_key=settings.GROQ_API_KEY)

    @staticmethod
    def _is_json_validation_error(error: BadRequestError) -> bool:
        body = error.body
        if isinstance(body, dict):
            details = body.get("error")
            return isinstance(details, dict) and details.get("code") == "json_validate_failed"
        return "json_validate_failed" in str(error)

    def _create_completion(self, system_prompt: str, user_content: str):
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content},
        ]
        try:
            wait_for_groq_slot()
            return self.client.chat.completions.create(
                model=GROQ_MODEL,
                messages=messages,
                temperature=0,
                response_format={"type": "json_object"},
            )
        except BadRequestError as error:
            if not self._is_json_validation_error(error):
                raise
            logger.warning(
                "[groq] JSON-mode validation failed; retrying once without "
                "response_format"
            )
            wait_for_groq_slot()
            return self.client.chat.completions.create(
                model=GROQ_MODEL,
                messages=messages,
                temperature=0,
            )

    def extract_json(self, system_prompt: str, user_content: str, max_retries: int = 3) -> dict:
        last_error = None

        for attempt in range(1, max_retries + 1):
            try:
                response = self._create_completion(system_prompt, user_content)

                # Capture real token usage from Groq's response for budget tracking
                if hasattr(response, "usage") and response.usage:
                    total_tokens = response.usage.total_tokens
                    track_token_usage(total_tokens)

                raw = response.choices[0].message.content

                if not isinstance(raw, str):
                    last_error = ValueError("Groq returned an empty JSON response")
                    logger.warning(
                        f"[groq] empty JSON response on attempt "
                        f"{attempt}/{max_retries}"
                    )
                    continue
                try:
                    result = json.loads(raw)
                except json.JSONDecodeError as e:
                    last_error = e
                    logger.warning(
                        f"[groq] invalid JSON returned on attempt "
                        f"{attempt}/{max_retries}: {e}; "
                        f"response_length={len(raw)}"
                    )
                    continue
                if not isinstance(result, dict):
                    last_error = ValueError("Groq JSON response must be an object")
                    logger.warning(
                        f"[groq] JSON response was not an object on attempt "
                        f"{attempt}/{max_retries}"
                    )
                    continue
                return result

            except RateLimitError as e:
                last_error = e
                wait_seconds = attempt * 15
                logger.warning(
                    f"[groq] rate limit hit (attempt {attempt}/{max_retries}), "
                    f"waiting {wait_seconds}s before retry"
                )
                time.sleep(wait_seconds)

        if isinstance(last_error, RateLimitError):
            logger.error(
                f"[groq] exhausted {max_retries} retries due to rate limiting"
            )
            raise last_error

        logger.error(
            f"[groq] exhausted {max_retries} retries due to invalid JSON"
        )
        raise ValueError("Groq did not return valid JSON") from last_error