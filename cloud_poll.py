"""Облачный сборщик вакансий для GitHub Actions.

Один запуск = подключение к Telegram строковой сессией, чтение НОВЫХ сообщений
в источниках относительно курсора (cursor.json), пересылка их в целевой канал
и завершение. Постоянный процесс не нужен: GitHub Actions запускает этот скрипт
по расписанию.

Обязательные переменные окружения (GitHub Actions secrets):
  TG_API_ID, TG_API_HASH, TG_SESSION (StringSession), TG_TARGET, TG_SOURCES (JSON-массив).
Необязательные:
  TG_REQUIRE_KEYWORD=true|false, TG_DRY_RUN=true, CURSOR_PATH.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

from telethon import TelegramClient, utils
from telethon.errors import FloodWaitError
from telethon.sessions import StringSession

BASE_DIR = Path(__file__).resolve().parent
CURSOR_PATH = Path(os.environ.get("CURSOR_PATH") or (BASE_DIR / "cursor.json"))

DEFAULT_KEYWORDS = [
    "вакансия", "вакансии", "требуется", "требуются", "ищем", "разыскиваем",
    "приглашаем на работу", "на работу", "зарплат", "оклад", "трудоустройств",
    "подработк", "сменн", "график работы", "удалённ", "удаленн", "опыт работы",
    "жумуш", "жалдоо", "айлык", "ишке", "ишчи", "маек",
    "vacancy", "job", "hiring", "wanted", "salary",
    "full-time", "part-time", "remote",
]


def log(*parts: Any) -> None:
    print(time.strftime("%Y-%m-%d %H:%M:%S"), *parts, flush=True)


def parse_sources() -> list[str]:
    raw = (os.environ.get("TG_SOURCES") or "").strip()
    if not raw:
        return []
    if raw.startswith("["):
        try:
            value = json.loads(raw)
            return [str(item).strip() for item in value if str(item).strip()]
        except json.JSONDecodeError:
            pass
    return [part.strip() for part in re.split(r"[\n;]+|,(?=https?://|@)", raw) if part.strip()]


def load_cursor() -> dict[str, Any]:
    if CURSOR_PATH.exists():
        try:
            data = json.loads(CURSOR_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("chats"), dict):
                return data
        except Exception:
            log("cursor.json повреждён, начинаю с пустого курсора")
    return {"version": 1, "chats": {}}


def save_cursor(cursor: dict[str, Any]) -> None:
    tmp = CURSOR_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cursor, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(CURSOR_PATH)


def keyword_hit(text: str, keywords: list[str]) -> bool:
    low = (text or "").lower()
    return any(str(word).lower() in low for word in keywords if str(word).strip())


# Рекламные/информационные посты и подборки каналов, а не конкретная вакансия.
# Подстроки в нижнем регистре; собраны по реальным ложным срабатываниям.
PROMO_MARKERS = [
    "кастинг", "кастинги", "рекламные интеграции", "ты блогер",
    "блогер в кыргызстане", "тут публикуются кастинги",
    "в thread", "в thread’ах", "в threads", "есть и в thread",
    "homehub", "ищете квартиру", "сдаёте жильё", "сдаете жилье",
    "аренда квартир", "резюме файлом", "собирать его с нуля",
    "работодатели часто просят", "по вопросам рекламы", "реклама в канале",
    "для рекламодателей", "подписывайтесь на наш канал", "подписывайся на канал",
]

# Сильные признаки конкретного найма. Одного слабого слова «вакансия»
# недостаточно (оно бывает в рекламных подборках) — но промо-фильтр
# срабатывает раньше, поэтому здесь оно оставлено для обычных постов.
STRONG_HIRING_MARKERS = [
    "требуется", "требуются", "требует", "ищем ", "разыскиваем",
    "приглашаем на работу", "на работу", "работа для", "вакансия", "вакансии",
    "зарплат", "оклад", "з/п", "сом", "трудоустройств",
    "график работы", "опыт работы", "подработк",
    "жумуш", "жалдоо", "айлык", "ишке", "ишчи", "керек", "маек",
    "hiring", "wanted", "vacancy", "we are looking", "job opening",
]


def vacancy_signal(text: str) -> tuple[bool, str]:
    """Грубый первый фильтр перед серверным классификатором Supabase:
    возвращает (похоже_на_вакансию, причина)."""
    low = (text or "").lower()
    if not low.strip():
        return False, "empty"
    for marker in PROMO_MARKERS:
        if marker in low:
            return False, f"promo:{marker}"
    for marker in STRONG_HIRING_MARKERS:
        if marker in low:
            return True, f"signal:{marker.strip()}"
    # Запасной широкий список на нестандартные формулировки.
    if keyword_hit(low, DEFAULT_KEYWORDS):
        return True, "keyword-fallback"
    return False, "no-hiring-signal"


_INVITE_RE = re.compile(r"t\.me/(?:\+|joinchat/)([A-Za-z0-9_-]+)", re.IGNORECASE)
_USERNAME_RE = re.compile(
    r"(?:https?://)?t\.me/([A-Za-z0-9_]{4,32})|@([A-Za-z0-9_]{4,32})",
    re.IGNORECASE,
)


def invite_hash(ref: str) -> str | None:
    match = _INVITE_RE.search(ref)
    return match.group(1) if match else None


def username_of(ref: str) -> str | None:
    if "joinchat/" in ref or re.search(r"t\.me/\+", ref, re.IGNORECASE):
        return None
    match = _USERNAME_RE.search(ref)
    if not match:
        return None
    return (match.group(1) or match.group(2) or "").lower() or None


class NameIndex:
    def __init__(self) -> None:
        self.by_username: dict[str, Any] = {}
        self.names: list[tuple[str, Any]] = []

    @classmethod
    async def build(cls, client: TelegramClient) -> "NameIndex":
        index = cls()
        try:
            async for dialog in client.iter_dialogs():
                entity = getattr(dialog, "entity", None)
                if entity is None:
                    continue
                username = getattr(entity, "username", None)
                if username:
                    index.by_username[username.lower()] = entity
                title = getattr(dialog, "name", None) or getattr(entity, "title", None)
                if title:
                    index.names.append((title.strip().lower(), entity))
        except Exception as exc:
            log("не удалось построить индекс диалогов:", exc)
        return index

    def find_name(self, query: str) -> Any | None:
        wanted = query.strip().lower()
        for name, entity in self.names:
            if name == wanted:
                return entity
        for name, entity in self.names:
            if wanted and wanted in name:
                return entity
        return None


async def resolve_chat(client: TelegramClient, ref: str, names: NameIndex) -> Any:
    text = str(ref).strip()

    invite = invite_hash(text)
    if invite:
        try:
            from telethon.tl.functions.messages import (
                CheckChatInviteRequest,
                ImportChatInviteRequest,
            )

            preview = await client(CheckChatInviteRequest(invite))
            existing = getattr(preview, "chat", None)
            if existing is not None:
                return existing
            joined = await client(ImportChatInviteRequest(invite))
            chats = getattr(joined, "chats", None)
            if chats:
                return chats[0]
        except Exception:
            pass

    username = username_of(text)
    if username:
        if username in names.by_username:
            return names.by_username[username]
        try:
            return await client.get_entity(username)
        except Exception:
            pass

    if re.fullmatch(r"-?\d+", text):
        return await client.get_entity(int(text))

    entity = names.find_name(text)
    if entity is not None:
        return entity

    raise RuntimeError(f"чат не найден: {text}")


async def forward_with_retry(
    client: TelegramClient, target: Any, from_chat: Any, ids: list[int]
) -> bool:
    for attempt in (1, 2, 3):
        try:
            await client.forward_messages(target, ids, from_chat)
            return True
        except FloodWaitError as exc:
            wait_seconds = min(int(getattr(exc, "seconds", 60)) + 3, 900)
            log(f"FloodWait: пауза {wait_seconds} c (попытка {attempt})")
            await asyncio.sleep(wait_seconds)
        except Exception as exc:
            log(f"ошибка пересылки (попытка {attempt}): {exc}")
            await asyncio.sleep(3 * attempt)
    return False


async def main() -> int:
    api_id_raw = (os.environ.get("TG_API_ID") or "").strip()
    api_hash = (os.environ.get("TG_API_HASH") or "").strip()
    session_string = (os.environ.get("TG_SESSION") or "").strip()
    target_ref = (os.environ.get("TG_TARGET") or "").strip()
    sources = parse_sources()

    if not api_id_raw or not api_hash or not session_string:
        log("ОШИБКА: задайте секреты TG_API_ID, TG_API_HASH, TG_SESSION.")
        return 2
    if not target_ref or not sources:
        log("ОШИБКА: задайте TG_TARGET и TG_SOURCES.")
        return 2

    try:
        api_id = int(api_id_raw)
    except ValueError:
        log("ОШИБКА: TG_API_ID должен быть числом.")
        return 2

    require_keyword = (os.environ.get("TG_REQUIRE_KEYWORD", "true").lower() not in ("0", "false", "no"))
    dry_run = (os.environ.get("TG_DRY_RUN", "").lower() in ("1", "true", "yes"))
    keywords = DEFAULT_KEYWORDS
    custom_keywords = (os.environ.get("TG_KEYWORDS") or "").strip()
    if custom_keywords.startswith("["):
        try:
            keywords = [str(k) for k in json.loads(custom_keywords)]
        except json.JSONDecodeError:
            pass

    client = TelegramClient(StringSession(session_string), api_id, api_hash, flood_sleep_threshold=300)
    await client.connect()
    if not await client.is_user_authorized():
        log("ОШИБКА: TG_SESSION не авторизована (создайте новую через make_session.py).")
        await client.disconnect()
        return 2

    me = await client.get_me()
    log("Аккаунт:", getattr(me, "username", None) or me.id)

    names = await NameIndex.build(client)
    try:
        target = await resolve_chat(client, target_ref, names)
    except Exception as exc:
        log("ОШИБКА: целевой канал недоступен:", exc)
        await client.disconnect()
        return 2

    cursor = load_cursor()
    chats_cursor: dict[str, Any] = cursor.setdefault("chats", {})
    total_forwarded = 0

    for source_ref in sources:
        try:
            entity = await resolve_chat(client, source_ref, names)
        except Exception as exc:
            log("Источник пропущен:", source_ref, "->", exc)
            continue

        peer_id = utils.get_peer_id(entity)
        peer_key = str(peer_id)
        title = getattr(entity, "title", None) or getattr(entity, "username", None) or peer_key
        current = chats_cursor.get(peer_key) or {}
        last_id = current.get("last_id")

        try:
            if last_id is None:
                latest = await client.get_messages(entity, limit=1)
                baseline = latest[0].id if latest else 0
                chats_cursor[peer_key] = {"last_id": baseline, "title": title}
                log(f"[{title}] первый запуск: курсор установлен на {baseline}, история не пересылается.")
                continue

            messages: list[Any] = []
            async for message in client.iter_messages(entity, min_id=int(last_id), reverse=True):
                messages.append(message)

            if not messages:
                log(f"[{title}] новых сообщений нет (курсор {last_id}).")
                continue

            groups: list[dict[str, Any]] = []
            albums: dict[Any, dict[str, Any]] = {}
            for message in messages:
                text = getattr(message, "message", "") or ""
                grouped_id = getattr(message, "grouped_id", None)
                if grouped_id:
                    album = albums.get(grouped_id)
                    if album is None:
                        album = {
                            "ids": [message.id], "texts": [text],
                            "min_id": message.id, "max_id": message.id,
                            "key": f"album:{peer_id}:{grouped_id}",
                        }
                        albums[grouped_id] = album
                        groups.append(album)
                    else:
                        album["ids"].append(message.id)
                        if text:
                            album["texts"].append(text)
                        album["max_id"] = max(album["max_id"], message.id)
                else:
                    groups.append({
                        "ids": [message.id], "texts": [text],
                        "min_id": message.id, "max_id": message.id,
                        "key": f"msg:{peer_id}:{message.id}",
                    })

            success_max = int(last_id)
            source_had_failure = False

            for group in groups:
                combined_text = "\n".join(t for t in group["texts"] if t).strip()

                if not combined_text:
                    success_max = max(success_max, group["max_id"])
                    continue
                if require_keyword:
                    is_vacancy, reason = vacancy_signal(combined_text)
                    if not is_vacancy:
                        log(f"[{title}] пропуск ({reason}): {group['key']}")
                        success_max = max(success_max, group["max_id"])
                        continue

                if dry_run:
                    log(f"[DRY-RUN] [{title}] переслал бы {group['key']}: {combined_text[:120]!r}")
                    source_had_failure = True  # не двигаем курсор в dry-run
                    break

                ok = await forward_with_retry(client, target, entity, group["ids"])
                if not ok:
                    source_had_failure = True
                    log(f"[{title}] остановка на {group['key']}, курсор не продвигается.")
                    break

                total_forwarded += 1
                success_max = max(success_max, group["max_id"])
                log(f"[{title}] переслано {group['key']} ({len(group['ids'])} сообщ.)")

            if not source_had_failure:
                chats_cursor[peer_key] = {"last_id": success_max, "title": title}
                save_cursor(cursor)
            else:
                log(f"[{title}] курсор сохранён частично: {success_max} (будет повтор).")
                save_cursor(cursor)

        except Exception as exc:
            log(f"[{title}] сбой обработки источника:", exc)

    save_cursor(cursor)
    log(f"Готово. Переслано групп: {total_forwarded}.")
    await client.disconnect()
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(asyncio.run(main()))
    except KeyboardInterrupt:
        raise SystemExit(130)
