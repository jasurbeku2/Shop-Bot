"""Ikki AI: Groq asosiy, Gemini zaxira. Biri ishlamasa ikkinchisi javob beradi."""
import json
import logging

import aiohttp

from config import GEMINI_API_KEY, GEMINI_MODEL, GROQ_API_KEY, GROQ_MODEL

TIMEOUT = aiohttp.ClientTimeout(total=20)


def enabled() -> bool:
    return bool(GROQ_API_KEY or GEMINI_API_KEY)


async def _groq(system: str, user: str) -> str:
    async with aiohttp.ClientSession(timeout=TIMEOUT) as s:
        async with s.post(
            "https://api.groq.com/openai/v1/chat/completions",
            headers={"Authorization": f"Bearer {GROQ_API_KEY}"},
            json={
                "model": GROQ_MODEL,
                "temperature": 0,
                "response_format": {"type": "json_object"},
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
            },
        ) as r:
            r.raise_for_status()
            data = await r.json()
            return data["choices"][0]["message"]["content"]


async def _gemini(system: str, user: str) -> str:
    url = ("https://generativelanguage.googleapis.com/v1beta/models/"
           f"{GEMINI_MODEL}:generateContent?key={GEMINI_API_KEY}")
    async with aiohttp.ClientSession(timeout=TIMEOUT) as s:
        async with s.post(url, json={
            "system_instruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": [{"text": user}]}],
            "generationConfig": {"temperature": 0,
                                 "responseMimeType": "application/json"},
        }) as r:
            r.raise_for_status()
            data = await r.json()
            return data["candidates"][0]["content"]["parts"][0]["text"]


async def ask_json(system: str, user: str):
    providers = []
    if GROQ_API_KEY:
        providers.append(("groq", _groq))
    if GEMINI_API_KEY:
        providers.append(("gemini", _gemini))
    for name, fn in providers:
        try:
            raw = await fn(system, user)
            data = json.loads(raw.strip().removeprefix("```json").removesuffix("```"))
            if isinstance(data, dict):
                return data
        except Exception as e:  # keyingi AI ga o'tamiz
            logging.warning("AI %s xato: %s", name, e)
    return None


SYSTEM = """Sen aksesuar do'koni (chehol, zaryadchik, kabel va h.k.) botining yordamchisisan.
Sotuvchi oddiy o'zbekcha yozadi, imlo xatolari bo'lishi mumkin. Quyidagi tovarlar ro'yxatidan
(KOD | nom | narx) eng mos tovarni top. Faqat JSON qaytar:
{"intent": "sale" | "search" | "other",
 "code": "tovar kodi yoki null",
 "qty": son (aytilmasa 1),
 "price": bitta dona uchun so'mdagi to'liq narx yoki null}
Narx qoidalari: "30 min", "30 ming", "30k", "30 ga" = 30000. "35 minliki" tovarning
ro'yxat narxini bildiradi, so'ralayotgan narx emas. "30 qilib ber", "30 ga ber" = price 30000.
Sotmoqchi/narx so'rayotgan bo'lsa intent="sale". Faqat tovar haqida so'rasa "search".
Ro'yxatda mos tovar bo'lmasa code=null. Kodni ro'yxatdan aynan ko'chir."""


async def parse_request(text: str, products) -> dict | None:
    lines = "\n".join(f"{p['code']} | {p['name']} | {p['price']}"
                      for p in products[:300])
    return await ask_json(SYSTEM, f"TOVARLAR:\n{lines}\n\nSOTUVCHI YOZDI: {text}")
