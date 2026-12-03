from __future__ import annotations

from . import store
from .sheet import csv_bytes, xlsx_bytes

PAGE_SIZES = (20, 40, 100)

LABELS = {
    "user.create": "Создан пользователь",
    "user.delete": "Удалён пользователь",
    "user.auth": "Сменён способ входа",
    "user.password": "Сброшен пароль",
    "user.limit": "Изменён архив",
    "ldap.scopes": "Изменены области поиска в каталоге",
    "ldap.save": "Изменён каталог",
    "ldap.sync.request": "Запрошено обновление кэша AD",
    "ldap.sync.error": "Ошибка обновления кэша AD",
    "ldap.schedule": "Изменено расписание обновления AD",
    "meeting.delete": "Удалена встреча",
    "meeting.stop": "Обработка остановлена",
    "meeting.restart": "Обработка запущена заново",
    "protocol.edit": "Отредактирован протокол",
    "prompts.save": "Сохранены промпты LLM",
    "speaker.rename": "Переименован спикер",
    "speaker.reassign": "Реплики перенесены",
    "email.confirm": "Отправка протокола подтверждена",
    "speaker.merge": "Спикеры объединены",
    "email.send": "Протокол отправлен",
    "email.open": "Открыт черновик письма",
    "email.fail": "Письмо не ушло",
    "admin.setup": "Создан администратор",
    "admin.login": "Вход администратора",
    "admin.login.fail": "Неудачный вход администратора",
    "user.login": "Вход пользователя",
    "user.login.fail": "Неудачный вход",
    "key.save": "Сохранён ключ",
    "key.delete": "Ключ удалён",
    "asr.save": "Изменены настройки расшифровки",
    "models.save": "Сменены модели",
    "protocol.limits.save": "Изменены лимиты генерации протокола",
    "smtp.save": "Изменена почта",
    "context.settings": "Изменены настройки контекста",
    "context.search": "Изменён источник поиска спикеров",
    "context.directory": "Изменены поля и домены синхронизации AD",
    "context.sync": "Обновлён справочник AD",
    "context.import": "Загружен корпоративный словарь",
    "terms.schedule": "Изменено расписание поиска терминов",
    "terms.scan": "Запрошен поиск терминов",
    "terms.stop": "Остановлен поиск терминов",
    "terms.approve": "Подтверждены варианты терминов",
    "terms.reject": "Отклонены варианты терминов",
    "terms.reject_pending": "Отклонены все предложения на проверке",
    "terms.defer": "Отложены варианты терминов",
    "terms.reopen": "Термины возвращены на проверку",
}

HEADERS = ["Время", "Кто", "Событие", "Код", "Объект", "Подробности"]


def present(row: dict) -> dict:
    item = dict(row)
    action = str(item.get("action") or "")
    item["label"] = LABELS.get(action, action)
    return item


def page(limit: int) -> list[dict]:
    return [present(row) for row in store.list_audit(limit)]


def export_table() -> tuple[list[str], list[list[str]]]:
    rows = []
    for row in store.list_audit(store.AUDIT_KEEP):
        action = str(row.get("action") or "")
        rows.append(
            [
                str(row.get("at") or ""),
                str(row.get("actor") or ""),
                LABELS.get(action, action),
                action,
                str(row.get("target") or ""),
                str(row.get("detail") or ""),
            ]
        )
    return HEADERS, rows


def export_csv() -> bytes:
    headers, rows = export_table()
    return csv_bytes(headers, rows)


def export_xlsx() -> bytes:
    headers, rows = export_table()
    return xlsx_bytes(headers, rows)
