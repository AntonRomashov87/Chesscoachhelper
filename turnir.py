"""Створює арени на Lichess у середу та суботу."""
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from zoneinfo import ZoneInfo

# ===== НАЛАШТУВАННЯ =====
TZ = ZoneInfo("Europe/Kyiv")
TEAM_ID = ""       # ID команди (кінець її адреси). Порожньо = турнір для всіх
RATED = True

# День тижня: 0 = понеділок, 2 = середа, 5 = субота
# назва (латиницею, до 30 символів), старт, хвилини, секунди, тривалість
TOURNAMENTS = {
    2: [{"name": "Debut Blitz 3 2", "start": "20:00", "time": 3, "inc": 2, "minutes": 45}],
    5: [{"name": "Debut Blitz 5 3", "start": "18:00", "time": 5, "inc": 3, "minutes": 50}],
}
# ========================


def create(t, start, token):
    data = {
        "name": t["name"],
        "clockTime": t["time"],
        "clockIncrement": t["inc"],
        "minutes": t["minutes"],
        "startDate": int(start.timestamp() * 1000),
        "rated": "true" if RATED else "false",
    }
    if TEAM_ID:
        data["conditions.teamMember.teamId"] = TEAM_ID
    req = urllib.request.Request(
        "https://lichess.org/api/tournament",
        data=urllib.parse.urlencode(data).encode(),
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        import json
        return "https://lichess.org/tournament/" + json.load(r)["id"]


def main():
    test = "--test" in sys.argv
    now = datetime.now(TZ)
    if not test and now.weekday() not in TOURNAMENTS:
        print("Сьогодні не день турнірів.")
        return
    token = os.environ.get("LICHESS_TOKEN", "")
    if not test and not token:
        sys.exit("Немає змінної LICHESS_TOKEN")

    failed = False
    if test:
        todays = [t for day in TOURNAMENTS.values() for t in day]
    else:
        todays = TOURNAMENTS[now.weekday()]
    for t in todays:
        h, m = map(int, t["start"].split(":"))
        start = now.replace(hour=h, minute=m, second=0, microsecond=0)
        if test:
            print(f"ТЕСТ: {t['name']} о {t['start']}, {t['minutes']} хв")
            continue
        if start <= now:
            print(f"{t['name']}: час старту вже минув, пропускаю")
            continue
        try:
            print(f"{t['name']}: {create(t, start, token)}")
        except urllib.error.HTTPError as e:
            failed = True
            print(f"{t['name']}: помилка {e.code} {e.read().decode(errors='replace')}")
        except urllib.error.URLError as e:
            failed = True
            print(f"{t['name']}: немає зв'язку ({e.reason})")
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
