"""Readiness for independently configured transcription and protocol services."""

from . import config, keys


def transcription_status() -> dict:
    model = config.get_asr_model()
    if config.is_local_asr(model):
        return {"ready": True, "message": ""}
    if model == config.REMOTE_ASR:
        connection = config.get_asr_connection()
        try:
            config.normalize_asr_url(connection.base_url)
            configured = bool(connection.key.strip() and connection.model.strip())
        except ValueError:
            configured = False
        return {"ready": configured, "message": "" if configured else
                "Настройте сервис распознавания речи в разделе «Администрирование»."}
    ready = bool(keys.snapshot().get("connected"))
    return {"ready": ready, "message": "" if ready else
            "Подключите провайдера распознавания в разделе «Администрирование»."}
