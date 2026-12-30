"""Одноразовый вход для ОБЛАЧНОГО сборщика.

Создаёт строковую сессию Telethon (StringSession) и сохраняет её вместе
с настройками в cloud_secrets.local.json. Этот файл и session_string.txt
никогда не загружаются в git (см. .gitignore).

Запуск: 0_cloud_login.bat из родительской папки либо
        python make_session.py
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

from telethon import TelegramClient
from telethon.sessions import StringSession

HERE = Path(__file__).resolve().parent
SECRETS_FILE = HERE / "cloud_secrets.local.json"
SESSION_TEXT_FILE = HERE / "session_string.txt"
PARENT_CONFIG = HERE.parent / "config.json"


def ask(prompt: str, default: str = "") -> str:
    try:
        value = input(prompt).strip()
    except (EOFError, KeyboardInterrupt):
        value = ""
    return value or default


def load_existing() -> dict:
    if SECRETS_FILE.exists():
        try:
            return json.loads(SECRETS_FILE.read_text(encoding="utf-8"))
        except Exception:
            return {}
    if PARENT_CONFIG.exists():
        try:
            cfg = json.loads(PARENT_CONFIG.read_text(encoding="utf-8"))
            tg = cfg.get("telegram", {})
            return {
                "api_id": tg.get("api_id") or "",
                "api_hash": tg.get("api_hash") or "",
                "target": cfg.get("target", ""),
                "sources": cfg.get("sources", []),
            }
        except Exception:
            return {}
    return {}


async def main() -> int:
    data = load_existing()

    print("=" * 64)
    print("Облачный сборщик: вход в Telegram")
    print("API-ключи бесплатны: https://my.telegram.org -> API development tools")
    print("=" * 64)

    api_id = str(data.get("api_id") or "").strip()
    if not api_id or api_id == "0":
        while True:
            api_id = ask("API ID (число): ")
            if api_id.isdigit():
                break
            print("API ID должен быть числом.")
    api_hash = str(data.get("api_hash") or "").strip()
    if not api_hash:
        api_hash = ask("API hash: ")

    phone = ask("Телефон в формате +996... (можно пусто, Telegram спросит): ")

    client = TelegramClient(StringSession(), int(api_id), api_hash, flood_sleep_threshold=300)
    print("\nПодключаюсь... Введите код из Telegram и пароль 2FA, если попросит.")
    await client.start(phone=phone or None)
    me = await client.get_me()
    session_string = client.session.save()
    await client.disconnect()

    print("-" * 64)
    print(f"Вход выполнен: {me.first_name or ''} @{me.username or ''} (id={me.id})")
    print("-" * 64)

    target = str(data.get("target") or "").strip()
    if not target:
        target = ask("Ссылка на ВАШ канал с @jumush_media_bot (target): ")

    sources = list(data.get("sources") or [])
    sources = [str(s).strip() for s in sources if str(s).strip()]
    if not sources:
        print("Вставьте ссылки на ЧУЖИЕ каналы/группы по одной; пустой Enter — конец.")
        while True:
            ref = ask(f"Источник #{len(sources) + 1} (Enter — завершить): ")
            if not ref:
                break
            sources.append(ref)

    require_keyword = data.get("require_keyword", True)
    answer = ask("Пересылать только посты, похожие на вакансии? [Y/n]: ", "Y")
    require_keyword = not answer.lower().startswith("n")

    payload = {
        "api_id": int(api_id),
        "api_hash": api_hash,
        "session": session_string,
        "target": target,
        "sources": sources,
        "require_keyword": require_keyword,
    }
    SECRETS_FILE.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    SESSION_TEXT_FILE.write_text(session_string, encoding="utf-8")

    print("\nГотово. Секреты сохранены ЛОКАЛЬНО (не в git):")
    print(" ", SECRETS_FILE)
    print(" ", SESSION_TEXT_FILE)
    print("\nДальше: запустите 6_deploy_secrets.bat — он сам зашифрованно")
    print("запишет секреты в GitHub Actions. Этот файл можно удалить после деплоя.")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(asyncio.run(main()))
    except KeyboardInterrupt:
        print("\nОтменено.")
        raise SystemExit(130)
