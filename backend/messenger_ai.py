"""AI-помічник модуля «Повідомлення»: варіанти відповіді, редагування, переклад, аналіз діалогу.

- Провайдер за замовчуванням вимкнений ("off"). Користувач сам вибирає провайдера в налаштуваннях модуля:
  - Gemini — з ключем GramGPT (змінна середовища) або власним;
  - локальний OpenAI-сумісний сервер (Ollama, LM Studio тощо).
- AI лише пропонує текст і ніколи нічого не надсилає в Telegram: вставку й надсилання виконує користувач.
- Ключ доступу зберігається лише локально й назовні не віддається.
"""
import asyncio
import json
import os
import re

PROVIDERS = ("off", "gemini", "openai")
DEFAULT_SETTINGS = {"provider": "off", "base_url": "http://127.0.0.1:11434/v1", "model": "", "language": "uk",
                    "instructions": "", "use_env_key": True}
LANGUAGES = {"uk": "українська", "ru": "російська", "en": "англійська", "pl": "польська", "de": "німецька",
             "fr": "французька", "es": "іспанська", "it": "італійська", "pt": "португальська", "tr": "турецька",
             "cs": "чеська", "ro": "румунська"}
EDIT_MODES = {
    "fix": "Виправ орфографічні, граматичні та пунктуаційні помилки. Зміст і тон не змінюй.",
    "professional": "Зроби текст професійним і ввічливим, зберігаючи зміст.",
    "friendly": "Зроби текст дружнім і теплим, зберігаючи зміст.",
    "shorter": "Скороти текст, залишивши головне.",
    "tone": "Зміни тон тексту на такий: {tone}.",
    "custom": "{instruction}",
}
CONTEXT_MESSAGES = 30
TIMEOUT = 60


class AIUnavailable(RuntimeError):
    """AI не налаштовано або сервер недоступний. code — службовий код, text — пояснення українською."""

    def __init__(self, code, text):
        super().__init__(text)
        self.code = code
        self.text = text


def detect_language(text):
    """Евристичне визначення мови без мережі (для підказки; точний переклад виконує AI)."""
    sample = (text or "").lower()
    if not re.search(r"[a-zа-яіїєґё]", sample):
        return None
    if re.search(r"[іїєґ]", sample):
        return "uk"
    if re.search(r"[ыэъё]", sample):
        return "ru"
    if re.search(r"[а-я]", sample):
        words = set(re.findall(r"[а-я]+", sample))
        return "ru" if words & {"что", "это", "как", "его", "она", "они", "мне", "нет", "вы", "кто"} else "uk"
    if re.search(r"[ąćęłńśźż]", sample):
        return "pl"
    if re.search(r"[äöüß]", sample):
        return "de"
    if re.search(r"[çéèêà]", sample):
        return "fr"
    return "en"


def transcript(messages, peer_name, account_name):
    lines = []
    for row in messages[-CONTEXT_MESSAGES:]:
        who = account_name if row["out"] else peer_name
        body = row["text"] or {"photo": "[фото]", "video": "[відео]", "voice": "[голосове]", "document": "[документ]",
                               "sticker": "[стікер]", "audio": "[аудіо]"}.get(row.get("media_kind"), "[вкладення]")
        lines.append(f"{who}: {body}")
    return "\n".join(lines)


def _json_payload(text):
    match = re.search(r"\{.*\}|\[.*\]", text or "", re.S)
    if not match:
        return None
    try:
        return json.loads(match.group(0))
    except json.JSONDecodeError:
        return None


class Assistant:
    def __init__(self, backend=None):
        # backend(settings, secret, system, prompt) -> str; у тестах — підмінна функція без мережі.
        self.backend = backend or complete

    async def ask(self, settings, secret, system, prompt):
        if settings.get("provider", "off") == "off":
            raise AIUnavailable("ai_off", "AI не підключено. Виберіть провайдера в «Налаштування → AI».")
        instructions = (settings.get("instructions") or "").strip()
        full_system = system + (f"\nДодаткові інструкції користувача: {instructions}" if instructions else "")
        return (await self.backend(settings, secret, full_system, prompt) or "").strip()

    def language(self, settings):
        return LANGUAGES.get(settings.get("language") or "uk", "українська")

    async def replies(self, settings, secret, context, *, count=3, variant=None, adjust=None):
        lang = self.language(settings)
        system = ("Ти — помічник оператора в Telegram. Пропонуй природні відповіді від імені оператора на останні "
                  "повідомлення співрозмовника. Не вигадуй фактів, яких немає в переписці. "
                  f"Мова відповідей: {lang}, якщо співрозмовник не пише іншою мовою.")
        if variant is not None:
            how = {"shorter": "Скороти цей варіант відповіді.", "longer": "Зроби цей варіант детальнішим."}[adjust]
            text = await self.ask(settings, secret, system, f"Переписка:\n{context}\n\nВаріант:\n{variant}\n\n{how} "
                                                            "Поверни лише текст відповіді.")
            return [text]
        text = await self.ask(settings, secret, system, f"Переписка:\n{context}\n\nЗапропонуй {count} різні варіанти "
                                                        'відповіді. Поверни JSON: {"variants": ["...", "..."]}')
        payload = _json_payload(text)
        variants = payload.get("variants") if isinstance(payload, dict) else payload if isinstance(payload, list) else None
        if not variants:
            variants = [part.strip(" -•\n") for part in re.split(r"\n\s*\n|\n\d+[.)]\s", text) if part.strip()]
        return [str(item).strip() for item in variants if str(item).strip()][:count]

    async def edit(self, settings, secret, text, mode, *, tone="", instruction=""):
        if mode not in EDIT_MODES:
            raise ValueError(mode)
        if mode == "custom" and not instruction.strip():
            raise AIUnavailable("instruction_missing", "Введіть власну інструкцію для редагування.")
        rule = EDIT_MODES[mode].format(tone=tone or "нейтральний", instruction=instruction.strip())
        system = "Ти редагуєш повідомлення оператора перед надсиланням у Telegram. Поверни лише відредагований текст."
        return await self.ask(settings, secret, system, f"{rule}\n\nТекст:\n{text}")

    async def translate(self, settings, secret, text, target, source="auto"):
        target_name = LANGUAGES.get(target, target)
        source_hint = "" if source in ("auto", None) else f" з мови «{LANGUAGES.get(source, source)}»"
        system = "Ти — перекладач. Перекладай точно, зберігаючи тон і форматування. Поверни лише переклад."
        return await self.ask(settings, secret, system, f"Переклади{source_hint} на мову «{target_name}»:\n{text}")

    async def analyze(self, settings, secret, context):
        lang = self.language(settings)
        system = (f"Ти аналізуєш переписку оператора з співрозмовником у Telegram. Мова аналізу: {lang}. "
                  "Спирайся лише на текст переписки.")
        text = await self.ask(settings, secret, system, f"Переписка:\n{context}\n\nПоверни JSON: "
                              '{"summary": "...", "questions": ["..."], "open_issues": ["..."], "next_step": "..."}')
        payload = _json_payload(text)
        if not isinstance(payload, dict):
            return {"summary": text, "questions": [], "open_issues": [], "next_step": ""}
        return {"summary": str(payload.get("summary") or ""),
                "questions": [str(item) for item in payload.get("questions") or []],
                "open_issues": [str(item) for item in payload.get("open_issues") or []],
                "next_step": str(payload.get("next_step") or "")}

    async def check(self, settings, secret):
        text = await self.ask(settings, secret, "Відповідай одним словом.", "Напиши слово OK.")
        return bool(text)


def gemini_key(settings, secret):
    key = (secret or {}).get("api_key") or ""
    if not key and settings.get("use_env_key", True):
        key = os.getenv("GEMINI_API_KEY") or ""
    return key


async def complete(settings, secret, system, prompt):
    """Реальний виклик провайдера. Під час розробки не використовується: тести підміняють backend."""
    provider = settings.get("provider")
    if provider == "gemini":
        key = gemini_key(settings, secret)
        if not key:
            raise AIUnavailable("ai_key_missing", "Для Gemini потрібен ключ: власний або ключ GramGPT (GEMINI_API_KEY).")
        from google import genai
        from google.genai import types

        def run():
            client = genai.Client(api_key=key)
            response = client.models.generate_content(
                model=settings.get("model") or "gemini-3.5-flash-lite", contents=prompt,
                config=types.GenerateContentConfig(system_instruction=system, temperature=0.6))
            return response.text or ""
        try:
            return await asyncio.wait_for(asyncio.to_thread(run), TIMEOUT)
        except AIUnavailable:
            raise
        except Exception as error:  # noqa: BLE001 — текст помилки SDK може містити запит; назовні лише код
            raise AIUnavailable("ai_failed", f"Gemini не відповів ({type(error).__name__}).") from None
    if provider == "openai":
        base = (settings.get("base_url") or "").rstrip("/")
        if not base.startswith(("http://", "https://")):
            raise AIUnavailable("ai_url_invalid", "Вкажіть адресу сервера, наприклад http://127.0.0.1:11434/v1.")
        if not settings.get("model"):
            raise AIUnavailable("ai_model_missing", "Вкажіть модель.")
        try:
            from httpx2 import AsyncClient
        except ImportError:  # pragma: no cover
            from httpx import AsyncClient
        headers = {"Authorization": f"Bearer {secret['api_key']}"} if (secret or {}).get("api_key") else {}
        body = {"model": settings["model"], "temperature": 0.6,
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": prompt}]}
        try:
            async with AsyncClient(timeout=TIMEOUT) as client:
                response = await client.post(f"{base}/chat/completions", json=body, headers=headers)
            if response.status_code >= 400:
                raise AIUnavailable("ai_failed", f"Сервер AI відповів помилкою {response.status_code}.")
            return response.json()["choices"][0]["message"]["content"]
        except AIUnavailable:
            raise
        except Exception as error:  # noqa: BLE001
            raise AIUnavailable("ai_unreachable", f"Сервер AI недоступний ({type(error).__name__}).") from None
    raise AIUnavailable("ai_off", "AI не підключено. Виберіть провайдера в «Налаштування → AI».")
