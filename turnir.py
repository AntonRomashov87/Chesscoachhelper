"""Створює арени на Lichess (середа, субота) і розсилає посилання.

Посилання йде в Telegram-групу та приватним повідомленням усій команді Lichess.
Звіт про успіх чи помилку отримує тренер у Telegram.
"""
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from zoneinfo import ZoneInfo

# ===== НАЛАШТУВАННЯ =====
TZ = ZoneInfo("Europe/Kyiv")
RATED = True
TEAM_ONLY = False  # True = грати можуть тільки учасники вашої команди

# День тижня: 0 = понеділок, 2 = середа, 5 = субота
# назва (латиницею, до 30 символів), старт, хвилини, секунди, тривалість
TOURNAMENTS = {
    2: [{"name": "Debut Blitz 3 2", "start": "20:00", "time": 3, "inc": 2, "minutes": 45}],
    5: [{"name": "Debut Blitz 5 3", "start": "18:00", "time": 5, "inc": 3, "minutes": 50}],
}
# ========================


def env(name):
    return os.environ.get(name, "").strip()


def call(url, data=None, headers=None):
    """HTTP-запит. Помилки перетворює на RuntimeError без секретів у тексті."""
    if isinstance(data, dict):
        data = urllib.parse.urlencode(data).encode()
    req = urllib.request.Request(
        url, data=data, headers={"Accept": "application/json", **(headers or {})}
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")[:300]
        raise RuntimeError(f"помилка {e.code}: {body}") from None
    except (urllib.error.URLError, TimeoutError) as e:
        raise RuntimeError(f"немає зв'язку: {getattr(e, 'reason', e)}") from None


def lichess(path, data):
    return call(
        "https://lichess.org" + path,
        data,
        {"Authorization": "Bearer " + env("LICHESS_TOKEN")},
    )


def telegram(chat_id, text):
    token = env("TELEGRAM_BOT_TOKEN")
    if not token:
        raise RuntimeError("немає секрету TELEGRAM_BOT_TOKEN")
    call(
        f"https://api.telegram.org/bot{token}/sendMessage",
        {"chat_id": chat_id, "text": text},
    )


def create(t, start):
    data = {
        "name": t["name"],
        "clockTime": t["time"],
        "clockIncrement": t["inc"],
        "minutes": t["minutes"],
        "startDate": int(start.timestamp() * 1000),
        "rated": "true" if RATED else "false",
    }
    if TEAM_ONLY and env("LICHESS_TEAM_ID"):
        data["conditions.teamMember.teamId"] = env("LICHESS_TEAM_ID")
    return "https://lichess.org/tournament/" + lichess("/api/tournament", data)["id"]


def report(lines):
    """Звіт у лог і особисто тренеру."""
    text = "\n".join(lines)
    print(text)
    if env("TELEGRAM_ADMIN_ID"):
        try:
            telegram(env("TELEGRAM_ADMIN_ID"), text)
        except RuntimeError as e:
            print(f"Звіт тренеру не надіслано: {e}")
            return False
    return True


def check():
    """Перевірка налаштувань: турніри не створює, учням нічого не шле."""
    lines, ok = ["🔧 Перевірка бота турнірів"], True
    token = env("LICHESS_TOKEN")
    try:
        if not token:
            raise RuntimeError("немає секрету LICHESS_TOKEN")
        info = call("https://lichess.org/api/token/test", token.encode(),
                    {"Content-Type": "text/plain"}).get(token)
        if not info:
            raise RuntimeError("токен недійсний")
        scopes = (info.get("scopes") or "").split(",")
        lines.append(f"✅ Lichess: акаунт {info.get('userId')}")
        for scope in ("tournament:write", "team:lead"):
            good = scope in scopes
            ok = ok and good
            lines.append(f"{'✅' if good else '❌'} право {scope}")
    except RuntimeError as e:
        ok = False
        lines.append(f"❌ Lichess: {e}")

    for name in ("LICHESS_TEAM_ID", "TELEGRAM_ADMIN_ID"):
        ok = ok and bool(env(name))
        lines.append(f"{'✅' if env(name) else '❌'} {name}")

    try:
        if not env("TELEGRAM_CHAT_ID"):
            raise RuntimeError("немає секрету TELEGRAM_CHAT_ID")
        chat = call(
            f"https://api.telegram.org/bot{env('TELEGRAM_BOT_TOKEN')}/getChat",
            {"chat_id": env("TELEGRAM_CHAT_ID")},
        )["result"]
        lines.append(f"✅ Telegram-група: {chat.get('title', 'знайдено')}")
    except RuntimeError as e:
        ok = False
        lines.append(f"❌ Telegram-група: {e}")

    return report(lines) and ok


def publish(now):
    todays = TOURNAMENTS.get(now.weekday())
    if not todays:
        print("Сьогодні не день турнірів.")
        return True
    lines, ok = [], True
    for t in todays:
        h, m = map(int, t["start"].split(":"))
        start = now.replace(hour=h, minute=m, second=0, microsecond=0)
        if start <= now:
            ok = False
            lines.append(f"❌ {t['name']}: час старту вже минув")
            continue
        try:
            link = create(t, start)
        except RuntimeError as e:
            ok = False
            lines.append(f"❌ {t['name']} не створено: {e}")
            continue
        lines.append(f"✅ Створено {t['name']}: {link}")
        text = (
            f"♟ Сьогодні турнір на Lichess!\n"
            f"Контроль: {t['time']}+{t['inc']}\n"
            f"Початок: {t['start']} (за Києвом), триває {t['minutes']} хв\n"
            f"{link}"
        )
        # Кожен канал окремо: збій одного не зупиняє інший
        try:
            if not env("TELEGRAM_CHAT_ID"):
                raise RuntimeError("немає секрету TELEGRAM_CHAT_ID")
            telegram(env("TELEGRAM_CHAT_ID"), text)
            lines.append("✅ Надіслано в Telegram-групу")
        except RuntimeError as e:
            ok = False
            lines.append(f"❌ Telegram-група: {e}")
        try:
            team = env("LICHESS_TEAM_ID")
            if not team:
                raise RuntimeError("немає секрету LICHESS_TEAM_ID")
            lichess(f"/team/{urllib.parse.quote(team, safe='')}/pm-all", {"message": text})
            lines.append("✅ Надіслано команді на Lichess")
        except RuntimeError as e:
            ok = False
            lines.append(f"❌ Команда Lichess: {e}")
    return report(lines) and ok


if __name__ == "__main__":
    good = check() if "--check" in sys.argv else publish(datetime.now(TZ))
    sys.exit(0 if good else 1)
