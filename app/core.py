"""Ядро приложения: пути, логирование, защищённое хранилище (DPAPI), настройки, лицензии, каталог LLM-провайдеров."""
from __future__ import annotations

import base64
import ctypes
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import sys
import threading
import time
from dataclasses import dataclass
from logging.handlers import RotatingFileHandler
from pathlib import Path

APP_TITLE = "AI Agent Studio"
APP_DIR_NAME = "AIAgentStudio"
PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("APPDATA") or str(Path.home())) / APP_DIR_NAME
LOG_DIR = DATA_DIR / "logs"
SETTINGS_PATH = DATA_DIR / "settings.json"
LICENSE_VAULT_PATH = DATA_DIR / "license.vault"
SECRET_VAULT_PATH = DATA_DIR / "secret.vault"
USER_PLUGINS_DIR = PROJECT_ROOT / "plugins_user"
DEFAULT_WORKSPACE_DIR = DATA_DIR / "workspace"
BROWSER_NAMES = ("edge", "opera", "firefox", "yandex")
RUN_MODES = ("single", "duo", "trio")

# ---------------------------------------------------------------------------
# Каталог LLM-провайдеров. Все они доступны через OpenAI-совместимый chat.completions.
# ---------------------------------------------------------------------------
PROVIDERS = {
    "openai":     {"title": "OpenAI",                 "base_url": "https://api.openai.com/v1",                                "env": "OPENAI_API_KEY",     "default_model": "gpt-4o",                          "needs_key": True},
    "anthropic":  {"title": "Anthropic Claude",       "base_url": "https://api.anthropic.com/v1",                             "env": "ANTHROPIC_API_KEY",  "default_model": "claude-3-5-sonnet-20241022",      "needs_key": True},
    "google":     {"title": "Google Gemini",          "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",  "env": "GOOGLE_API_KEY",     "default_model": "gemini-2.0-flash",                "needs_key": True},
    "perplexity": {"title": "Perplexity",             "base_url": "https://api.perplexity.ai",                                "env": "PERPLEXITY_API_KEY", "default_model": "sonar-pro",                       "needs_key": True},
    "mistral":    {"title": "Mistral AI",             "base_url": "https://api.mistral.ai/v1",                                "env": "MISTRAL_API_KEY",    "default_model": "mistral-large-latest",            "needs_key": True},
    "cohere":     {"title": "Cohere",                 "base_url": "https://api.cohere.ai/compatibility/v1",                   "env": "COHERE_API_KEY",     "default_model": "command-r-plus",                  "needs_key": True},
    "groq":       {"title": "Groq",                   "base_url": "https://api.groq.com/openai/v1",                           "env": "GROQ_API_KEY",       "default_model": "llama-3.3-70b-versatile",         "needs_key": True},
    "together":   {"title": "Together AI",            "base_url": "https://api.together.xyz/v1",                              "env": "TOGETHER_API_KEY",   "default_model": "meta-llama/Llama-3.3-70B-Instruct-Turbo", "needs_key": True},
    "deepseek":   {"title": "DeepSeek",               "base_url": "https://api.deepseek.com/v1",                              "env": "DEEPSEEK_API_KEY",   "default_model": "deepseek-chat",                   "needs_key": True},
    "xai":        {"title": "xAI Grok",               "base_url": "https://api.x.ai/v1",                                      "env": "XAI_API_KEY",        "default_model": "grok-2-latest",                   "needs_key": True},
    "openrouter": {"title": "OpenRouter (агрегатор)", "base_url": "https://openrouter.ai/api/v1",                             "env": "OPENROUTER_API_KEY", "default_model": "anthropic/claude-3.5-sonnet",     "needs_key": True},
    "ollama":     {"title": "Ollama (локально)",      "base_url": "http://localhost:11434/v1",                                "env": "",                   "default_model": "llama3.2",                        "needs_key": False},
    "lmstudio":   {"title": "LM Studio (локально)",   "base_url": "http://localhost:1234/v1",                                 "env": "",                   "default_model": "local-model",                     "needs_key": False},
    "custom":     {"title": "Свой OpenAI-совместимый","base_url": "",                                                          "env": "",                   "default_model": "",                                "needs_key": True},
}
PROVIDER_IDS = list(PROVIDERS.keys())


class AppError(Exception):
    """Базовая ошибка приложения."""


class VaultError(AppError):
    """Ошибка защищённого хранилища."""


class LicenseError(AppError):
    """Ошибка лицензии."""


_SECRET_PATTERN = re.compile(r"((?:sk-|pplx-|xai-|gsk_|cohere-)[A-Za-z0-9_\-]{6,}|Bearer\s+[A-Za-z0-9_\-.]{10,})")


class _SecretRedactFilter(logging.Filter):
    def filter(self, record):
        try:
            rendered = record.getMessage()
        except Exception:
            return True
        if _SECRET_PATTERN.search(rendered):
            record.msg = _SECRET_PATTERN.sub("[СКРЫТО]", rendered)
            record.args = ()
        return True


def setup_logging():
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    root_logger = logging.getLogger("studio")
    root_logger.setLevel(logging.INFO)
    if not root_logger.handlers:
        formatter = logging.Formatter("%(asctime)s | %(levelname)-8s | %(threadName)s | %(message)s")
        redactor = _SecretRedactFilter()
        fh = RotatingFileHandler(LOG_DIR / "studio.log", maxBytes=5_000_000, backupCount=5, encoding="utf-8")
        fh.setFormatter(formatter)
        fh.addFilter(redactor)
        ch = logging.StreamHandler(sys.stdout)
        ch.setFormatter(formatter)
        ch.addFilter(redactor)
        root_logger.addHandler(fh)
        root_logger.addHandler(ch)

    def _main_hook(t, v, tb):
        root_logger.critical("Необработанное исключение главного потока", exc_info=(t, v, tb))

    def _thread_hook(args):
        root_logger.critical("Необработанное исключение потока %s",
                             args.thread.name if args.thread else "?",
                             exc_info=(args.exc_type, args.exc_value, args.exc_traceback))

    sys.excepthook = _main_hook
    threading.excepthook = _thread_hook
    root_logger.info("Журнал инициализирован: %s", LOG_DIR / "studio.log")
    return root_logger


def logger():
    return logging.getLogger("studio")


# ------------------------- DPAPI / SecureVault ------------------------------

class _DataBlob(ctypes.Structure):
    _fields_ = [("cbData", ctypes.c_uint32), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _blob_from_bytes(raw):
    buf = ctypes.create_string_buffer(raw, len(raw))
    return _DataBlob(len(raw), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))


def _bytes_from_blob(blob):
    result = ctypes.string_at(blob.pbData, blob.cbData)
    ctypes.windll.kernel32.LocalFree(blob.pbData)
    return result


def _dpapi_protect(raw, entropy):
    inb = _blob_from_bytes(raw)
    ent = _blob_from_bytes(entropy)
    out = _DataBlob()
    ok = ctypes.windll.crypt32.CryptProtectData(
        ctypes.byref(inb), None, ctypes.byref(ent), None, None, 0x01, ctypes.byref(out))
    if not ok:
        raise VaultError("CryptProtectData завершилась ошибкой")
    return _bytes_from_blob(out)


def _dpapi_unprotect(raw, entropy):
    inb = _blob_from_bytes(raw)
    ent = _blob_from_bytes(entropy)
    out = _DataBlob()
    ok = ctypes.windll.crypt32.CryptUnprotectData(
        ctypes.byref(inb), None, ctypes.byref(ent), None, None, 0x01, ctypes.byref(out))
    if not ok:
        raise VaultError("CryptUnprotectData завершилась ошибкой (файл повреждён или создан другим пользователем)")
    return _bytes_from_blob(out)


class SecureVault:
    _DPAPI_PREFIX = b"DPAPI1:"
    _PLAIN_PREFIX = b"PLAIN1:"

    def __init__(self, path, entropy_label):
        self._path = path
        self._entropy = hashlib.sha256(("studio::" + entropy_label).encode("utf-8")).digest()
        self._dpapi_available = hasattr(ctypes, "windll")
        self._fallback_warned = False

    def write(self, payload):
        plaintext = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._path.parent.mkdir(parents=True, exist_ok=True)
        if self._dpapi_available:
            try:
                envelope = self._DPAPI_PREFIX + _dpapi_protect(plaintext, self._entropy)
            except VaultError as exc:
                logger().error("DPAPI-шифрование не удалось для %s: %s", self._path.name, exc)
                raise
        else:
            if not self._fallback_warned:
                logger().warning("DPAPI недоступен (не Windows): %s хранится без шифрования", self._path.name)
                self._fallback_warned = True
            envelope = self._PLAIN_PREFIX + base64.b64encode(plaintext)
        tmp = self._path.with_suffix(".tmp")
        tmp.write_bytes(envelope)
        os.replace(tmp, self._path)

    def read(self):
        if not self._path.exists():
            return None
        envelope = self._path.read_bytes()
        try:
            if envelope.startswith(self._DPAPI_PREFIX):
                plaintext = _dpapi_unprotect(envelope[len(self._DPAPI_PREFIX):], self._entropy)
            elif envelope.startswith(self._PLAIN_PREFIX):
                plaintext = base64.b64decode(envelope[len(self._PLAIN_PREFIX):])
            else:
                raise VaultError("Неизвестный формат файла хранилища")
            return json.loads(plaintext.decode("utf-8"))
        except VaultError:
            raise
        except Exception as exc:
            raise VaultError(f"Файл {self._path.name} повреждён: {exc}") from exc


# --------------------------- Настройки -------------------------------------

DEFAULT_SETTINGS = {
    "provider": "openai",
    "custom_base_url": "",
    "orchestrator_provider": "openai",
    "orchestrator_model": "",
    "agent_model": "",
    "agent_effort": "medium",
    "agent_max_steps": 12,
    "max_review_rounds": 3,
    "enabled_server_tools": [],
    "enabled_local_plugins": ["local_files", "browsers", "web_search_local", "fetch_url_local", "applications"],
    "workspace_dir": str(DEFAULT_WORKSPACE_DIR),
    "request_timeout_seconds": 1500,
    "run_mode": "duo",
    "work_dir": str(DEFAULT_WORKSPACE_DIR),
    "browser_driver_paths": {"edge": "", "opera": "", "firefox": "", "yandex": ""},
    "allowed_applications": {},
    "search_backend": "auto",
    "search_proxy": "",
}
EFFORT_LEVELS = ["fast", "low", "medium", "high", "xhigh", "ultra"]


class SettingsStore:
    def __init__(self, path=SETTINGS_PATH):
        self._path = path
        self.values = dict(DEFAULT_SETTINGS)
        self.values["browser_driver_paths"] = dict(DEFAULT_SETTINGS["browser_driver_paths"])
        self.values["allowed_applications"] = {}
        self._load()

    def _load(self):
        if self._path.exists():
            try:
                stored = json.loads(self._path.read_text(encoding="utf-8"))
                if not isinstance(stored, dict):
                    raise ValueError("ожидался JSON-объект")
                for key, dv in DEFAULT_SETTINGS.items():
                    if key in stored and isinstance(stored[key], type(dv)):
                        self.values[key] = stored[key]
                logger().info("Настройки загружены из %s", self._path)
            except Exception as exc:
                backup = self._path.with_suffix(".broken.json")
                try:
                    os.replace(self._path, backup)
                except OSError:
                    backup = self._path
                logger().error("Настройки повреждены (%s), использованы значения по умолчанию; копия: %s", exc, backup)
        stored_paths = self.values.get("browser_driver_paths") or {}
        self.values["browser_driver_paths"] = {name: str(stored_paths.get(name, "")) for name in BROWSER_NAMES}
        if self.values.get("run_mode") not in RUN_MODES:
            self.values["run_mode"] = "duo"
        if self.values.get("provider") not in PROVIDERS:
            self.values["provider"] = "openai"
        if self.values.get("orchestrator_provider") not in PROVIDERS:
            self.values["orchestrator_provider"] = self.values["provider"]
        apps = self.values.get("allowed_applications")
        if not isinstance(apps, dict):
            apps = {}
        self.values["allowed_applications"] = {str(k): str(v) for k, v in apps.items()}
        if not isinstance(self.values.get("search_backend"), str) or not self.values["search_backend"].strip():
            self.values["search_backend"] = "auto"
        if not isinstance(self.values.get("search_proxy"), str):
            self.values["search_proxy"] = ""

    def save(self):
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._path.write_text(json.dumps(self.values, ensure_ascii=False, indent=2), encoding="utf-8")
        logger().info("Настройки сохранены")

    def workspace_path(self):
        directory = Path(self.values["workspace_dir"] or str(DEFAULT_WORKSPACE_DIR))
        directory.mkdir(parents=True, exist_ok=True)
        return directory


# --------------------- Ключи API по провайдерам ----------------------------

def _load_secret_payload():
    try:
        return SecureVault(SECRET_VAULT_PATH, "api-key").read() or {}
    except VaultError as exc:
        logger().error("Не удалось прочитать хранилище API-ключей: %s", exc)
        return {}


def _api_keys_dict():
    raw = _load_secret_payload()
    keys = raw.get("api_keys") if isinstance(raw, dict) else None
    if isinstance(keys, dict):
        return {str(k): str(v) for k, v in keys.items() if v}
    if isinstance(raw, dict) and raw.get("api_key"):
        return {"perplexity": str(raw["api_key"])}
    return {}


def resolve_api_key(provider=None):
    provider = provider or SettingsStore().values["provider"]
    cfg = PROVIDERS.get(provider, {})
    env_name = cfg.get("env") or ""
    if env_name:
        env_val = os.environ.get(env_name, "").strip()
        if env_val:
            return env_val
    return _api_keys_dict().get(provider) or None


def api_key_source(provider=None):
    provider = provider or SettingsStore().values["provider"]
    cfg = PROVIDERS.get(provider, {})
    env_name = cfg.get("env") or ""
    if env_name and os.environ.get(env_name, "").strip():
        return "env"
    if _api_keys_dict().get(provider):
        return "vault"
    return "none"


def save_api_key(provider, api_key):
    provider = (provider or "").strip()
    if provider not in PROVIDERS:
        raise AppError(f"Неизвестный провайдер: {provider}")
    cleaned = (api_key or "").strip()
    if not cleaned:
        raise AppError("API-ключ пуст")
    keys = _api_keys_dict()
    keys[provider] = cleaned
    SecureVault(SECRET_VAULT_PATH, "api-key").write({"api_keys": keys})
    logger().info("API-ключ провайдера %s сохранён в защищённом хранилище (значение не журналируется)", provider)


def clear_api_key(provider):
    keys = _api_keys_dict()
    if provider in keys:
        del keys[provider]
        SecureVault(SECRET_VAULT_PATH, "api-key").write({"api_keys": keys})
        logger().info("API-ключ провайдера %s удалён из хранилища", provider)


# --------------------------- Лицензии --------------------------------------

_DEV_AUTH_SALT = "pplx-agent-studio::dev-auth::v1"
_DEV_LOGIN_SHA256 = "9ae91c29f4cfa1a9392c3b74384f256fa101596f372146a69befb6c224013e51"
_DEV_PASSWORD_SHA256 = "c4377a19f94b12eac8c0633146200cf1b371eb98efe8c868f81c878425a87ca4"
_CLOCK_ROLLBACK_TOLERANCE_SECONDS = 600
_LICENSE_SECRET = "826b33b0b359ba33ad7012cd50101d4139094f9500ccc1d6b030458a731bf313"
LICENSE_DURATIONS = [
    ("1 час", 3600), ("6 часов", 21600), ("12 часов", 43200), ("1 день", 86400),
    ("3 дня", 259200), ("7 дней", 604800), ("14 дней", 1209600), ("30 дней", 2592000),
    ("90 дней", 7776000), ("180 дней", 15552000), ("365 дней", 31536000),
]
LICENSE_DURATION_LABELS = [label for label, _seconds in LICENSE_DURATIONS]
MAX_KEY_AGE_DAYS = 60


def _issue_day_now():
    return int(time.time() // 86400)


def derive_license_key(duration_index, issue_day):
    message = f"pplx-studio-license-v1|{duration_index}|{issue_day}".encode("utf-8")
    digest = hmac.new(_LICENSE_SECRET.encode("utf-8"), message, hashlib.sha256).digest()
    return f"{int.from_bytes(digest[:8], 'big') % 1_000_000:06d}"


def find_license_parameters(key):
    today = _issue_day_now()
    matches = []
    for day in range(today, today - MAX_KEY_AGE_DAYS - 1, -1):
        for index in range(len(LICENSE_DURATIONS)):
            if derive_license_key(index, day) == key:
                matches.append((index, day))
    if not matches:
        return None
    matches.sort(key=lambda item: (-item[1], item[0]))
    return matches[0]


@dataclass
class LicenseState:
    ok: bool
    code: str
    message: str
    expires_at: float | None = None
    seconds_left: float | None = None


def format_duration(total_seconds):
    seconds = max(0, int(total_seconds))
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    if days:
        return f"{days} дн {hours} ч"
    if hours:
        return f"{hours} ч {minutes} мин"
    if minutes:
        return f"{minutes} мин {secs} с"
    return f"{secs} с"


class LicenseManager:
    def __init__(self, vault_path=LICENSE_VAULT_PATH):
        self._vault = SecureVault(vault_path, "license")
        self._vault_broken = False
        try:
            stored = self._vault.read()
        except VaultError as exc:
            logger().error("Хранилище лицензий нечитаемо: %s", exc)
            stored = None
            self._vault_broken = True
        self._data = stored if isinstance(stored, dict) else {}
        self._data.setdefault("active", None)
        self._data.setdefault("active_key", None)
        self._data.setdefault("used_keys", {})
        self._data.setdefault("issued", [])
        self._data.setdefault("last_seen", 0.0)

    def _persist(self):
        try:
            self._vault.write(self._data)
        except VaultError as exc:
            logger().error("Не удалось сохранить хранилище лицензий: %s", exc)
            raise LicenseError(f"Не удалось сохранить данные лицензии: {exc}") from exc

    def developer_login(self, login, password):
        ld = hashlib.sha256((_DEV_AUTH_SALT + login.strip()).encode("utf-8")).hexdigest()
        pd = hashlib.sha256((_DEV_AUTH_SALT + password).encode("utf-8")).hexdigest()
        authorized = secrets.compare_digest(ld, _DEV_LOGIN_SHA256) and secrets.compare_digest(pd, _DEV_PASSWORD_SHA256)
        logger().info("Попытка входа разработчика: %s", "успех" if authorized else "отказ")
        return authorized

    def generate_key(self, duration_index):
        if not isinstance(duration_index, int) or not (0 <= duration_index < len(LICENSE_DURATIONS)):
            raise LicenseError("Некорректный срок действия ключа")
        issue_day = _issue_day_now()
        key = derive_license_key(duration_index, issue_day)
        self._data["issued"].append({"key": key, "duration_index": duration_index, "issue_day": issue_day, "created_at": time.time()})
        self._persist()
        logger().info("Разработчик выдал пересылаемый ключ сроком %s", LICENSE_DURATIONS[duration_index][0])
        return key

    def revoke_key(self, key):
        changed = False
        active = self._data.get("active")
        if active and active.get("key") == key and not active.get("revoked"):
            active["revoked"] = True
            changed = True
        used_record = self._data["used_keys"].get(key)
        if used_record and not used_record.get("revoked"):
            used_record["revoked"] = True
            changed = True
        if changed:
            self._persist()
            logger().info("Ключ отозван на этом ПК")
        return changed

    def keys_overview(self):
        overview = []
        now = time.time()
        active = self._data.get("active")
        for record in self._data["issued"]:
            key = record["key"]
            used_record = self._data["used_keys"].get(key)
            if (active and active.get("key") == key and active.get("revoked")) or (used_record and used_record.get("revoked")):
                label = "отозван"
            elif active and active.get("key") == key and now < active.get("expires_at", 0):
                label = "активен (этот ПК)"
            elif used_record and now >= used_record.get("expires_at", 0):
                label = "истёк"
            elif used_record:
                label = "активирован"
            else:
                label = "выдан (не активирован)"
            overview.append({**record, "state_label": label})
        return overview

    def activate(self, key):
        cleaned = key.strip()
        if not re.fullmatch(r"\d{6}", cleaned):
            raise LicenseError("Ключ должен состоять ровно из 6 цифр")
        now = time.time()
        active = self._data.get("active")
        if active and active.get("key") == cleaned and not active.get("revoked") and now < active.get("expires_at", 0):
            return self.status()
        if cleaned in self._data["used_keys"]:
            raise LicenseError("Этот ключ уже был активирован на этом ПК. Запросите новый ключ у разработчика.")
        parameters = find_license_parameters(cleaned)
        if parameters is None:
            raise LicenseError("Ключ не найден или устарел. Проверьте ввод или запросите новый ключ у разработчика.")
        duration_index, issue_day = parameters
        duration_seconds = LICENSE_DURATIONS[duration_index][1]
        expires_at = now + duration_seconds
        record = {"key": cleaned, "duration_index": duration_index, "issue_day": issue_day,
                  "activated_at": now, "expires_at": expires_at, "revoked": False}
        self._data["active"] = record
        self._data["active_key"] = cleaned
        self._data["used_keys"][cleaned] = dict(record)
        self._data["last_seen"] = now
        self._vault_broken = False
        self._persist()
        logger().info("Лицензия активирована на этом ПК, срок %s", LICENSE_DURATIONS[duration_index][0])
        return self.status()

    def status(self):
        now = time.time()
        if self._vault_broken:
            return LicenseState(False, "vault", "Хранилище лицензий повреждено. Активируйте ключ заново.")
        active = self._data.get("active")
        if not active:
            return LicenseState(False, "missing", "Программа не зарегистрирована. Введите ключ, полученный у разработчика.")
        if active.get("revoked"):
            return LicenseState(False, "revoked", "Ключ отозван. Обратитесь к разработчику.")
        if now < float(self._data.get("last_seen", 0.0)) - _CLOCK_ROLLBACK_TOLERANCE_SECONDS:
            return LicenseState(False, "clock", "Обнаружен перевод системных часов назад. Обратитесь к разработчику.")
        expires_at = float(active.get("expires_at", 0))
        if now >= expires_at:
            return LicenseState(False, "expired", "Срок действия регистрационного ключа истёк. Обратитесь к разработчику за новым ключом.")
        self._data["last_seen"] = now
        try:
            self._persist()
        except LicenseError:
            pass
        return LicenseState(True, "ok", "Лицензия активна", expires_at=expires_at, seconds_left=expires_at - now)
