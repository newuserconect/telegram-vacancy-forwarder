"""Зашифрованно записывает локальные секреты в GitHub Actions.

Читает cloud_secrets.local.json (его создал make_session.py), берёт
сохранённый GitHub-токен из git credential manager и загружает секреты
в репозиторий через GitHub API с шифрованием NaCl (как требует GitHub).

Значения секретов в консоль не печатаются.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

HERE = Path(__file__).resolve().parent
SECRETS_FILE = HERE / "cloud_secrets.local.json"
DEFAULT_REPO = "newuserconect/telegram-vacancy-forwarder"

SECRET_NAMES = (
    "TG_API_ID",
    "TG_API_HASH",
    "TG_SESSION",
    "TG_TARGET",
    "TG_SOURCES",
    "TG_REQUIRE_KEYWORD",
)


def get_github_token() -> str:
    try:
        result = subprocess.run(
            ["git", "credential", "fill"],
            input="protocol=https\nhost=github.com\n\n",
            capture_output=True,
            text=True,
            timeout=30,
        )
        for line in result.stdout.splitlines():
            if line.startswith("password="):
                return line[len("password="):].strip()
    except Exception as exc:
        print("Не удалось получить токен из git credential:", exc)
    return ""


def detect_repo() -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(HERE), "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        url = result.stdout.strip()
        if url:
            slug = url.rstrip("/").split("github.com/", 1)[-1]
            if slug.endswith(".git"):
                slug = slug[:-4]
            if "/" in slug:
                return slug
    except Exception:
        pass
    return DEFAULT_REPO


def main() -> int:
    if not SECRETS_FILE.exists():
        print("Файл cloud_secrets.local.json не найден. Сначала запустите 0_cloud_login.bat.")
        return 2

    data = json.loads(SECRETS_FILE.read_text(encoding="utf-8"))
    required = ("api_id", "api_hash", "session", "target", "sources")
    missing = [key for key in required if not data.get(key)]
    if missing:
        print("В cloud_secrets.local.json не заполнены:", ", ".join(missing))
        return 2

    try:
        from nacl import encoding, public
    except ImportError:
        print("Нужен пакет pynacl. Установите его в окружение сборщика:")
        print(r'  C:\Users\micro\TelegramVacancyForwarder\.venv\Scripts\python.exe -m pip install pynacl')
        return 3

    token = get_github_token()
    if not token:
        print("GitHub-токен не найден в git credential. Выполните git login / gh auth login.")
        return 4

    repo = detect_repo()
    print(f"Репозиторий: {repo}")

    import urllib.error
    import urllib.request

    api = "https://api.github.com"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "User-Agent": "telegram-forwarder-setup",
        "X-GitHub-Api-Version": "2022-11-28",
    }

    def request(method: str, path: str, body: dict | None = None) -> dict:
        payload = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(api + path, data=payload, headers=headers, method=method)
        if payload is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=40) as response:
                raw = response.read().decode("utf-8")
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:400]
            raise RuntimeError(f"GitHub API {method} {path} -> {exc.code}: {detail}") from exc

    key_info = request("GET", f"/repos/{repo}/actions/secrets/public-key")
    public_key = public.PublicKey(key_info["key"].encode("utf-8"), encoding.Base64Encoder())
    sealed_box = public.SealedBox(public_key)

    values = {
        "TG_API_ID": str(data["api_id"]),
        "TG_API_HASH": str(data["api_hash"]),
        "TG_SESSION": str(data["session"]),
        "TG_TARGET": str(data["target"]),
        "TG_SOURCES": json.dumps(list(data["sources"]), ensure_ascii=False),
        "TG_REQUIRE_KEYWORD": "true" if data.get("require_keyword", True) else "false",
    }

    for name in SECRET_NAMES:
        encrypted = sealed_box.encrypt(values[name].encode("utf-8"))
        request(
            "PUT",
            f"/repos/{repo}/actions/secrets/{name}",
            {"encrypted_value": encoding.Base64Encoder().encode(encrypted).decode("ascii"),
             "key_id": key_info["key_id"]},
        )
        print(f"  secret {name}: OK")

    print("\nВсе секреты записаны в GitHub Actions.")
    print("Дальше: GitHub -> репозиторий -> Actions -> 'telegram-forwarder' -> Run workflow.")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print("Ошибка деплоя секретов:", exc)
        raise SystemExit(1)
