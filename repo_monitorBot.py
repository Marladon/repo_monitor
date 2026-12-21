"""
repo_monitorBot.py — Telegram-бот с кнопкой запуска проверки.

Проверка та же, что в repo_monitor.py (monitor_core.run_check): тот же отчёт,
те же исключения, last_check.txt и reports/. Отчёт присылается текстом по частям.
"""

import json
import time
import urllib.error
import urllib.request

import monitor_core as core

TG_TOKEN = core.env("TG_TOKEN")
TG_USER_ID = int(core.env("TG_USER_ID"))
TG_LIMIT = 3900  # лимит Telegram — 4096 символов на сообщение


# ── Telegram API ──────────────────────────────────────────

def tg_call(method, payload, timeout=15):
    url = "https://api.telegram.org/bot%s/%s" % (TG_TOKEN, method)
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"),
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=core.SSL_CTX) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        print("TG error:", e.code, e.read().decode("utf-8", "replace")[:300])
        raise


def tg_send(text, keyboard=False):
    payload = {"chat_id": TG_USER_ID, "text": text}
    if keyboard:
        payload["reply_markup"] = {"inline_keyboard": [[
            {"text": "🔍 Запустить проверку", "callback_data": "run"}]]}
    tg_call("sendMessage", payload)


def tg_send_long(text):
    """Режет длинный отчёт по строкам на сообщения до TG_LIMIT символов."""
    chunk = []
    size = 0
    for line in text.split("\n"):
        if size + len(line) + 1 > TG_LIMIT and chunk:
            tg_send("\n".join(chunk))
            chunk, size = [], 0
        chunk.append(line[:TG_LIMIT])
        size += len(line) + 1
    if chunk:
        tg_send("\n".join(chunk))


def tg_get_updates(offset=None):
    payload = {"timeout": 30}
    if offset:
        payload["offset"] = offset
    return tg_call("getUpdates", payload, timeout=40)


# ── Проверка ──────────────────────────────────────────────

def run_check():
    tg_send("⏳ Запускаю проверку, это около минуты...")
    result = core.run_check()
    tg_send_long(result["text"])
    tg_send("✅ Проверка завершена", keyboard=True)


def main():
    print("Бот запущен. Ожидаю команды...")
    tg_send("👋 Бот запущен!\nНажми кнопку, чтобы запустить проверку репозиториев.", keyboard=True)

    offset = None
    while True:
        try:
            updates = tg_get_updates(offset)
            for update in updates.get("result", []):
                offset = update["update_id"] + 1

                if "message" in update:
                    msg = update["message"]
                    if msg.get("from", {}).get("id") != TG_USER_ID:
                        continue
                    if msg.get("text") == "/start":
                        tg_send("👋 Привет!\nНажми кнопку, чтобы запустить проверку.", keyboard=True)

                elif "callback_query" in update:
                    cb = update["callback_query"]
                    if cb.get("from", {}).get("id") != TG_USER_ID:
                        continue
                    if cb.get("data") == "run":
                        tg_call("answerCallbackQuery", {"callback_query_id": cb["id"]})
                        try:
                            run_check()
                        except Exception as e:  # noqa: B902 — сообщить в чат и ждать дальше
                            tg_send("❌ Ошибка во время проверки:\n%s" % e)

        except KeyboardInterrupt:
            print("Бот остановлен.")
            break
        except Exception as e:  # noqa: B902 — сетевые сбои polling
            print("Ошибка polling: %s" % e)
            time.sleep(5)


if __name__ == "__main__":
    main()
