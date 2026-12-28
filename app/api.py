"""Универсальный шлюз LLM через OpenAI-совместимый chat.completions.

Работает с любым провайдером: OpenAI, Azure, Anthropic (compat), Google Gemini (compat),
Perplexity, Mistral, Cohere, Groq, Together, Fireworks, DeepSeek, xAI, OpenRouter,
Ollama, LM Studio, vLLM, LocalAI, любой custom OpenAI-совместимый endpoint.
Транспорт: `openai.OpenAI(api_key=..., base_url=...)`. Ключи не журналируются.
"""
from __future__ import annotations

import json
import time
from .core import PROVIDERS, AppError, logger


class ApiError(AppError):
    def __init__(self, message, status_code=None):
        super().__init__(message)
        self.status_code = status_code


def _normalize_exception(exc):
    if isinstance(exc, ApiError):
        return exc
    class_name = type(exc).__name__
    status_code = getattr(exc, "status_code", None)
    detail = str(exc)[:600]
    if class_name == "AuthenticationError" or status_code == 401:
        message = "API-ключ отклонён (401). Проверьте ключ в настройках."
    elif status_code == 402:
        message = "Модель недоступна для вашего тарифа (402). Пополните кредиты."
    elif class_name == "PermissionDeniedError" or status_code == 403:
        message = f"Доступ запрещён (403). {detail}"
    elif class_name == "RateLimitError" or status_code == 429:
        message = "Превышен лимит запросов (429). SDK уже выполнял повторы. Повторите позже."
    elif class_name in ("APITimeoutError", "APIConnectionTimeoutError"):
        message = "Таймаут запроса к API. Проверьте сеть или увеличьте таймаут."
    elif class_name == "APIConnectionError":
        message = f"Нет соединения с endpoint провайдера. Проверьте сеть, прокси, firewall. {detail}"
    elif class_name == "BadRequestError" or status_code == 400:
        message = f"Некорректный запрос (400): {detail}"
    elif class_name == "NotFoundError" or status_code == 404:
        message = f"Ресурс не найден (404): {detail}"
    elif class_name == "InternalServerError" or (isinstance(status_code, int) and status_code >= 500):
        message = f"Внутренняя ошибка сервиса ({status_code}). Повторите позже. {detail}"
    else:
        message = f"Ошибка API ({class_name}): {detail}"
    logger().error("API: %s", message)
    return ApiError(message, status_code)


def resolve_base_url(provider_id, custom_base_url=""):
    cfg = PROVIDERS.get(provider_id) or {}
    if provider_id == "custom":
        url = (custom_base_url or "").strip()
        if not url:
            raise ApiError("Для провайдера 'custom' задайте Base URL в настройках")
        return url
    base = cfg.get("base_url") or ""
    if not base:
        raise ApiError(f"У провайдера '{provider_id}' не задан base_url")
    return base


class LLMGateway:
    """Единая точка доступа к любому OpenAI-совместимому провайдеру."""

    def __init__(self, provider_id, api_key, timeout_seconds, custom_base_url=""):
        try:
            import httpx
            from openai import OpenAI
        except ImportError as exc:
            raise ApiError(f"Не установлен SDK openai ({exc}). Выполните: pip install -r requirements.txt") from exc
        self._provider_id = provider_id
        self._base_url = resolve_base_url(provider_id, custom_base_url)
        needs_key = (PROVIDERS.get(provider_id) or {}).get("needs_key", True)
        if needs_key and not api_key:
            raise ApiError(f"Не задан API-ключ для провайдера '{provider_id}'")
        timeout_config = httpx.Timeout(float(timeout_seconds), connect=20.0)
        client_kwargs = {"base_url": self._base_url, "timeout": timeout_config, "max_retries": 4}
        if api_key:
            client_kwargs["api_key"] = api_key
        else:
            client_kwargs["api_key"] = "not-needed"
        self._client = OpenAI(**client_kwargs)
        logger().info("LLM-клиент инициализирован: provider=%s base_url=%s timeout=%ss",
                      provider_id, self._base_url, timeout_seconds)

    @property
    def provider_id(self):
        return self._provider_id

    def chat(self, model, messages, tools=None, tool_choice=None, response_format=None,
             max_tokens=4000, temperature=None):
        """Один вызов chat.completions. Возвращает объект OpenAI ChatCompletion."""
        request_kwargs = {"model": model, "messages": messages}
        if max_tokens:
            request_kwargs["max_tokens"] = int(max_tokens)
        if tools:
            request_kwargs["tools"] = tools
            request_kwargs["tool_choice"] = tool_choice or "auto"
        if response_format:
            request_kwargs["response_format"] = response_format
        if temperature is not None:
            request_kwargs["temperature"] = float(temperature)
        logger().info("LLM запрос: provider=%s model=%s messages=%d tools=%d",
                      self._provider_id, model, len(messages), len(tools or []))
        started = time.monotonic()
        try:
            completion = self._client.chat.completions.create(**request_kwargs)
        except Exception as exc:
            raise _normalize_exception(exc) from exc
        elapsed = time.monotonic() - started
        usage = getattr(completion, "usage", None)
        tokens_in = getattr(usage, "prompt_tokens", None) if usage else None
        tokens_out = getattr(usage, "completion_tokens", None) if usage else None
        logger().info("LLM ответ: provider=%s за %.1f с, вход=%s, выход=%s",
                      self._provider_id, elapsed, tokens_in, tokens_out)
        return completion

    def list_models(self):
        try:
            page = self._client.models.list()
            model_ids = [entry.id for entry in page.data]
        except Exception as exc:
            raise _normalize_exception(exc) from exc
        logger().info("Получено моделей от провайдера %s: %d", self._provider_id, len(model_ids))
        return model_ids


# --------------------------- Промпты оркестратора --------------------------

VERDICT_SCHEMA = {
    "type": "object",
    "properties": {
        "accepted": {"type": "boolean"},
        "summary": {"type": "string"},
        "errors": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "severity": {"type": "string", "enum": ["critical", "major", "minor"]},
                    "description": {"type": "string"},
                    "fix_instruction": {"type": "string"},
                },
                "required": ["severity", "description", "fix_instruction"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["accepted", "summary", "errors"],
    "additionalProperties": False,
}
VERDICT_RESPONSE_FORMAT = {
    "type": "json_schema",
    "json_schema": {"name": "orchestrator_verdict", "schema": VERDICT_SCHEMA, "strict": True},
}
VERDICT_RESPONSE_FORMAT_SIMPLE = {"type": "json_object"}
VERIFIER_SYSTEM_PROMPT = (
    "Ты — строгий оркестратор-приёмщик результатов работы AI-агентов. Тебе даны: исходная задача, критерии приёмки "
    "пользователя, отчёты агентов, итоговый отчёт, журнал реального выполнения локальных плагинов (файлы, браузеры, "
    "приложения) и список источников. Проверь итоговый отчёт по КАЖДОМУ критерию приёмки и на внутренние "
    "противоречия; сверяй утверждения агентов о созданных файлах и извлечённых данных с журналом выполнения "
    "(если в журнале ok=false — это ошибка). accepted=true допустимо только при отсутствии ошибок severity "
    "critical или major. Для каждой ошибки укажи конкретное описание и точную инструкцию исправления. "
    "Ответь СТРОГО JSON-объектом по схеме: {accepted: bool, summary: str, errors: [{severity, description, fix_instruction}]}."
)


def _parse_verdict_json(raw_verdict):
    try:
        verdict = json.loads(raw_verdict)
    except json.JSONDecodeError:
        first_brace, last_brace = raw_verdict.find("{"), raw_verdict.rfind("}")
        if first_brace == -1 or last_brace <= first_brace:
            raise ApiError("Оркестратор вернул вердикт, не являющийся JSON")
        try:
            verdict = json.loads(raw_verdict[first_brace:last_brace + 1])
        except json.JSONDecodeError as exc:
            raise ApiError(f"Оркестратор вернул некорректный JSON-вердикт: {exc}") from exc
    if not isinstance(verdict, dict) or not isinstance(verdict.get("accepted"), bool):
        raise ApiError("Вердикт оркестратора не содержит обязательного поля accepted")
    normalized_errors = []
    for raw_error in verdict.get("errors") or []:
        if isinstance(raw_error, dict):
            normalized_errors.append({
                "severity": raw_error.get("severity") if raw_error.get("severity") in ("critical", "major", "minor") else "major",
                "description": str(raw_error.get("description", "")),
                "fix_instruction": str(raw_error.get("fix_instruction", "")),
            })
    return {"accepted": verdict["accepted"], "summary": str(verdict.get("summary", "")), "errors": normalized_errors}


def request_verdict(gateway, orchestrator_model, payload_text):
    """Универсальный вердикт: JSON-mode; при отказе провайдера — обычный chat с парсингом."""
    messages = [
        {"role": "system", "content": VERIFIER_SYSTEM_PROMPT},
        {"role": "user", "content": payload_text},
    ]
    tried_structured = False
    try:
        completion = gateway.chat(model=orchestrator_model, messages=messages,
                                  response_format=VERDICT_RESPONSE_FORMAT, max_tokens=3000)
        tried_structured = True
    except ApiError as exc:
        logger().warning("JSON-schema вердикт не поддержан провайдером (%s), пробую json_object", exc)
    if not tried_structured:
        try:
            completion = gateway.chat(model=orchestrator_model, messages=messages,
                                      response_format=VERDICT_RESPONSE_FORMAT_SIMPLE, max_tokens=3000)
        except ApiError as exc:
            logger().warning("json_object вердикт не поддержан (%s), пробую обычный chat", exc)
            completion = gateway.chat(model=orchestrator_model, messages=messages, max_tokens=3000)
    content = completion.choices[0].message.content or ""
    return _parse_verdict_json(content)
