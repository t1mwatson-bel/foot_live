import time
import json
import re
import requests
from datetime import datetime, timedelta

from config import *
from telegram_bot import send_telegram, edit_telegram, format_with_result
from stats_parser import *
from ruscore import fetch_ruscore_events, find_match, parse_score_for_match
import database as db
import goal_model as ml


# ============================================================
# ЖУРНАЛ РЕЗУЛЬТАТОВ
# ============================================================

def log_result_record(record):
    try:
        with open(RESULTS_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
    except Exception as e:
        print(f"⚠️ Не удалось записать {RESULTS_FILE}: {e}", flush=True)


# ============================================================
# ПОЛУЧЕНИЕ РЕЗУЛЬТАТОВ ИЗ 1XLITE
# ============================================================

def fetch_1xlite_live_games():
    """Получает текущую live-ленту для проверки сигналов."""
    url = f"{BASE_URL}/service-api/main-live-feed/v3/games1x2"

    params = {
        "cfView": 3,
        "count": 40,
        "fcountry": 1,
        "gr": 2336,
        "grMode": 4,
        "lng": "ru",
        "ref": 1,
    }

    try:
        response = requests.get(
            url,
            headers=HEADERS,
            params=params,
            timeout=15,
        )

        if response.status_code != 200:
            print(
                f"⚠️ 1xLite live: HTTP {response.status_code}",
                flush=True,
            )
            return None

        data = response.json()

        if isinstance(data, list):
            return [g for g in data if isinstance(g, dict)]

        if isinstance(data, dict):
            for field in (
                "Value", "value", "games", "Games", "events", "Events"
            ):
                value = data.get(field)
                if isinstance(value, list):
                    return [g for g in value if isinstance(g, dict)]

        print("⚠️ 1xLite live: неизвестный формат ответа", flush=True)
        return None

    except Exception as e:
        print(f"⚠️ Ошибка запроса live-ленты 1xLite: {e}", flush=True)
        return None


def fetch_1xlite_game_by_id(game_id):
    """Запрашивает конкретный матч по ID."""
    url = f"{BASE_URL}/service-api/LiveFeed/GetGameZip"

    params = {
        "id": str(game_id),
        "lng": "ru",
        "cfview": 0,
        "isSubGames": "true",
        "GroupEvents": "true",
        "allEventsGroupSubGames": "true",
        "countevents": 250,
        "partner": 36,
    }

    try:
        response = requests.get(
            url,
            headers=HEADERS,
            params=params,
            timeout=12,
        )

        if response.status_code != 200:
            print(
                f"⚠️ GetGameZip: HTTP {response.status_code}, ID={game_id}",
                flush=True,
            )
            return None

        data = response.json()

        if not isinstance(data, dict):
            print(
                f"⚠️ GetGameZip: ответ не является объектом, ID={game_id}",
                flush=True,
            )
            return None

        game = data.get("Value")

        if isinstance(game, dict):
            game["_requested_id"] = str(game_id)
            return game

        if any(k in data for k in ("SC", "scores", "id", "ID")):
            data["_requested_id"] = str(game_id)
            return data

        print(
            f"⚠️ GetGameZip не вернул данные матча, ID={game_id}",
            flush=True,
        )
        return None

    except Exception as e:
        print(f"⚠️ Ошибка GetGameZip для ID={game_id}: {e}", flush=True)
        return None


def find_1xlite_game(games, game_id):
    """Ищет матч по точному ID."""
    if not games:
        return None

    target = str(game_id)

    for game in games:
        if not isinstance(game, dict):
            continue

        candidates = (
            game.get("id"),
            game.get("ID"),
            game.get("I"),
            game.get("_requested_id"),
        )

        if any(
            value is not None and str(value) == target
            for value in candidates
        ):
            return game

    return None


def _parse_score_value(value):
    """Разбирает счёт из строки или словаря."""
    if isinstance(value, str):
        match = re.search(
            r"^\s*(\d+)\s*[-:]\s*(\d+)\s*$",
            value,
        )
        if match:
            return int(match.group(1)), int(match.group(2))

    if isinstance(value, dict):
        home = value.get("home", value.get("s1", value.get("S1")))
        away = value.get("away", value.get("s2", value.get("S2")))

        try:
            if home is not None and away is not None:
                return int(home), int(away)
        except (TypeError, ValueError):
            pass

    return None, None


def parse_1xlite_score(game):
    """Разбирает счёт из известных вариантов ответа 1xLite."""
    if not isinstance(game, dict):
        return None, None

    scores = game.get("scores") or {}

    if isinstance(scores, dict):
        for key in ("fullScore", "score", "currentScore", "result"):
            s1, s2 = _parse_score_value(scores.get(key))
            if s1 is not None and s2 is not None:
                return s1, s2

        s1, s2 = _parse_score_value(scores)
        if s1 is not None and s2 is not None:
            return s1, s2

    sc = game.get("SC") or {}

    if isinstance(sc, dict):
        fs = sc.get("FS") or {}

        if isinstance(fs, dict):
            try:
                s1 = fs.get("S1")
                s2 = fs.get("S2")

                if s1 is not None and s2 is not None:
                    return int(s1), int(s2)
            except (TypeError, ValueError):
                pass

        for key in ("FS", "S", "score", "Score"):
            s1, s2 = _parse_score_value(sc.get(key))
            if s1 is not None and s2 is not None:
                return s1, s2

    for key in ("fullScore", "score", "Score", "result"):
        s1, s2 = _parse_score_value(game.get(key))
        if s1 is not None and s2 is not None:
            return s1, s2

    return None, None


# ============================================================
# ПРОВЕРКА ЗАВЕРШЕНИЯ МАТЧА
# ============================================================

def _collect_status_text(value):
    """Собирает текстовые статусы из вложенных объектов."""
    parts = []

    if isinstance(value, dict):
        for key, nested in value.items():
            if str(key).lower() in {
                "fs", "score", "scores", "s1", "s2", "value"
            }:
                if str(key).lower() in {"s1", "s2"}:
                    continue

            if isinstance(nested, (dict, list)):
                parts.extend(_collect_status_text(nested))
            elif nested is not None and isinstance(nested, str):
                parts.append(nested)

    elif isinstance(value, list):
        for nested in value:
            parts.extend(_collect_status_text(nested))

    return parts


def is_finished_status(status):
    """Распознаёт явные текстовые признаки завершения матча."""
    if isinstance(status, dict):
        text = " ".join(_collect_status_text(status))
    else:
        text = str(status or "")

    text = text.lower().replace("ё", "е")
    text = " ".join(
        text.replace("_", " ").replace("-", " ").split()
    )

    finished_values = {
        "finished", "ended", "ft", "final", "complete", "completed",
        "full time", "match finished", "match ended",
        "завершен", "завершена", "матч завершен",
        "окончен", "окончена", "закончен", "закончена",
        "матч окончен", "матч закончен", "игра завершена",
        "завершение матча",
    }

    if text in finished_values:
        return True

    prefixes = (
        "finished ", "ended ", "completed ", "full time ",
        "match finished ", "match ended ", "завершен ",
        "завершена ", "матч завершен ", "окончен ",
        "окончена ", "закончен ", "закончена ",
    )

    return text.startswith(prefixes)


def is_1xlite_finished(game):
    """Проверяет завершение по текстовым статусам и явным флагам."""
    if not isinstance(game, dict):
        return False

    scores = game.get("scores") or {}
    sc = game.get("SC") or {}

    status_values = [
        game.get("status"),
        game.get("statusName"),
        game.get("statusText"),
        game.get("statusLine"),
        game.get("statusLineStr"),
        game.get("periodName"),
        game.get("currentPeriodName"),
    ]

    if isinstance(scores, dict):
        status_values.extend([
            scores.get("status"),
            scores.get("statusName"),
            scores.get("statusText"),
            scores.get("statusLine"),
            scores.get("statusLineStr"),
            scores.get("currentPeriodName"),
        ])

    if isinstance(sc, dict):
        status_values.extend([
            sc.get("status"),
            sc.get("statusName"),
            sc.get("statusText"),
            sc.get("periodName"),
            sc.get("currentPeriodName"),
        ])

    for value in status_values:
        if value is not None and is_finished_status(value):
            return True

    for container in (game, scores, sc):
        if not isinstance(container, dict):
            continue

        for field in ("isFinished", "finished", "isEnded", "ended"):
            value = container.get(field)

            if value is True or value == 1:
                return True

            if isinstance(value, str):
                if value.strip().lower() in (
                    "true", "yes", "finished", "ended"
                ):
                    return True

    return False


def get_ruscore_status(event):
    """Извлекает статус Ruscore из разных вариантов структуры."""
    if not isinstance(event, dict):
        return ""

    parts = []

    for key in (
        "status", "statusName", "statusText", "state",
        "period", "periodName", "matchStatus",
    ):
        value = event.get(key)

        if isinstance(value, dict):
            for subkey in ("label", "name", "text", "value", "short"):
                nested = value.get(subkey)
                if isinstance(nested, str):
                    parts.append(nested)
        elif isinstance(value, str):
            parts.append(value)

    return " ".join(parts)


# ============================================================
# ВОССТАНОВЛЕНИЕ ПРОВЕРОК ПОСЛЕ ПЕРЕЗАПУСКА
# ============================================================

def restore_pending_checks():
    """Восстанавливает ожидающие сигналы из основной БД."""
    restored = {}
    now = int(time.time())

    try:
        rows = db.get_pending_live_signals()
    except Exception as e:
        print(f"❌ Не удалось загрузить проверки из БД: {e}", flush=True)
        return restored

    for row in rows:
        key = str(row.get("game_id") or "").strip()

        if not key:
            continue

        match_name = str(row.get("match_name") or "").strip()
        team1 = str(row.get("team1") or "").strip()
        team2 = str(row.get("team2") or "").strip()

        if not team1 or not team2:
            for separator in (" — ", " – ", " - ", " vs ", " VS "):
                if separator in match_name:
                    parts = match_name.split(separator, 1)

                    if len(parts) == 2:
                        team1 = team1 or parts[0].strip()
                        team2 = team2 or parts[1].strip()
                        break

        old_s1 = row.get("old_s1")
        old_s2 = row.get("old_s2")

        if old_s1 is None or old_s2 is None:
            raw_score = str(row.get("score") or "").strip()
            match = re.search(
                r"^\s*(\d+)\s*[-:]\s*(\d+)\s*$",
                raw_score,
            )

            if match:
                old_s1 = int(match.group(1))
                old_s2 = int(match.group(2))

        if old_s1 is None or old_s2 is None:
            print(
                f"⚠️ Сигнал {key}: исходный счёт отсутствует; "
                "автоматическая проверка невозможна",
                flush=True,
            )
            continue

        try:
            old_s1 = int(old_s1)
            old_s2 = int(old_s2)
        except (TypeError, ValueError):
            print(f"⚠️ Сигнал {key}: некорректный исходный счёт", flush=True)
            continue

        sent_at = int(row.get("sent_at") or now)
        signal_ts = int(row.get("signal_ts") or sent_at)

        date_str = row.get("date_str")

        if not date_str:
            date_str = datetime.fromtimestamp(
                signal_ts,
                MOSCOW_TZ,
            ).strftime("%Y-%m-%d")

        message_id = row.get("message_id")

        try:
            message_id = int(message_id) if message_id else None
        except (TypeError, ValueError):
            message_id = None

        try:
            attempts = int(row.get("attempts") or 0)
        except (TypeError, ValueError):
            attempts = 0

        try:
            check_after = int(row.get("check_after") or now)
        except (TypeError, ValueError):
            check_after = now

        info = {
            "team1": team1,
            "team2": team2,
            "match": match_name or (
                f"{team1} — {team2}"
                if team1 and team2
                else f"Матч {key}"
            ),
            "date_str": date_str,
            "old_s1": old_s1,
            "old_s2": old_s2,
            "minute": int(row.get("minute") or 0),
            "signal_ts": signal_ts,
            "message_id": message_id,
            "base_text": row.get("base_text") or "",
            "strategy": row.get("strategy") or "не указана",
            "prediction_type": row.get("prediction_type") or "goal",
            "odd": row.get("odds"),
            "check_after": min(check_after, now),
            "attempts": attempts,
        }

        restored[key] = info

        try:
            persist_check(key, info)
        except Exception as e:
            print(
                f"⚠️ Не удалось обновить данные сигнала {key}: {e}",
                flush=True,
            )

        if not team1 or not team2:
            print(
                f"⚠️ Сигнал {key}: не хватает названий команд "
                "для поиска в Ruscore",
                flush=True,
            )

    print(
        f"♻️ Восстановлено ожидающих проверок: {len(restored)}",
        flush=True,
    )

    return restored


def persist_check(game_id, info):
    try:
        return db.update_live_signal_check(
            str(game_id),
            {
                "team1": info.get("team1"),
                "team2": info.get("team2"),
                "old_s1": info.get("old_s1"),
                "old_s2": info.get("old_s2"),
                "date_str": info.get("date_str"),
                "signal_ts": info.get("signal_ts"),
                "message_id": info.get("message_id"),
                "base_text": info.get("base_text"),
                "check_after": info.get("check_after"),
                "attempts": info.get("attempts", 0),
            },
        )
    except Exception as e:
        print(
            f"❌ Не удалось сохранить проверку {game_id}: {e}",
            flush=True,
        )
        return False


def _schedule_retry(key, info, now, delay=None):
    """Планирует следующую попытку проверки результата."""
    try:
        info["attempts"] = int(info.get("attempts", 0)) + 1
    except (TypeError, ValueError):
        info["attempts"] = 1

    if delay is None:
        delay = CHECK_REPEAT_AFTER

    if info["attempts"] >= CHECK_MAX_ATTEMPTS:
        delay = max(int(delay), 3600)

    info["check_after"] = now + max(1, int(delay))
    persist_check(key, info)


# ============================================================
# РЕДАКТИРОВАНИЕ И ПОВТОРНОЕ ОБНОВЛЕНИЕ TELEGRAM
# ============================================================

def _build_result_line(row):
    """Создаёт строку результата для завершённого сигнала из БД."""
    status = str(row.get("status") or "")
    final_score = str(row.get("final_score") or "—")

    old_s1 = row.get("old_s1")
    old_s2 = row.get("old_s2")
    minute = row.get("minute") or 0
    prediction_type = row.get("prediction_type") or "goal"

    if status == "WIN":
        signal_ts = int(
            row.get("signal_ts")
            or row.get("sent_at")
            or time.time()
        )
        result_ts = int(
            row.get("result_updated_at")
            or time.time()
        )
        elapsed = max(0, (result_ts - signal_ts) // 60)

        return (
            "✅ <b>ЗАШЛО</b>\n"
            f"📊 Было: {old_s1 if old_s1 is not None else 0}-"
            f"{old_s2 if old_s2 is not None else 0} "
            f"({minute}')\n"
            f"📊 Стало: {final_score}\n"
            f"⏱ ~{elapsed} мин\n"
            + (
                "ℹ️ После сигнала новых голов не было."
                if prediction_type == "no_goal"
                else "ℹ️ После сигнала был забит гол."
            )
        )

    reason = (
        "ℹ️ После сигнала был забит гол."
        if prediction_type == "no_goal"
        else "ℹ️ После сигнала новых голов не было."
    )
    return (
        "❌ <b>НЕ ЗАШЛО</b>\n"
        f"📊 Итог: {final_score}\n"
        + reason
    )


def _edit_completed_signal(game_id, row, result_text=None):
    """
    Пытается обновить сообщение Telegram.
    При успехе отмечает сообщение в БД; при ошибке планирует повтор.
    """
    message_id = row.get("message_id")
    base_text = row.get("base_text")

    if not message_id or not base_text:
        print(
            f"⚠️ Telegram: у сигнала {game_id} нет message_id "
            "или исходного текста. Повторить редактирование нельзя.",
            flush=True,
        )
        return False

    if not result_text:
        result_text = row.get("telegram_result_text")

    if not result_text:
        result_text = format_with_result(
            base_text,
            _build_result_line(row),
        )

        try:
            db.save_live_telegram_result(game_id, result_text)
        except Exception as e:
            print(
                f"⚠️ Не удалось сохранить текст результата {game_id}: {e}",
                flush=True,
            )

    try:
        edited = edit_telegram(
            message_id,
            result_text,
        )
    except Exception as e:
        print(
            f"❌ Ошибка редактирования Telegram для {game_id}: {e}",
            flush=True,
        )
        edited = False

    if edited:
        try:
            db.mark_live_telegram_updated(game_id)
        except Exception as e:
            print(
                f"⚠️ Сообщение {game_id} изменено, "
                f"но статус обновления не сохранён: {e}",
                flush=True,
            )
            try:
                db.schedule_live_telegram_retry(game_id, 60)
            except Exception:
                pass

        return True

    try:
        attempts = int(row.get("telegram_edit_attempts") or 0)
    except (TypeError, ValueError):
        attempts = 0

    # Увеличиваем интервал при многократных ошибках, чтобы
    # не отправлять запросы в Telegram слишком часто.
    retry_delay = min(60 * (2 ** min(attempts, 4)), 900)

    try:
        db.schedule_live_telegram_retry(
            game_id,
            delay=retry_delay,
        )
    except Exception as e:
        print(
            f"❌ Не удалось запланировать повтор Telegram {game_id}: {e}",
            flush=True,
        )

    print(
        f"🔁 Telegram: обновление сигнала {game_id} не удалось. "
        f"Повтор через {retry_delay} сек.",
        flush=True,
    )

    return False


def retry_pending_telegram_updates():
    """
    Повторно редактирует сообщения завершённых сигналов,
    если предыдущая попытка Telegram не удалась.
    Вызывать из основного цикла main.py.
    """
    try:
        rows = db.get_live_telegram_pending()
    except Exception as e:
        print(
            f"❌ Не удалось получить очередь обновлений Telegram: {e}",
            flush=True,
        )
        return

    if not rows:
        return

    print(
        f"🔁 Очередь Telegram: сообщений для обновления — {len(rows)}",
        flush=True,
    )

    for row in rows:
        game_id = str(row.get("game_id") or "").strip()

        if not game_id:
            continue

        try:
            result_text = row.get("telegram_result_text") or ""

            if not result_text:
                result_text = format_with_result(
                    row.get("base_text") or "",
                    _build_result_line(row),
                )

                db.save_live_telegram_result(
                    game_id,
                    result_text,
                )

            _edit_completed_signal(
                game_id,
                row,
                result_text=result_text,
            )

        except Exception as e:
            print(
                f"❌ Ошибка повторного обновления Telegram "
                f"для сигнала {game_id}: {e}",
                flush=True,
            )

            try:
                db.schedule_live_telegram_retry(
                    game_id,
                    delay=300,
                )
            except Exception as db_error:
                print(
                    f"❌ Не удалось запланировать повтор "
                    f"для {game_id}: {db_error}",
                    flush=True,
                )


# ============================================================
# ФИКСАЦИЯ РЕЗУЛЬТАТА
# ============================================================

def _finish_signal(key, info, won, score1, score2, now):
    """Сохраняет результат ставки в БД и обновляет сообщение Telegram."""
    final_score = f"{score1}-{score2}"
    prediction_type = info.get("prediction_type") or "goal"
    goal_occurred = (not won) if prediction_type == "no_goal" else bool(won)

    if won:
        elapsed = max(
            0,
            (now - int(info.get("signal_ts") or now)) // 60,
        )

        result_line = (
            "✅ <b>ЗАШЛО</b>\n"
            f"📊 Было: {info.get('old_s1', 0)}-"
            f"{info.get('old_s2', 0)} "
            f"({info.get('minute', 0)}')\n"
            f"📊 Стало: {final_score}\n"
            f"⏱ ~{elapsed} мин\n"
            + (
                "ℹ️ Новых голов не было."
                if prediction_type == "no_goal"
                else "ℹ️ После сигнала был забит гол."
            )
        )

        outcome = "hit" if goal_occurred else "miss"
        label = "ЗАШЛО"

    else:
        result_line = (
            "❌ <b>НЕ ЗАШЛО</b>\n"
            f"📊 Итог: {final_score}\n"
            + (
                "ℹ️ После сигнала был забит гол."
                if prediction_type == "no_goal"
                else "ℹ️ После сигнала новых голов не было."
            )
        )

        outcome = "hit" if goal_occurred else "miss"
        label = "НЕ ЗАШЛО"

    try:
        saved = db.update_live_result(
            str(key),
            bool(won),
            final_score=final_score,
        )
    except Exception as e:
        print(f"❌ Ошибка записи результата в БД: {e}", flush=True)
        saved = False

    if not saved:
        print(
            f"❌ База не подтвердила результат: "
            f"{info.get('match')} ({key}); повторим проверку",
            flush=True,
        )
        _schedule_retry(key, info, now)
        return False

    # После подтверждения исхода обновляем обучающую выборку.
    try:
        labeled = ml.sync_confirmed_results()

        if labeled:
            print(
                f"🧠 OLD ML: размечено новых результатов: {labeled}",
                flush=True,
            )
    except Exception as e:
        print(
            f"⚠️ OLD ML: ошибка синхронизации результатов: {e}",
            flush=True,
        )

    # Формируем и сохраняем готовый текст до попытки редактирования.
    # Если Telegram недоступен, текст останется в БД для повтора.
    result_text = format_with_result(
        info.get("base_text") or "",
        result_line,
    )

    try:
        db.save_live_telegram_result(str(key), result_text)
    except Exception as e:
        print(
            f"⚠️ Не удалось сохранить текст результата {key}: {e}",
            flush=True,
        )

    try:
        row = {
            "game_id": str(key),
            "status": "WIN" if won else "LOSE",
            "prediction_type": prediction_type,
            "final_score": final_score,
            "old_s1": info.get("old_s1", 0),
            "old_s2": info.get("old_s2", 0),
            "minute": info.get("minute", 0),
            "signal_ts": info.get("signal_ts"),
            "sent_at": info.get("signal_ts"),
            "result_updated_at": now,
            "message_id": info.get("message_id"),
            "base_text": info.get("base_text"),
            "telegram_result_text": result_text,
            "telegram_edit_attempts": 0,
        }

        if info.get("message_id") and info.get("base_text"):
            _edit_completed_signal(
                str(key),
                row,
                result_text=result_text,
            )
        else:
            print(
                f"ℹ️ Сигнал {key}: нет message_id или base_text; "
                "результат сохранён в базе, отредактировать сообщение нельзя",
                flush=True,
            )

    except Exception as e:
        print(
            f"⚠️ Результат сохранён, но обновление Telegram "
            f"не выполнено для {key}: {e}",
            flush=True,
        )

        try:
            db.schedule_live_telegram_retry(str(key), delay=60)
        except Exception:
            pass

    log_result_record({
        "record_type": "result",
        "game_id": str(key),
        "timestamp": now,
        "match": info.get("match"),
        "strategy": info.get("strategy"),
        "prediction_type": prediction_type,
        "odd": info.get("odd"),
        "outcome": outcome,
        "bet_outcome": "hit" if won else "miss",
        "final_score": final_score,
    })

    print(
        f"{'✅' if won else '❌'} {label}: "
        f"{info.get('match')} | итог {final_score}",
        flush=True,
    )

    return True


# ============================================================
# ВСПОМОГАТЕЛЬНАЯ ПРОВЕРКА СЧЁТА
# ============================================================

def _signal_won(info, has_new_goal):
    """Определяет исход ставки с учётом направления прогноза."""
    if (info.get("prediction_type") or "goal") == "no_goal":
        return not has_new_goal
    return has_new_goal


def _has_new_goal(score1, score2, old_s1, old_s2):
    """Проверяет, увеличился ли счёт хотя бы одной команды."""
    if score1 is None or score2 is None:
        return False

    try:
        return (
            int(score1) > int(old_s1)
            or int(score2) > int(old_s2)
        )
    except (TypeError, ValueError):
        return False


def _get_dates_to_check(info, now):
    """Возвращает дату сигнала и соседние даты."""
    dates = []
    primary_date = info.get("date_str")

    if primary_date:
        dates.append(str(primary_date))

    try:
        signal_ts = int(info.get("signal_ts") or now)
        signal_date = datetime.fromtimestamp(
            signal_ts,
            MOSCOW_TZ,
        ).date()

        for offset in (0, -1, 1):
            candidate = (
                signal_date + timedelta(days=offset)
            ).strftime("%Y-%m-%d")

            if candidate not in dates:
                dates.append(candidate)

    except Exception:
        pass

    if not dates:
        dates.append(
            datetime.now(MOSCOW_TZ).strftime("%Y-%m-%d")
        )

    return dates


# ============================================================
# ОСНОВНАЯ ПРОВЕРКА РЕЗУЛЬТАТОВ
# ============================================================

def check_pending_results(pending_checks):
    if not pending_checks:
        return

    now = int(time.time())
    due_keys = []

    for key, info in list(pending_checks.items()):
        try:
            check_after = int(info.get("check_after") or 0)
        except (TypeError, ValueError):
            check_after = 0

        if now >= check_after:
            due_keys.append(str(key))

    if not due_keys:
        return

    print(
        f"🔍 Проверка результатов: ожидают {len(due_keys)} матч(ей)",
        flush=True,
    )

    live_games = fetch_1xlite_live_games()

    for key in due_keys:
        info = pending_checks.get(key)

        if not info:
            continue

        match_name = info.get("match") or key

        try:
            old_s1 = int(info["old_s1"])
            old_s2 = int(info["old_s2"])
        except (KeyError, TypeError, ValueError):
            print(
                f"⚠️ {match_name}: нет корректного исходного счёта",
                flush=True,
            )
            _schedule_retry(key, info, now)
            continue

        score1 = score2 = None
        finished = False
        live_game = find_1xlite_game(live_games, key)

        # ----------------------------------------------------
        # 1. LIVE-ЛЕНТА 1XLITE
        # ----------------------------------------------------

        if live_game is not None:
            score1, score2 = parse_1xlite_score(live_game)
            finished = is_1xlite_finished(live_game)

            print(
                f"📡 1xLite live: {match_name} | "
                f"счёт={score1}-{score2} | "
                f"завершён={finished}",
                flush=True,
            )

            if _has_new_goal(score1, score2, old_s1, old_s2):
                if _finish_signal(
                    key, info, _signal_won(info, True), score1, score2, now
                ):
                    pending_checks.pop(key, None)
                continue

            if (
                score1 is not None
                and score2 is not None
                and finished
            ):
                if _finish_signal(
                    key, info, _signal_won(info, False), score1, score2, now
                ):
                    pending_checks.pop(key, None)
                continue

        # ----------------------------------------------------
        # 2. ОТДЕЛЬНЫЙ ЗАПРОС МАТЧА ПО ID
        # ----------------------------------------------------

        if (
            live_game is None
            or score1 is None
            or score2 is None
            or not finished
        ):
            print(
                f"🔎 GetGameZip: запрашиваем матч ID={key} "
                f"({match_name})",
                flush=True,
            )

            detailed_game = fetch_1xlite_game_by_id(key)

            if detailed_game is not None:
                detail_s1, detail_s2 = parse_1xlite_score(
                    detailed_game
                )
                detail_finished = is_1xlite_finished(
                    detailed_game
                )

                sc = detailed_game.get("SC") or {}
                raw_status = (
                    sc.get("I")
                    if isinstance(sc, dict)
                    else None
                )

                print(
                    f"📡 1xLite GetGameZip: {match_name} | "
                    f"счёт={detail_s1}-{detail_s2} | "
                    f"завершён={detail_finished} | "
                    f"SC.I={raw_status!r}",
                    flush=True,
                )

                if detail_s1 is not None and detail_s2 is not None:
                    score1, score2 = detail_s1, detail_s2
                    finished = detail_finished

                    if _has_new_goal(
                        score1, score2, old_s1, old_s2
                    ):
                        if _finish_signal(
                            key, info, _signal_won(info, True), score1, score2, now
                        ):
                            pending_checks.pop(key, None)
                        continue

                    if finished:
                        if _finish_signal(
                            key, info, _signal_won(info, False), score1, score2, now
                        ):
                            pending_checks.pop(key, None)
                        continue

        # ----------------------------------------------------
        # 3. RUSCORE — РЕЗЕРВНЫЙ ИСТОЧНИК
        # ----------------------------------------------------

        team1 = str(info.get("team1") or "").strip()
        team2 = str(info.get("team2") or "").strip()

        if team1 and team2:
            event = None
            event_date = None

            for date_str in _get_dates_to_check(info, now):
                try:
                    events = fetch_ruscore_events(date_str)
                except Exception as e:
                    print(
                        f"⚠️ Ошибка Ruscore ({date_str}): {e}",
                        flush=True,
                    )
                    continue

                if not events:
                    continue

                try:
                    candidate = find_match(events, team1, team2)
                except Exception as e:
                    print(
                        f"⚠️ Ошибка поиска Ruscore: {e}",
                        flush=True,
                    )
                    candidate = None

                if candidate:
                    event = candidate
                    event_date = date_str
                    break

            if event:
                try:
                    r_score1, r_score2 = parse_score_for_match(
                        event,
                        team1,
                        team2,
                    )
                except Exception as e:
                    print(
                        f"⚠️ Ошибка разбора счёта Ruscore: {e}",
                        flush=True,
                    )
                    r_score1 = r_score2 = None

                status_text = get_ruscore_status(event)
                r_finished = is_finished_status(status_text)

                print(
                    f"📋 Ruscore: {match_name} | "
                    f"дата={event_date} | "
                    f"счёт={r_score1}-{r_score2} | "
                    f"статус={status_text!r} | "
                    f"завершён={r_finished}",
                    flush=True,
                )

                try:
                    if r_score1 is not None and r_score2 is not None:
                        r_score1 = int(r_score1)
                        r_score2 = int(r_score2)
                except (TypeError, ValueError):
                    r_score1 = r_score2 = None

                if _has_new_goal(
                    r_score1, r_score2, old_s1, old_s2
                ):
                    if _finish_signal(
                        key, info, _signal_won(info, True), r_score1, r_score2, now
                    ):
                        pending_checks.pop(key, None)
                    continue

                if (
                    r_score1 is not None
                    and r_score2 is not None
                    and r_finished
                ):
                    if _finish_signal(
                        key, info, _signal_won(info, False), r_score1, r_score2, now
                    ):
                        pending_checks.pop(key, None)
                    continue

            else:
                print(
                    f"🔎 Матч не найден в Ruscore: {match_name}",
                    flush=True,
                )

        else:
            print(
                f"⚠️ {match_name}: нет названий обеих команд "
                "для поиска в Ruscore",
                flush=True,
            )

        # ----------------------------------------------------
        # 4. ИСХОД НЕ ПОДТВЕРЖДЁН
        # ----------------------------------------------------

        print(
            f"⏳ Ожидание: {match_name}. "
            "Исход пока не подтверждён; будет повторная проверка.",
            flush=True,
        )

        _schedule_retry(key, info, now)


# ============================================================
# ФОРМАТ СИГНАЛА
# ============================================================

def build_ruscore_context(p):
    """Формирует строку с травмами и составами для сигнала."""
    ruscore = p.get("ruscore")
    if not ruscore:
        return ""
    
    lines = []
    injuries = ruscore.get("injuries", {})
    
    # Проверяем травмы хозяев
    home_inj = injuries.get("home", [])
    if home_inj:
        names = [inj.get("name", "") for inj in home_inj[:3]]
        lines.append(f"🏥 Травмы {p['team1']}: {', '.join(names)}")
        
    # Проверяем травмы гостей
    away_inj = injuries.get("away", [])
    if away_inj:
        names = [inj.get("name", "") for inj in away_inj[:3]]
        lines.append(f"🏥 Травмы {p['team2']}: {', '.join(names)}")
        
    if lines:
        return "\n" + "\n".join(lines) + "\n"
    return ""

def format_signal_multi(p, strategies, odd, prediction_type="goal"):
    total = p["s1"] + p["s2"]
    line = total + 0.5
    trend = p.get("trend", {})
    no_goal = prediction_type == "no_goal"
    market = "ТМ" if no_goal else "ТБ"

    if trend.get("available"):
        trend_line = (
            f"📈 За 5–10 мин: xG +{trend['xg_delta']:.2f}, "
            f"створ +{trend['shots_on_delta']}, "
            f"удары +{trend['shots_delta']}\n"
        )
    else:
        trend_line = "📈 Динамика: собирается история\n"

    odd_line = (
        f"💰 Кэф {market} {line:g}: <b>{odd:.2f}</b>"
        if odd is not None
        else f"💰 Кэф {market}: недоступен"
    )

    ruscore_context = build_ruscore_context(p)
    if no_goal:
        header = "🎯 <b>СИГНАЛ OLD — до конца матча без голов</b>\n"
        objective = (
            f"💡 Цель: сохранить текущий счёт до финального свистка; "
            f"рынок {market} {line:g}."
        )
    else:
        header = "🎯 <b>СИГНАЛ OLD — следующий гол до конца матча</b>\n"
        objective = (
            "💡 Цель: хотя бы один гол до финального свистка; "
            "это оценка, не гарантия."
        )

    return (
        header
        + f"{p['league']}\n"
        + f"⚽ <b>{p['match']}</b>\n"
        + f"📊 Счёт: <b>{p['score']}</b> | ⏱ {p['minute']}'\n"
        + f"🎯 xG: {p['xg1']:.2f} — {p['xg2']:.2f}\n"
        + f"🥅 Удары: {p['shots_all1']} — {p['shots_all2']} "
          f"(в створ {p['shots_on1']} — {p['shots_on2']})\n"
        + f"⚔️ Опасные атаки: {p['att1']} — {p['att2']}\n"
        + f"🚩 Углы: {p['corners1']} — {p['corners2']}\n"
        + f"{trend_line}{odd_line}\n"
        + f"🧠 Фильтры: {', '.join(strategies)}\n"
        + f"{ruscore_context}"
        + objective
    )


# ============================================================
# ОТПРАВКА СИГНАЛА
# ============================================================


def get_odd_total(game, total_goals, prediction_type="goal"):
    """
    Получает коэффициент текущего тотала +0.5:
    type=9 — ТБ, type=10 — ТМ.
    """
    try:
        target = float(total_goals) + 0.5
    except (TypeError, ValueError):
        return None

    wanted_type = 10 if prediction_type == "no_goal" else 9
    candidates = []

    events = game.get("events") or []
    if isinstance(events, list):
        for item in events:
            if not isinstance(item, dict):
                continue
            try:
                group_id = int(item.get("groupId", 0))
                event_type = int(item.get("type", 0))
                parameter = float(item.get("parameter"))
                odd = float(item.get("cf"))
            except (TypeError, ValueError):
                continue
            if (
                group_id == 17
                and event_type == wanted_type
                and abs(parameter - target) < 0.001
                and odd > 1.0
            ):
                candidates.append(odd)

    groups = game.get("centralBlockEventGroups") or []
    if isinstance(groups, list):
        for grp in groups:
            if not isinstance(grp, dict):
                continue
            try:
                group_id = int(grp.get("groupId", 0))
            except (TypeError, ValueError):
                continue
            if group_id != 17:
                continue
            for event_list in (grp.get("events") or []):
                if not isinstance(event_list, list):
                    continue
                for item in event_list:
                    if not isinstance(item, dict):
                        continue
                    try:
                        event_type = int(item.get("type", 0))
                        parameter = float(item.get("parameter"))
                        odd = float(item.get("cf"))
                    except (TypeError, ValueError):
                        continue
                    if (
                        event_type == wanted_type
                        and abs(parameter - target) < 0.001
                        and odd > 1.0
                    ):
                        candidates.append(odd)

    if not candidates:
        return None
    return max(candidates)



def try_send_signal(
    p, strategy, now_ts, p_game_cache, sent_signals, pending_checks
):
    gid = p["game_id"]
    key = str(gid)

    if db.is_live_signal_sent(key):
        return False

    game = p_game_cache.get(gid) or p_game_cache.get(key) or {}
    prediction_type = strategy.get("prediction_type") or "goal"
    market = "ТМ" if prediction_type == "no_goal" else "ТБ"

    total_goals = p["s1"] + p["s2"]
    target_line = total_goals + 0.5
    odd = get_odd_total(game, total_goals, prediction_type)
    match_name = p.get("match", "неизвестный матч")

    if odd is None:
        print(
            f"⚠️ КОЭФФИЦИЕНТ НЕ НАЙДЕН | {match_name} | "
            f"счёт {p.get('score', '?')} | "
            f"нужен рынок {market} {target_line:g}; сигнал не отправлен",
            flush=True,
        )
        return False

    try:
        odd = float(odd)
    except (TypeError, ValueError):
        print(
            f"❌ НЕКОРРЕКТНЫЙ КОЭФФИЦИЕНТ | {match_name} | значение={odd!r}",
            flush=True,
        )
        return False

    min_odd = (
        max(float(strategy["min_odd"]), NO_GOAL_MIN_ODD)
        if prediction_type == "no_goal"
        else max(float(strategy["min_odd"]), 1.7)
    )

    print(
        f"✅ КОЭФФИЦИЕНТ НАЙДЕН | {match_name} | "
        f"{market} {target_line:g} | кэф {odd:.2f}",
        flush=True,
    )

    if odd < min_odd:
        print(
            f"⛔ КОЭФФИЦИЕНТ НИЖЕ ПОРОГА | "
            f"{odd:.2f} < {min_odd:.2f} | "
            f"{match_name} | {strategy['strategy']}",
            flush=True,
        )
        return False

    print(
        f"✅ ПОРОГ ПРОЙДЕН | {odd:.2f} >= {min_odd:.2f} | "
        f"{match_name} | {strategy['strategy']}",
        flush=True,
    )

    text = format_signal_multi(
        p,
        [f"{strategy['emoji']} {strategy['strategy']}"],
        odd,
        prediction_type=prediction_type,
    )

    try:
        msg_id = send_telegram(text)
    except Exception as e:
        print(f"❌ Ошибка отправки Telegram: {e}", flush=True)
        return False

    if not msg_id:
        print(
            f"⚠️ Telegram не подтвердил отправку: {p['match']}",
            flush=True,
        )
        return False

    today = datetime.now(MOSCOW_TZ).strftime("%Y-%m-%d")
    check_after = now_ts + CHECK_FIRST_AFTER

    signal_data = {
        "game_id": key,
        "match_name": p["match"],
        "match": p["match"],
        "league": p["league"],
        "minute": p["minute"],
        "score": p["score"],
        "strategy": strategy["strategy"],
        "dominant": strategy["dominant"],
        "prediction_type": prediction_type,
        "odds": odd,
        "team1": p["team1"],
        "team2": p["team2"],
        "old_s1": p["s1"],
        "old_s2": p["s2"],
        "date_str": today,
        "signal_ts": now_ts,
        "sent_at": now_ts,
        "message_id": msg_id,
        "base_text": text,
        "check_after": check_after,
        "attempts": 0,
    }

    saved = db.save_live_signal(signal_data)

    if not saved:
        print(
            f"❌ Не удалось сохранить сигнал в БД: "
            f"{p['match']} ({key}). "
            "Автоматическая проверка может не восстановиться.",
            flush=True,
        )
        return False

    # ========================================================
    # OLD ML — СОХРАНЕНИЕ ПРИЗНАКОВ
    # ========================================================
    try:
        ml_saved = ml.observe(
            p,
            strategy,
            odds=odd,
        )

        if ml_saved:
            print(
                f"🧠 OLD ML: признаки сохранены | "
                f"{p['match']} | {strategy['strategy']} | "
                f"кэф {odd:.2f}",
                flush=True,
            )
        else:
            print(
                f"ℹ️ OLD ML: признаки уже записаны или нет ID | "
                f"{p['match']}",
                flush=True,
            )

    except Exception as e:
        print(
            f"⚠️ OLD ML: не удалось сохранить признаки: {e}",
            flush=True,
        )

    sent_signals[key] = {
        "ts": now_ts,
        "message_id": msg_id,
        "base_text": text,
        "strategies": [f"{strategy['emoji']} {strategy['strategy']}"],
        "last_p": p,
    }

    pending_checks[key] = {
        "team1": p["team1"],
        "team2": p["team2"],
        "match": p["match"],
        "date_str": today,
        "old_s1": int(p["s1"]),
        "old_s2": int(p["s2"]),
        "minute": int(p["minute"]),
        "signal_ts": now_ts,
        "message_id": msg_id,
        "base_text": text,
        "strategy": strategy["strategy"],
        "prediction_type": prediction_type,
        "odd": odd,
        "check_after": check_after,
        "attempts": 0,
    }

    persist_check(key, pending_checks[key])

    log_result_record({
        "record_type": "signal",
        "game_id": key,
        "timestamp": now_ts,
        "match": p["match"],
        "league": p["league"],
        "strategy": strategy["strategy"],
        "prediction_type": prediction_type,
        "odd": odd,
        "score_at_signal": p["score"],
    })

    print(
        f"📤 СИГНАЛ: {p['match']} | {strategy['strategy']} | "
        f"{market} {target_line:g} кэф {odd:.2f}; первая проверка через "
        f"{CHECK_FIRST_AFTER} сек.",
        flush=True,
    )

    return True