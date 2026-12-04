"""Щоденна шахова розсилка в Telegram: подія дня (якщо є) і задача дня з puzzles.json."""
import datetime as dt, html, io, json, os, sys
from pathlib import Path
from urllib.parse import quote, urlencode
from zoneinfo import ZoneInfo
import chess, requests

HEAD = {"User-Agent": "ChessDayBot/1.0 (Smart Chess System)"}
MONTHS = "січня лютого березня квітня травня червня липня серпня вересня жовтня листопада грудня".split()

def get(url, **params):
    r = requests.get(url, params=params, headers=HEAD, timeout=60)
    r.raise_for_status()
    return r.json()

def tg(method, **data):
    url = f"https://api.telegram.org/bot{os.environ['TELEGRAM_TOKEN']}/{method}"
    r = requests.post(url, data={"chat_id": os.environ["TELEGRAM_CHAT_ID"], "parse_mode": "HTML", **data}, timeout=60)
    if not r.ok:  # не друкуємо URL, щоб токен не потрапив у лог
        raise RuntimeError(f"Telegram {method}: {r.json().get('description')}")

def event(day):
    """Подія дня: іменинник із events.json і/або історична подія з history.json."""
    key = day.strftime("%m-%d")
    parts = []
    for name, mark in (("events.json", "🎂"), ("history.json", "📜")):
        text = json.loads(Path(__file__).with_name(name).read_text(encoding="utf-8")).get(key)
        if text:
            parts.append(html.escape(text if text.startswith(mark) else f"{mark} {text}"))
    if not parts:
        return False
    msg = f"♟️ <b>Цей день у шахах: {day.day} {MONTHS[day.month-1]}</b>\n\n" + "\n\n".join(parts)
    if os.environ.get("DRY_RUN"):
        print(msg)
    else:
        tg("sendMessage", text=msg)
    return True

def puzzle_of(day):
    """Задача дня з puzzles.json: номер = день року (за високосним 2024, щоб було 366)."""
    items = json.loads(Path(__file__).with_name("puzzles.json").read_text(encoding="utf-8"))
    doy = (dt.date(2024, day.month, day.day) - dt.date(2024, 1, 1)).days
    return doy + 1, items[doy % len(items)]

def puzzle(day):
    num, q = puzzle_of(day)
    board = chess.Board(q["fen"])
    white = board.turn == chess.WHITE
    title = html.escape(q["game"]) + (f", {html.escape(q['place'])}" if q["place"] else "")
    text = (f"🧩 <b>Задача дня №{num}</b>\n{title}\n\n"
            f"Хід {'білих' if white else 'чорних'}. {html.escape(q['task'])}\n\n"
            f"Розв'язок: <tg-spoiler>{html.escape(q['line'][:700])}</tg-spoiler>")
    if os.environ.get("DRY_RUN"):
        print(text); return
    params = {"fen": q["fen"], "color": "white" if white else "black"}
    try:
        img = requests.get("https://lichess1.org/export/fen.gif?" + urlencode(params), headers=HEAD, timeout=60)
        img.raise_for_status()
    except Exception:  # без картинки надсилаємо текстом із FEN
        tg("sendMessage", text=text + f"\n\nFEN: <code>{q['fen']}</code>")
        return
    url = f"https://api.telegram.org/bot{os.environ['TELEGRAM_TOKEN']}/sendPhoto"
    r = requests.post(url, data={"chat_id": os.environ["TELEGRAM_CHAT_ID"], "caption": text, "parse_mode": "HTML"},
                      files={"photo": ("puzzle.gif", io.BytesIO(img.content), "image/gif")}, timeout=60)
    if not r.ok:
        raise RuntimeError(f"Telegram: {r.json().get('description')}")

def main():
    day = dt.datetime.now(ZoneInfo("Europe/Kyiv")).date()
    try:
        if event(day):
            print("Надіслано подію")
        puzzle(day)
        print("Надіслано задачу")
    except Exception as e:
        msg = str(e).replace(os.environ.get("TELEGRAM_TOKEN") or "\0", "***")
        print("ПОМИЛКА", type(e).__name__, msg)
        sys.exit(1)

if __name__ == "__main__":
    main()
