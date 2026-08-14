

import os
import time
import sqlite3
import logging
import threading
from datetime import datetime, timedelta

import requests
from flask import Flask, request, jsonify, send_from_directory
from flask_cors import CORS

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("algoritm-plus")

app = Flask(__name__, static_folder="..", static_url_path="")
CORS(app)


@app.after_request
def allow_iframe_embedding(response):
    """
    По умолчанию некоторые браузеры блокируют встраивание чужих сайтов
    в iframe. Эта строка явно разрешает встраивание виджета в приложение
    заказчика.
    """
    response.headers['Content-Security-Policy'] = "frame-ancestors *"
    return response


FNS_URL = "https://statusnpd.nalog.ru/api/v1/tracker/taxpayer_status"

_lock = threading.Lock()
_last_request_time = None
MIN_INTERVAL_SECONDS = 30

_cache = {}
CACHE_TTL_MINUTES = 10

DB_PATH = os.path.join(os.path.dirname(__file__), "checks.db")


def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with get_db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS checks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                inn TEXT NOT NULL,
                check_date TEXT NOT NULL,
                is_verified INTEGER NOT NULL,
                message TEXT,
                checked_at TEXT NOT NULL
            )
        """)
    log.info("База данных готова: %s", DB_PATH)


def save_check(inn: str, check_date: str, is_verified: bool, message: str):
    with get_db() as conn:
        conn.execute(
            "INSERT INTO checks (inn, check_date, is_verified, message, checked_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (inn, check_date, int(is_verified), message, datetime.now().isoformat()),
        )


def get_recent_checks(limit: int = 50):
    with get_db() as conn:
        rows = conn.execute(
            "SELECT inn, check_date, is_verified, message, checked_at "
            "FROM checks ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(row) for row in rows]


def _cache_key(inn: str, request_date: str) -> str:
    return f"{inn}:{request_date}"


@app.route("/")
def serve_index():
    return send_from_directory(app.static_folder, "widget.html")


@app.route("/api/history", methods=["GET"])
def history():
    return jsonify(get_recent_checks())


@app.route("/api/check", methods=["POST"])
def check_status():
    global _last_request_time

    data = request.get_json(silent=True) or {}
    inn = str(data.get("inn", "")).strip()
    request_date = str(data.get("requestDate", "")).strip()

    if not inn or len(inn) not in (10, 12) or not inn.isdigit():
        return jsonify({"error": "ИНН должен содержать 10 или 12 цифр"}), 400
    if not request_date:
        return jsonify({"error": "Не указана дата проверки"}), 400

    key = _cache_key(inn, request_date)
    cached = _cache.get(key)
    if cached and cached["expires"] > datetime.now():
        log.info("Ответ из кэша: ИНН %s", inn)
        return jsonify(cached["data"])

    with _lock:
        now = time.time()
        if _last_request_time is not None:
            elapsed = now - _last_request_time
            if elapsed < MIN_INTERVAL_SECONDS:
                wait = round(MIN_INTERVAL_SECONDS - elapsed)
                return jsonify({
                    "error": f"Превышен лимит запросов к ФНС. Подождите {wait} сек. и попробуйте снова."
                }), 429
        _last_request_time = now

    try:
        fns_response = requests.post(
            FNS_URL,
            json={"inn": inn, "requestDate": request_date},
            timeout=60,
            headers={
                "Content-Type": "application/json",
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            },
        )
        log.info("ФНС ответила %s для ИНН %s", fns_response.status_code, inn)

        if fns_response.status_code == 422:
            return jsonify({
                "error": "ФНС считает этот ИНН некорректным (не проходит проверку). Проверьте правильность номера."
            }), 400

        fns_response.raise_for_status()
        result = fns_response.json()

        _cache[key] = {
            "data": result,
            "expires": datetime.now() + timedelta(minutes=CACHE_TTL_MINUTES),
        }

        save_check(
            inn=inn,
            check_date=request_date,
            is_verified=bool(result.get("status")),
            message=result.get("message", ""),
        )

        return jsonify(result)

    except requests.exceptions.Timeout:
        log.warning("Таймаут при обращении к ФНС (ИНН %s)", inn)
        return jsonify({"error": "ФНС не ответила вовремя. Попробуйте ещё раз."}), 504
    except requests.exceptions.RequestException as e:
        log.error("Ошибка обращения к ФНС (ИНН %s): %s", inn, e)
        return jsonify({"error": "Сервис ФНС временно недоступен. Попробуйте позже."}), 502


init_db()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=True)