from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
from datetime import date

import httpx

from app.config import Settings
from app.db.models import ParsedScheduleItem

logger = logging.getLogger(__name__)

GEMINI_FALLBACK_MODELS = (
    "gemini-3.5-flash-lite",
    "gemini-3.5-flash",
    "gemini-flash-latest",
)

SYSTEM_PROMPT = """Ты парсер учебного расписания. Извлеки ВСЕ занятия/события из изображения(й) или текста расписания.
Если передано несколько фотографий — это разные страницы ОДНОГО расписания (например, фото 1: Пн–Ср с датами недели и Zoom ID в шапке, фото 2: Чт–Сб той же недели). Используй диапазон дат и Zoom ID/код доступа из шапки первого листа для всех соответствующих дней и онлайн-пар!
Если в одной ячейке указаны занятия для разных подгрупп/групп (например, ВМ-21 и ВМ-22), создай ОТДЕЛЬНЫЙ объект для каждой группы и укажи код группы в "group_tag". Для общих лекций/физкультуры оставь "group_tag": "".

Верни СТРОГО валидный JSON-массив объектов (без пояснений и без markdown) вида:
[
  {
    "event_date": "YYYY-MM-DD",
    "start_time": "HH:MM",
    "end_time": "HH:MM",
    "title": "Краткое чистое название предмета и типа (например: Математический анализ III (Лекция))",
    "location": "Аудитория и/или Zoom (например: ауд. 614 · Zoom)",
    "notes": "Преподаватель (если есть, иначе пустая строка)",
    "meeting_info": "Zoom ID и код доступа или ссылка на онлайн-встречу (только для онлайн/ДОО/Zoom пар, иначе пустая строка)",
    "group_tag": "Код группы если их несколько (например ВМ-21), иначе пустая строка"
  }
]
Правила:
- Если указан диапазон дат в шапке (например, с 14.12.2026 по 19.12.2026), строго привязывай Понедельник..Субботу к этим датам!
- Если дат нет, привяжи дни недели к ближайшей учебной неделе относительно опорной даты (reference_date).
- Время всегда в 24-часовом формате HH:MM.
- Пустые слоты без занятий пропускай.
"""


def _extract_json_array(raw_text: str) -> list[dict]:
    cleaned = raw_text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    start = cleaned.find("[")
    end = cleaned.rfind("]")
    if start == -1 or end == -1 or end <= start:
        return []
    data = json.loads(cleaned[start : end + 1])
    return data if isinstance(data, list) else []


def _dicts_to_items(raw_items: list[dict]) -> list[ParsedScheduleItem]:
    items: list[ParsedScheduleItem] = []
    for entry in raw_items:
        if not isinstance(entry, dict):
            continue
        event_date = str(entry.get("event_date", "")).strip()
        start_time = str(entry.get("start_time", "")).strip()
        title = str(entry.get("title", "")).strip()
        if not (event_date and start_time and title):
            continue
        try:
            date.fromisoformat(event_date)
        except ValueError:
            continue
        items.append(
            ParsedScheduleItem(
                event_date=event_date,
                start_time=start_time[:5],
                end_time=str(entry.get("end_time", "")).strip()[:5],
                title=title,
                location=str(entry.get("location", "")).strip(),
                notes=str(entry.get("notes", "")).strip(),
                meeting_info=str(entry.get("meeting_info", "")).strip(),
                group_tag=str(entry.get("group_tag", "")).strip().upper(),
            )
        )
    items.sort(key=lambda x: (x.event_date, x.start_time, x.group_tag, x.title))
    return items


class VisionScheduleParser:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    @property
    def is_enabled(self) -> bool:
        return self.settings.has_vision_configured

    @property
    def voice_enabled(self) -> bool:
        return self.settings.has_voice_configured

    async def parse_image(
        self,
        image_bytes: bytes,
        *,
        mime_type: str = "image/jpeg",
        reference_date: date | None = None,
    ) -> list[ParsedScheduleItem]:
        return await self.parse_images(
            [(image_bytes, mime_type)], reference_date=reference_date
        )

    async def parse_images(
        self,
        images: list[tuple[bytes, str]],
        *,
        reference_date: date | None = None,
    ) -> list[ParsedScheduleItem]:
        if not self.is_enabled:
            raise RuntimeError("Vision parser is not configured")
        ref = (reference_date or date.today()).isoformat()
        count_note = (
            f"Передано {len(images)} фото одного недельного расписания подряд. "
            if len(images) > 1
            else ""
        )
        user_prompt = (
            f"Опорная дата (сегодня): {ref}. {count_note}"
            "Внимательно распознай все занятия на фото и верни JSON-массив."
        )
        raw = await self._invoke_model(SYSTEM_PROMPT, user_prompt, images=images)
        return _dicts_to_items(_extract_json_array(raw))

    async def parse_text(
        self,
        schedule_text: str,
        *,
        reference_date: date | None = None,
    ) -> list[ParsedScheduleItem]:
        if not self.is_enabled:
            raise RuntimeError("Vision parser is not configured")
        ref = (reference_date or date.today()).isoformat()
        user_prompt = (
            f"Опорная дата (сегодня): {ref}.\n"
            f"Текст расписания из документа:\n{schedule_text[:15000]}"
        )
        raw = await self._invoke_model(SYSTEM_PROMPT, user_prompt)
        return _dicts_to_items(_extract_json_array(raw))

    async def generate_text(self, system_prompt: str, user_prompt: str) -> str:
        if not self.is_enabled:
            raise RuntimeError("AI provider is not configured")
        return await self._invoke_model(system_prompt, user_prompt)

    async def transcribe_audio(
        self, audio_bytes: bytes, *, mime_type: str = "audio/ogg", filename: str = "voice.ogg"
    ) -> str:
        """Transcribes voice note audio into clean Russian/English text using Gemini or OpenAI Whisper."""
        if self.settings.gemini_api_key.strip():
            parts = [
                {
                    "text": (
                        "Точно расшифруй голосовое сообщение на языке оригинала (обычно русский). "
                        "Верни только текст расшифровки без пояснений."
                    )
                },
                {
                    "inline_data": {
                        "mime_type": mime_type,
                        "data": base64.b64encode(audio_bytes).decode("ascii"),
                    }
                },
            ]
            return (await self._post_gemini_parts(parts, temperature=0.0)).strip()

        if self.settings.openai_api_key.strip():
            url = f"{self.settings.openai_base_url.rstrip('/')}/audio/transcriptions"
            headers = {"Authorization": f"Bearer {self.settings.openai_api_key}"}
            files = {"file": (filename, audio_bytes, mime_type)}
            form_data = {"model": "whisper-1", "language": "ru"}
            async with httpx.AsyncClient(timeout=60.0) as client:
                resp = await client.post(url, headers=headers, files=files, data=form_data)
                resp.raise_for_status()
                return str(resp.json().get("text", "")).strip()

        raise RuntimeError("Voice transcription provider is not configured")

    async def _invoke_model(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        images: list[tuple[bytes, str]] | None = None,
    ) -> str:
        if self.settings.vision_provider == "gemini":
            return await self._call_gemini(system_prompt, user_prompt, images=images)
        if self.settings.vision_provider == "bedrock":
            return await self._call_bedrock(system_prompt, user_prompt, images=images)
        return await self._call_openai(system_prompt, user_prompt, images=images)

    def _gemini_model_candidates(self) -> list[str]:
        candidates = [self.settings.gemini_model.strip()]
        for m in GEMINI_FALLBACK_MODELS:
            if m not in candidates:
                candidates.append(m)
        return [m for m in candidates if m]

    async def _post_gemini_parts(self, parts: list[dict], *, temperature: float = 0.1) -> str:
        payload = {
            "contents": [{"role": "user", "parts": parts}],
            "generationConfig": {"temperature": temperature},
        }
        headers = {"x-goog-api-key": self.settings.gemini_api_key.strip()}
        last_exc: Exception | None = None

        async with httpx.AsyncClient(timeout=120.0) as client:
            for model_name in self._gemini_model_candidates():
                url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent"
                try:
                    resp = await client.post(url, headers=headers, json=payload)
                    if resp.status_code in (404, 429, 503):
                        logger.warning(
                            "Gemini model %s returned HTTP %s, trying fallback",
                            model_name,
                            resp.status_code,
                        )
                        last_exc = httpx.HTTPStatusError(
                            f"HTTP {resp.status_code} on {model_name}",
                            request=resp.request,
                            response=resp,
                        )
                        continue
                    resp.raise_for_status()
                    data = resp.json()
                    candidates = data.get("candidates", [])
                    if not candidates:
                        return ""
                    content_parts = candidates[0].get("content", {}).get("parts", [])
                    return "".join(p.get("text", "") for p in content_parts)
                except httpx.TimeoutException as exc:
                    logger.warning("Gemini model %s timed out, trying fallback", model_name)
                    last_exc = exc
                    continue

        if last_exc:
            raise last_exc
        return ""

    async def _call_gemini(
        self,
        system_prompt: str,
        prompt: str,
        *,
        images: list[tuple[bytes, str]] | None = None,
    ) -> str:
        parts: list[dict] = [{"text": f"{system_prompt}\n\n{prompt}"}]
        for image_bytes, mime_type in images or []:
            parts.append(
                {
                    "inline_data": {
                        "mime_type": mime_type,
                        "data": base64.b64encode(image_bytes).decode("ascii"),
                    }
                }
            )
        return await self._post_gemini_parts(parts, temperature=0.1)

    async def _call_openai(
        self,
        system_prompt: str,
        prompt: str,
        *,
        images: list[tuple[bytes, str]] | None = None,
    ) -> str:
        url = f"{self.settings.openai_base_url.rstrip('/')}/chat/completions"
        user_content: list[dict] = [{"type": "text", "text": prompt}]
        for image_bytes, mime_type in images or []:
            b64 = base64.b64encode(image_bytes).decode("ascii")
            user_content.append(
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:{mime_type};base64,{b64}"},
                }
            )
        payload = {
            "model": self.settings.openai_model,
            "temperature": 0.1,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_content},
            ],
        }
        headers = {"Authorization": f"Bearer {self.settings.openai_api_key}"}
        async with httpx.AsyncClient(timeout=120.0) as client:
            resp = await client.post(url, headers=headers, json=payload)
            resp.raise_for_status()
            data = resp.json()
        choices = data.get("choices", [])
        if not choices:
            return ""
        return choices[0].get("message", {}).get("content", "")

    async def _call_bedrock(
        self,
        system_prompt: str,
        prompt: str,
        *,
        images: list[tuple[bytes, str]] | None = None,
    ) -> str:
        def _sync_converse() -> str:
            import boto3

            client = boto3.client("bedrock-runtime", region_name=self.settings.aws_region)
            content: list[dict] = [{"text": prompt}]
            for image_bytes, mime_type in images or []:
                fmt = "png" if "png" in mime_type else ("webp" if "webp" in mime_type else "jpeg")
                content.append({"image": {"format": fmt, "source": {"bytes": image_bytes}}})
            resp = client.converse(
                modelId=self.settings.bedrock_model_id,
                system=[{"text": system_prompt}],
                messages=[{"role": "user", "content": content}],
                inferenceConfig={"temperature": 0.1, "maxTokens": 3000},
            )
            blocks = resp.get("output", {}).get("message", {}).get("content", [])
            return "".join(b.get("text", "") for b in blocks if "text" in b)

        return await asyncio.to_thread(_sync_converse)
