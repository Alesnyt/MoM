from pathlib import Path

from dotenv import load_dotenv, set_key
import os
import hashlib
import json
import stat
import logging
import ipaddress
import tempfile
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import wraps
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent.parent
# Docker keeps the writable configuration in its directory-mounted data volume.
# A file bind mount cannot be replaced atomically, even when it is writable.
ENV_PATH = Path(os.getenv("MOM_ENV_PATH", "").strip() or ROOT / ".env").expanduser()
load_dotenv(ENV_PATH, interpolate=False)

DATA_DIR = ROOT / "data"
UPLOAD_DIR = DATA_DIR / "uploads"
AUDIO_DIR = DATA_DIR / "audio"
DB_PATH = DATA_DIR / "mom.db"

OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "").strip()
OPENAI_BASE_URL = os.getenv("OPENAI_BASE_URL", "").strip()
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "").strip()
WHISPER_MODEL = os.getenv("WHISPER_MODEL", "").strip()
REMOTE_ASR = "remote-api"
ASR_API_BASE_URL = os.getenv("ASR_API_BASE_URL", "").strip()
ASR_API_KEY = os.getenv("ASR_API_KEY", "").strip()
ASR_API_MODEL = os.getenv("ASR_API_MODEL", "").strip()
ADMIN_USER = os.getenv("ADMIN_USER", "").strip()
ADMIN_PASSWORD_HASH = os.getenv("ADMIN_PASSWORD_HASH", "").strip()
SETUP_TOKEN = os.getenv("SETUP_TOKEN", "").strip()
UI_THEME = os.getenv("UI_THEME", "classic").strip().lower()
UI_THEMES = ("classic", "t2")


_runtime_lock = threading.RLock()


class SettingsSaveError(OSError):
    """Persistence failed; the running configuration has not changed."""


def _serialized(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        with _runtime_lock:
            return fn(*args, **kwargs)
    return wrapped


def _commit_settings(runtime: dict) -> None:
    payload = {key: ("1" if value else "0") if isinstance(value, bool) else str(value)
               for key, value in runtime.items()}
    with _runtime_lock:
        try:
            _upsert_env(payload)
        except OSError as exc:
            raise SettingsSaveError("Не удалось записать настройки") from exc
        globals().update(runtime)
        os.environ.update(payload)


@dataclass(frozen=True)
class AsrConnection:
    base_url: str
    key: str = field(repr=False)
    model: str


@dataclass(frozen=True)
class ProtocolLimits:
    profile_id: str
    context_override: int | None
    output_override: int | None
    context_tokens: int
    output_tokens: int
    default_context_tokens: int
    default_output_tokens: int


@dataclass(frozen=True)
class ModelSettings:
    api_key: str = field(repr=False)
    base_url: str
    chat_model: str
    asr_model: str
    provider: str
    token_plan: bool
    whisper_size: str
    asr_connection: AsrConnection
    protocol_limits: ProtocolLimits


_model_settings: ContextVar[ModelSettings | None] = ContextVar("model_settings", default=None)


@contextmanager
def model_settings_scope():
    # ContextVars are inherited by asyncio tasks and asyncio.to_thread workers.
    # Capture the resolved defaults too, so later configuration saves cannot
    # change the model, provider options or endpoint halfway through a meeting.
    with _runtime_lock:
        snapshot = ModelSettings(get_api_key(), get_base_url(), get_chat_model(), get_asr_model(),
                                 detect_provider(), is_token_plan(), local_whisper_size(), get_asr_connection(), get_protocol_limits())
    token = _model_settings.set(snapshot)
    try:
        yield snapshot
    finally:
        _model_settings.reset(token)


def _int_env(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _bool_env(name: str, default: bool) -> bool:
    raw = os.getenv(name, "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


HOST = os.getenv("HOST", "0.0.0.0").strip() or "0.0.0.0"
PORT = _int_env("PORT", 8000)
MAX_UPLOAD_BYTES = max(8 * 1024 * 1024, _int_env("MAX_UPLOAD_MB", 2048) * 1024 * 1024)
MIN_FREE_BYTES = max(0, _int_env("MIN_FREE_MB", 2048)) * 1024 * 1024
VERIFY_TIMEOUT_SECONDS = max(5, _int_env("VERIFY_TIMEOUT_SECONDS", 25))
PROTOCOL_CONTEXT_TOKENS = max(4096, _int_env("PROTOCOL_CONTEXT_TOKENS", 98_304))
# Provider-specific maximum completion length; preserve the previous default.
PROTOCOL_OUTPUT_TOKENS = max(256, _int_env("PROTOCOL_OUTPUT_TOKENS", 8192))
PROTOCOL_TOKENIZER_PATH = os.getenv("PROTOCOL_TOKENIZER_PATH", "").strip()
# Keys identify the resolved endpoint + model, not an API secret.
PROTOCOL_MODEL_LIMITS = os.getenv("PROTOCOL_MODEL_LIMITS", "").strip()
MAX_CONTEXT_TOKENS = 4_194_304
MAX_OUTPUT_TOKENS = 262_144
MAX_PROTOCOL_PROFILES = 128
MAX_JOBS_LIMIT = 8
MAX_JOBS = max(1, min(MAX_JOBS_LIMIT, _int_env("MAX_JOBS", 1)))
# Explicit proxy addresses only; never trust arbitrary forwarded headers.
TRUSTED_PROXY_IPS = frozenset(
    str(ipaddress.ip_address(value.strip()))
    for value in os.getenv("TRUSTED_PROXY_IPS", "").split(",") if value.strip()
)
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "").strip()
SMTP_HOST = os.getenv("SMTP_HOST", "").strip()
SMTP_PORT = max(1, min(65535, _int_env("SMTP_PORT", 587)))
SMTP_USER = os.getenv("SMTP_USER", "").strip()
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "")
SMTP_FROM = os.getenv("SMTP_FROM", "").strip()
SMTP_STARTTLS = _bool_env("SMTP_STARTTLS", True)
FFMPEG_TIMEOUT_SECONDS = max(60, _int_env("FFMPEG_TIMEOUT_SECONDS", 1800))
WHISPER_DIR = DATA_DIR / "whisper"
LOGIN_WINDOW_SECONDS = max(15, _int_env("LOGIN_WINDOW_SECONDS", 60))
LOGIN_MAX_ATTEMPTS = max(3, _int_env("LOGIN_MAX_ATTEMPTS", 8))
ASR_IDLE_UNLOAD_SECONDS = max(60, _int_env("ASR_IDLE_UNLOAD_SECONDS", 300))
WHISPER_CPU_THREADS = max(0, _int_env("WHISPER_CPU_THREADS", 0))
TORCH_CPU_THREADS = max(0, _int_env("TORCH_CPU_THREADS", 0))
HF_TOKEN = os.getenv("HF_TOKEN", "").strip() or os.getenv("HUGGING_FACE_HUB_TOKEN", "").strip()
DIARIZE_MODEL = os.getenv("DIARIZE_MODEL", "pyannote/speaker-diarization-3.1").strip() or "pyannote/speaker-diarization-3.1"
DIARIZE_MAX_SPEAKERS = max(1, min(12, _int_env("DIARIZE_MAX_SPEAKERS", 8)))
DIARIZE_PRELOAD_MAX_BYTES = max(0, _int_env("DIARIZE_PRELOAD_MAX_MB", 256)) * 1024 * 1024
DIARIZE_CACHE_MODEL = _bool_env("DIARIZE_CACHE_MODEL", True)
LDAP_ENABLED = _bool_env("LDAP_ENABLED", False)
LDAP_URL = os.getenv("LDAP_URL", "").strip()
LDAP_BIND_DN = os.getenv("LDAP_BIND_DN", "").strip()
LDAP_BIND_PASSWORD = os.getenv("LDAP_BIND_PASSWORD", "")
LDAP_BASE_DN = os.getenv("LDAP_BASE_DN", "").strip()
LDAP_USER_FILTER = os.getenv("LDAP_USER_FILTER", "(mail={username})").strip() or "(mail={username})"
LDAP_STARTTLS = _bool_env("LDAP_STARTTLS", False)
LDAP_TLS_VERIFY = _bool_env("LDAP_TLS_VERIFY", True)
LDAP_EMAIL_ATTR = os.getenv("LDAP_EMAIL_ATTR", "mail").strip() or "mail"

MAX_WHISPER_BYTES = 24 * 1024 * 1024
CHUNK_SECONDS = 12 * 60
QWEN_BASE_INTL = "https://dashscope-intl.aliyuncs.com/compatible-mode/v1"
QWEN_BASE_CN = "https://dashscope.aliyuncs.com/compatible-mode/v1"
QWEN_CHAT_MODELS = (
    "qwen3.7-plus",
    "qwen3.7-flash",
    "qwen3.8-max",
    "qwen-plus",
    "qwen-flash",
    "qwen-turbo",
)
QWEN_ASR_MODEL = "qwen3-asr-flash"
PAYG_ASR_MODELS = (
    "qwen3-asr-flash",
    "qwen3-asr-flash-2026-02-10",
    "qwen-audio-3.0-asr-flash",
)
TOKEN_PLAN_ASR_MODELS = ("qwen-audio-3.0-asr-flash",)
LOCAL_ASR_MODEL = "local-whisper"
WHISPER_SIZES = ("tiny", "base", "small", "medium", "large-v2", "large-v3")
GIGAAM_MODEL = "gigaam-multilingual"
GIGAAM_LARGE_MODEL = "gigaam-multilingual-large"
GIGAAM_REPO = "ai-sage/GigaAM-Multilingual"
GIGAAM_CHUNK_SECONDS = 24
# Код модели лежит в репозитории. Веса качаются только с этих коммитов.
GIGAAM_CODE_SHA256 = "6d02e640fbb5738ab11c030520a68654ef32f4ff363723db10534cf8b5d5c0e7"
GIGAAM_PINS = {
    "ctc": {
        "commit": "2f8a57144e6ec3adfd32fe0484d9ea9913305bc8",
        "weights_sha256": "e1db43873ec5e296f229572e06e2470fc157ac9f8d4aacabda295630b9b91728",
        "weights_size": 883170115,
        "config_sha256": "c830232c7d51688a630a221517b52585ab5ee57e1d3c21bcbae01759351d2653",
    },
    "large_ctc": {
        "commit": "3905cd51c3ed4e88c8edf33f3302969ba480a327",
        "weights_sha256": "c3fabefb50b41f08f4d7ad44e02c26c37d242882704cdcca2ebd98e45eff73d1",
        "weights_size": 2341592643,
        "config_sha256": "5ea1089c77b60e094352d7fb7bfb6580906b380c4dc7053edb4f7f0a1f59c172",
    },
}
QWEN_ASR_MODELS = TOKEN_PLAN_ASR_MODELS + PAYG_ASR_MODELS
TOKEN_PLAN_BASE = "https://token-plan.ap-southeast-1.maas.aliyuncs.com/compatible-mode/v1"
GEMINI_BASE = "https://generativelanguage.googleapis.com/v1beta/openai/"
GEMINI_CHAT_MODELS = (
    "gemini-3.8-flash",
    "gemini-2.5-flash",
    "gemini-2.5-pro",
)
OPENROUTER_BASE = "https://openrouter.ai/api/v1"
OPENROUTER_CHAT_MODEL = "openai/gpt-4o-mini"


def restrict_path(path: Path, mode: int) -> None:
    try:
        if path.exists():
            os.chmod(path, mode)
    except OSError:
        pass


def ensure_dirs() -> None:
    for path in (DATA_DIR, UPLOAD_DIR, AUDIO_DIR, WHISPER_DIR, DATA_DIR / "hf", DATA_DIR / "exports"):
        path.mkdir(parents=True, exist_ok=True)
        restrict_path(path, stat.S_IRWXU)
    restrict_path(ENV_PATH, stat.S_IRUSR | stat.S_IWUSR)
    os.environ.setdefault("HF_HOME", str(DATA_DIR / "hf"))
    os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")


def is_gemini_key(key: str) -> bool:
    secret = key.strip()
    return secret.startswith("AIza") or secret.startswith("AQ.")


def is_openrouter_key(key: str) -> bool:
    return key.strip().startswith("sk-or-")


def is_cloud_base(url: str) -> bool:
    folded = (url or "").lower()
    return any(
        part in folded
        for part in (
            "api.openai.com",
            "generativelanguage.googleapis.com",
            "dashscope",
            "token-plan",
            "openrouter.ai",
        )
    )


def is_private_base(url: str | None = None) -> bool:
    base = get_base_url() if url is None else url
    base = (base or "").strip()
    return bool(base) and not is_cloud_base(base)


def detect_provider(key: str | None = None) -> str:
    if key is None and (snapshot := _model_settings.get()) is not None:
        return snapshot.provider
    secret = (key if key is not None else OPENAI_API_KEY).strip()
    if secret.startswith(("sk-ws-", "sk-sp-")):
        return "qwen"
    if is_gemini_key(secret):
        return "gemini"
    if is_openrouter_key(secret):
        return "openrouter"
    base = OPENAI_BASE_URL or ""
    if "dashscope" in base or "token-plan" in base:
        return "qwen"
    if "generativelanguage.googleapis.com" in base:
        return "gemini"
    if "openrouter.ai" in base:
        return "openrouter"
    if secret:
        return "openai"
    return "none"


def provider_label(provider: str | None = None) -> str:
    name = provider or detect_provider()
    if name == "qwen":
        return "Qwen"
    if name == "gemini":
        return "Gemini"
    if name == "openrouter":
        return "OpenRouter"
    if name == "openai" and is_private_base():
        return "Локальный API"
    if name == "openai":
        return "OpenAI"
    return "API"


def chat_label(model: str | None = None) -> str:
    """Short name of the configured chat model, for progress text."""
    name = (model if model is not None else get_chat_model()).strip()
    folded = name.lower()
    vendor, _, rest = folded.partition("/")
    target = rest or folded
    if "minimax" in target or target.startswith("abab"):
        return "Minimax"
    if "claude" in target or vendor == "anthropic":
        return "Claude"
    if "gemini" in target:
        return "Gemini"
    if "qwen" in target:
        return "Qwen"
    if target.startswith("gpt") or vendor == "openai" or "openai" in target:
        return "OpenAI"
    if "/" in name:
        return name.split("/", 1)[1] or name
    return name or "Модель"


def default_base_url(key: str) -> str:
    if key.startswith("sk-sp-"):
        return TOKEN_PLAN_BASE
    if key.startswith("sk-ws-"):
        return QWEN_BASE_INTL
    if is_gemini_key(key):
        return GEMINI_BASE
    if is_openrouter_key(key):
        return OPENROUTER_BASE
    return ""


def is_token_plan() -> bool:
    if (snapshot := _model_settings.get()) is not None:
        return snapshot.token_plan
    return OPENAI_API_KEY.startswith("sk-sp-") or "token-plan" in (OPENAI_BASE_URL or "")


def default_chat_model() -> str:
    provider = detect_provider()
    if provider == "gemini":
        return GEMINI_CHAT_MODELS[0]
    if provider == "openrouter":
        return OPENROUTER_CHAT_MODEL
    if is_token_plan() or provider == "qwen":
        return "qwen3.7-plus"
    return "gpt-4o"


def default_asr_model() -> str:
    provider = detect_provider()
    if is_token_plan() or provider in {"gemini", "openrouter"}:
        return LOCAL_ASR_MODEL
    if provider == "qwen":
        return QWEN_ASR_MODEL
    return "whisper-1"


def asr_model_candidates(preferred: str | None = None) -> list[str]:
    first = preferred or get_asr_model()
    extras = TOKEN_PLAN_ASR_MODELS if is_token_plan() else QWEN_ASR_MODELS
    return [item for item in dict.fromkeys([first, *extras]) if item and not is_local_asr(item)]


def _asr_name(model: str | None = None) -> str:
    return (model if model is not None else get_asr_model()).strip().lower()


def is_gigaam_asr(model: str | None = None) -> bool:
    name = _asr_name(model)
    return name.startswith("gigaam") or name in {"sber", "sber-gigaam"}


def is_whisper_asr(model: str | None = None) -> bool:
    name = _asr_name(model)
    if is_gigaam_asr(name):
        return False
    return name in {"local", LOCAL_ASR_MODEL, "faster-whisper"} or name.startswith("local-")


def is_local_asr(model: str | None = None) -> bool:
    return is_whisper_asr(model) or is_gigaam_asr(model)


def local_whisper_size(model: str | None = None) -> str:
    if model is None and (snapshot := _model_settings.get()) is not None:
        return snapshot.whisper_size
    current = _asr_name(model)
    size = ""
    if current.startswith("local-whisper-"):
        size = current[len("local-whisper-") :]
    elif current.startswith("local-") and current not in {LOCAL_ASR_MODEL, "local", "faster-whisper"}:
        rest = current.split("-", 1)[1]
        size = rest[len("whisper-") :] if rest.startswith("whisper-") else rest
    if size in WHISPER_SIZES:
        return size
    raw = os.getenv("LOCAL_WHISPER_SIZE", "").strip().lower()
    if raw in WHISPER_SIZES:
        return raw
    return "small"


def gigaam_revision(model: str | None = None) -> str:
    return "large_ctc" if "large" in _asr_name(model) else "ctc"


def asr_engine_label(model: str | None = None) -> str:
    if is_gigaam_asr(model):
        return "GigaAM Multilingual 600M" if gigaam_revision(model) == "large_ctc" else "GigaAM Multilingual 220M"
    if is_whisper_asr(model):
        return f"Whisper {local_whisper_size(model)}"
    name = (model if model is not None else get_asr_model()).strip()
    return name or "ASR"


def canonical_asr_model(model: str | None = None) -> str:
    if is_gigaam_asr(model):
        return GIGAAM_LARGE_MODEL if gigaam_revision(model) == "large_ctc" else GIGAAM_MODEL
    if is_whisper_asr(model):
        size = local_whisper_size(model)
        return LOCAL_ASR_MODEL if size == "small" else f"local-whisper-{size}"
    return (model if model is not None else get_asr_model()).strip()


def is_payg_asr(model: str) -> bool:
    name = (model or "").strip().lower()
    return name in PAYG_ASR_MODELS or name.endswith("asr-flash")


def migrate_token_plan_asr() -> None:
    if not is_token_plan():
        return
    current = get_asr_model()
    if is_local_asr(current) or current in {REMOTE_ASR, "qwen-audio-3.0-asr-flash"}:
        return
    apply_connection(get_base_url(), get_chat_model(), default_asr_model())


def get_hf_token() -> str:
    return HF_TOKEN


def get_api_key() -> str:
    if (snapshot := _model_settings.get()) is not None:
        return snapshot.api_key
    return OPENAI_API_KEY


def get_base_url() -> str:
    if (snapshot := _model_settings.get()) is not None:
        return snapshot.base_url
    return OPENAI_BASE_URL or default_base_url(OPENAI_API_KEY)


def get_chat_model() -> str:
    if (snapshot := _model_settings.get()) is not None:
        return snapshot.chat_model
    if OPENAI_MODEL:
        return OPENAI_MODEL
    return default_chat_model()


def _protocol_profile_id() -> str:
    return hashlib.sha256(json.dumps([get_base_url().rstrip("/"), get_chat_model()],
                                      ensure_ascii=False).encode("utf-8")).hexdigest()


def _protocol_profiles() -> dict:
    try:
        data = json.loads(PROTOCOL_MODEL_LIMITS or "{}")
        if not isinstance(data, dict):
            return {}
        result = {}
        for key, value in data.items():
            if not isinstance(key, str) or len(key) != 64 or not isinstance(value, dict):
                continue
            ctx, out = value.get("context_tokens"), value.get("output_tokens")
            if ctx is not None and (type(ctx) is not int or not 4096 <= ctx <= MAX_CONTEXT_TOKENS):
                continue
            if out is not None and (type(out) is not int or not 256 <= out <= MAX_OUTPUT_TOKENS):
                continue
            if ctx is not None or out is not None:
                result[key] = {"context_tokens": ctx, "output_tokens": out}
            if len(result) >= MAX_PROTOCOL_PROFILES:
                break
        return result
    except (ValueError, TypeError):
        return {}


def get_protocol_limits() -> ProtocolLimits:
    if (snapshot := _model_settings.get()) is not None:
        return snapshot.protocol_limits
    with _runtime_lock:
        profile_id = _protocol_profile_id()
        saved = _protocol_profiles().get(profile_id, {})
        context_override = saved.get("context_tokens")
        output_override = saved.get("output_tokens")
        context = context_override if context_override is not None else PROTOCOL_CONTEXT_TOKENS
        default_output = min(PROTOCOL_OUTPUT_TOKENS, context // 4)
        # Preserve the old default, but an explicit provider limit may be larger
        # than one quarter of the window. Always leave room for input/framing.
        output = min(output_override, context - 1024) if output_override is not None else default_output
        return ProtocolLimits(profile_id, context_override, output_override, context, output,
                              PROTOCOL_CONTEXT_TOKENS, default_output)


def protocol_limits_snapshot() -> dict:
    with _runtime_lock:
        limits = get_protocol_limits()
        return {**limits.__dict__, "model": get_chat_model(),
                "tokenizer_configured": bool(PROTOCOL_TOKENIZER_PATH)}


@_serialized
def save_protocol_limits(profile_id: str, context_tokens: int | None, output_tokens: int | None) -> None:
    current = get_protocol_limits()
    if profile_id != current.profile_id:
        raise ValueError("Модель или адрес сервера изменились. Обновите настройки и повторите сохранение.")
    if context_tokens is not None and (type(context_tokens) is not int or not 4096 <= context_tokens <= MAX_CONTEXT_TOKENS):
        raise ValueError("Размер контекста должен быть от 4096 до 4194304 токенов.")
    if output_tokens is not None and (type(output_tokens) is not int or not 256 <= output_tokens <= MAX_OUTPUT_TOKENS):
        raise ValueError("Лимит ответа должен быть от 256 до 262144 токенов.")
    window = context_tokens if context_tokens is not None else PROTOCOL_CONTEXT_TOKENS
    if output_tokens is not None and output_tokens > window - 1024:
        raise ValueError("Оставьте не менее 1024 токенов окна для входа и служебных сообщений.")
    profiles = _protocol_profiles()
    if context_tokens is None and output_tokens is None:
        profiles.pop(profile_id, None)
    else:
        if profile_id not in profiles and len(profiles) >= MAX_PROTOCOL_PROFILES:
            raise ValueError("Достигнут лимит сохранённых профилей моделей.")
        profiles[profile_id] = {"context_tokens": context_tokens, "output_tokens": output_tokens}
    _commit_settings({"PROTOCOL_MODEL_LIMITS": json.dumps(profiles, separators=(",", ":"), sort_keys=True)})


def get_asr_model() -> str:
    if (snapshot := _model_settings.get()) is not None:
        return snapshot.asr_model
    if WHISPER_MODEL:
        return WHISPER_MODEL
    return default_asr_model()


def is_qwen() -> bool:
    return detect_provider() == "qwen"


_env_lock = threading.Lock()
_ldap_settings_lock = threading.Lock()


def _replace_env(original: str, values: dict[str, str]) -> None:
    """Stage in the target directory; never truncate the live configuration."""
    fd, name = tempfile.mkstemp(prefix=".env-", dir=ENV_PATH.parent)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(original)
        for key, value in values.items():
            set_key(str(temporary), key, value, quote_mode="always")
        os.chmod(temporary, stat.S_IRUSR | stat.S_IWUSR)
        # set_key replaces its input, so sync the final staged inode, not fd.
        with temporary.open("r+b") as stream:
            os.fsync(stream.fileno())
        os.replace(temporary, ENV_PATH)
        # The rename is now committed. A directory-sync error must not report
        # a rejected save while the new configuration is already visible.
        if os.name == "posix":
            try:
                parent_fd = os.open(ENV_PATH.parent, os.O_RDONLY)
                try:
                    os.fsync(parent_fd)
                finally:
                    os.close(parent_fd)
            except OSError:
                logging.getLogger(__name__).warning("Settings saved, but directory sync failed")
    finally:
        temporary.unlink(missing_ok=True)


def initialize_env(source: Path) -> None:
    """Copy bootstrap settings once; an existing persistent file always wins."""
    with _env_lock:
        if ENV_PATH.exists():
            return
        ENV_PATH.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        _replace_env(source.read_text(encoding="utf-8"), {})


def _upsert_env(values: dict[str, str]) -> None:
    """Serialize updates and atomically replace a correctly quoted dotenv file."""
    with _env_lock:
        source = ENV_PATH if ENV_PATH.exists() else ROOT / ".env.example"
        original = source.read_text(encoding="utf-8") if source.exists() else ""
        _replace_env(original, values)


@_serialized
def set_runtime(key: str, base_url: str = "", chat_model: str = "", asr_model: str = "") -> None:
    global OPENAI_API_KEY, OPENAI_BASE_URL, OPENAI_MODEL, WHISPER_MODEL
    OPENAI_API_KEY = key
    OPENAI_BASE_URL = base_url
    if chat_model:
        OPENAI_MODEL = chat_model
    if asr_model:
        WHISPER_MODEL = asr_model
    os.environ["OPENAI_API_KEY"] = key
    if OPENAI_BASE_URL:
        os.environ["OPENAI_BASE_URL"] = OPENAI_BASE_URL
    else:
        os.environ.pop("OPENAI_BASE_URL", None)
    if OPENAI_MODEL:
        os.environ["OPENAI_MODEL"] = OPENAI_MODEL
    if WHISPER_MODEL:
        os.environ["WHISPER_MODEL"] = WHISPER_MODEL


@_serialized
def set_openai_api_key(key: str) -> None:
    key = key.strip()
    payload = {"OPENAI_API_KEY": key}
    if key.startswith("sk-ws-") or key.startswith("sk-sp-"):
        payload["OPENAI_BASE_URL"] = default_base_url(key)
        if not (OPENAI_MODEL or "").startswith("qwen"):
            payload["OPENAI_MODEL"] = "qwen3.7-plus" if key.startswith("sk-sp-") else "qwen-plus"
        if key.startswith("sk-sp-"):
            if not is_local_asr(WHISPER_MODEL):
                payload["WHISPER_MODEL"] = LOCAL_ASR_MODEL
        elif not (WHISPER_MODEL or "").startswith("qwen") and not is_local_asr(WHISPER_MODEL):
            payload["WHISPER_MODEL"] = QWEN_ASR_MODEL
    elif is_gemini_key(key):
        payload["OPENAI_BASE_URL"] = GEMINI_BASE
        if not (OPENAI_MODEL or "").startswith("gemini"):
            payload["OPENAI_MODEL"] = GEMINI_CHAT_MODELS[0]
        if not is_local_asr(WHISPER_MODEL):
            payload["WHISPER_MODEL"] = LOCAL_ASR_MODEL
    elif is_openrouter_key(key):
        payload["OPENAI_BASE_URL"] = OPENROUTER_BASE
        if "/" not in (OPENAI_MODEL or ""):
            payload["OPENAI_MODEL"] = OPENROUTER_CHAT_MODEL
        if not is_local_asr(WHISPER_MODEL):
            payload["WHISPER_MODEL"] = LOCAL_ASR_MODEL
    elif OPENAI_BASE_URL and (
        "generativelanguage.googleapis.com" in OPENAI_BASE_URL
        or "dashscope" in OPENAI_BASE_URL
        or "token-plan" in OPENAI_BASE_URL
        or "openrouter.ai" in OPENAI_BASE_URL
    ):
        payload["OPENAI_BASE_URL"] = ""
        model = OPENAI_MODEL or ""
        if model.startswith(("qwen", "gemini")) or "/" in model:
            payload["OPENAI_MODEL"] = "gpt-4o"
        if (WHISPER_MODEL or "").startswith("qwen"):
            payload["WHISPER_MODEL"] = LOCAL_ASR_MODEL
    if WHISPER_MODEL == REMOTE_ASR:
        payload.pop("WHISPER_MODEL", None)
    _commit_settings(payload)


@_serialized
def apply_connection(base_url: str, chat_model: str, asr_model: str) -> None:
    payload = {
        "OPENAI_BASE_URL": base_url, "OPENAI_MODEL": chat_model, "WHISPER_MODEL": asr_model,
    }
    if is_whisper_asr(asr_model):
        payload["LOCAL_WHISPER_SIZE"] = local_whisper_size(asr_model)
    _commit_settings(payload)


def normalize_asr_url(value: str) -> str:
    url = value.strip().rstrip("/")
    try:
        parts = urlsplit(url)
        valid = (parts.scheme in {"https", "http"} and parts.hostname and parts.port != 0
                 and parts.username is None and parts.password is None
                 and not any(c.isspace() or ord(c) < 32 or c in "?#\\"
                             for c in url))
    except ValueError:
        valid = False
    if not valid:
        raise ValueError("Укажите HTTP(S)-адрес API без пароля, параметров и фрагмента.")
    if url.endswith("/audio/transcriptions"):
        return url.removesuffix("/audio/transcriptions")
    return url if parts.path else url + "/v1"


def get_asr_connection() -> AsrConnection:
    if (snapshot := _model_settings.get()) is not None:
        return snapshot.asr_connection
    with _runtime_lock:
        return AsrConnection(ASR_API_BASE_URL, ASR_API_KEY, ASR_API_MODEL)


@_serialized
def resolve_asr_connection(base_url: str, key: str, model: str = "") -> AsrConnection:
    url = normalize_asr_url(base_url)
    key = key.strip()
    if not key and ASR_API_KEY and ASR_API_BASE_URL and url == normalize_asr_url(ASR_API_BASE_URL):
        key = ASR_API_KEY
    if not key or not key.isascii() or any(not 33 <= ord(c) <= 126 for c in key):
        raise ValueError("Введите Bearer-ключ для этого адреса без префикса Bearer.")
    return AsrConnection(url, key, model.strip())


@_serialized
def save_asr(engine: str, base_url: str = "", key: str = "", model: str = "") -> None:
    engine = engine.strip()
    if not engine:
        raise ValueError("Укажите модель расшифровки.")
    payload = {"WHISPER_MODEL": engine}
    if engine == REMOTE_ASR:
        connection = resolve_asr_connection(base_url, key, model)
        if not connection.model:
            raise ValueError("Выберите модель расшифровки или укажите её имя.")
        payload.update(ASR_API_BASE_URL=connection.base_url, ASR_API_KEY=connection.key,
                       ASR_API_MODEL=connection.model)
    elif is_whisper_asr(engine):
        payload["LOCAL_WHISPER_SIZE"] = local_whisper_size(engine)
    _commit_settings(payload)


@_serialized
def asr_admin_settings() -> dict:
    connection = get_asr_connection()
    return {"engine": canonical_asr_model(), "base_url": connection.base_url,
            "model": connection.model, "key_set": bool(connection.key)}


def save_chat_model(model: str) -> None:
    _commit_settings({"OPENAI_MODEL": model})


def clear_openai_api_key() -> None:
    set_openai_api_key("")


def admin_configured() -> bool:
    return bool(ADMIN_USER and ADMIN_PASSWORD_HASH)


def get_setup_token() -> str:
    return SETUP_TOKEN


def get_admin_user() -> str:
    return ADMIN_USER


def get_admin_password_hash() -> str:
    return ADMIN_PASSWORD_HASH


def set_admin_credentials(username: str, password_hash: str) -> None:
    _commit_settings({"ADMIN_USER": username.strip(), "ADMIN_PASSWORD_HASH": password_hash.strip()})


def get_ui_theme() -> str:
    name = (UI_THEME or "classic").strip().lower()
    return name if name in UI_THEMES else "classic"


def set_ui_theme(theme: str) -> str:
    name = (theme or "classic").strip().lower()
    if name not in UI_THEMES:
        raise ValueError("Неизвестная тема")
    _commit_settings({"UI_THEME": name})
    return name


def get_max_jobs() -> int:
    return MAX_JOBS


def set_max_jobs(value: int) -> int:
    bounded = max(1, min(MAX_JOBS_LIMIT, int(value)))
    _commit_settings({"MAX_JOBS": bounded})
    return bounded


def get_public_base_url() -> str:
    return PUBLIC_BASE_URL.rstrip("/")


def set_public_base_url(url: str) -> str:
    cleaned = url.strip().rstrip("/")
    _commit_settings({"PUBLIC_BASE_URL": cleaned})
    return cleaned


def get_smtp_host() -> str:
    return SMTP_HOST


def get_smtp_port() -> int:
    return SMTP_PORT


def get_smtp_user() -> str:
    return SMTP_USER


def get_smtp_password() -> str:
    return SMTP_PASSWORD


def get_smtp_from() -> str:
    return SMTP_FROM or SMTP_USER


def get_smtp_starttls() -> bool:
    return SMTP_STARTTLS


def smtp_configured() -> bool:
    return bool(SMTP_HOST and get_smtp_from())


def set_smtp(
    *,
    host: str,
    port: int,
    user: str,
    password: str,
    from_addr: str,
    starttls: bool,
    public_url: str | None = None,
) -> None:
    payload = {
        "SMTP_HOST": host.strip(), "SMTP_PORT": max(1, min(65535, int(port))),
        "SMTP_USER": user.strip(), "SMTP_FROM": from_addr.strip(), "SMTP_STARTTLS": bool(starttls),
    }
    if password:
        payload["SMTP_PASSWORD"] = password
    if public_url is not None:
        payload["PUBLIC_BASE_URL"] = public_url.strip().rstrip("/")
    _commit_settings(payload)


def ldap_enabled() -> bool:
    return LDAP_ENABLED


def get_ldap_url() -> str:
    return LDAP_URL


def get_ldap_bind_dn() -> str:
    return LDAP_BIND_DN


def get_ldap_bind_password() -> str:
    return LDAP_BIND_PASSWORD


def get_ldap_base_dn() -> str:
    return LDAP_BASE_DN


def get_ldap_user_filter() -> str:
    return LDAP_USER_FILTER or "(mail={username})"


def get_ldap_starttls() -> bool:
    return LDAP_STARTTLS


def get_ldap_tls_verify() -> bool:
    return LDAP_TLS_VERIFY


def get_ldap_email_attr() -> str:
    return LDAP_EMAIL_ATTR or "mail"


def ldap_configured() -> bool:
    url = get_ldap_url()
    return bool(
        ldap_enabled()
        and url.startswith(("ldap://", "ldaps://"))
        and get_ldap_base_dn()
        and "{username}" in get_ldap_user_filter()
    )


def set_ldap(
    *,
    enabled: bool,
    url: str,
    bind_dn: str,
    bind_password: str,
    base_dn: str,
    user_filter: str,
    starttls: bool,
    tls_verify: bool,
    email_attr: str,
) -> None:
    # Stage the whole change. A failed persistence attempt must not switch the
    # running connection or invalidate the last usable directory snapshot.
    runtime = {
        "LDAP_ENABLED": bool(enabled), "LDAP_URL": url.strip(), "LDAP_BIND_DN": bind_dn.strip(),
        "LDAP_BASE_DN": base_dn.strip(), "LDAP_USER_FILTER": user_filter.strip() or "(mail={username})",
        "LDAP_STARTTLS": bool(starttls), "LDAP_TLS_VERIFY": bool(tls_verify),
        "LDAP_EMAIL_ATTR": email_attr.strip() or "mail",
    }
    if bind_password:
        runtime["LDAP_BIND_PASSWORD"] = bind_password
    with _ldap_settings_lock:
        _commit_settings(runtime)
