import re
import json
import time
import threading

from datetime import datetime

from config import (
    validate_env,
    MOSCOW_TZ,
    PREDICTIONS_FILE,
    POLL_INTERVAL,
    FINALIZE_WAIT_SECONDS,
    GAME_CYCLE,
    DOGON_GAMES,
    DOGON_MULT,
    START_BALANCE,
    WIN_COEF,
    SLEEP_HOUR,
    SLEEP_MINUTE,
    WAKE_HOUR,
    WAKE_MINUTE,
    CLEANUP_HOUR,
    CLEANUP_MINUTE,
    CHANNEL_STATS,
    MAIN_ALGORITHM,
    ADDITIONAL_ALGORITHM,
)

import bank as bank_module
import parsers
import telegram_api
import stats as stats_module
import web_server
from baccarat import observer


validate_env()


# =====================================================================
# GLOBALS
# =====================================================================

games_cache = {}
pending_games = {}
processed_triggers = set()
predictions = []
telegram_offset = 0

sleeping = False

last_cleanup_date = None


# =====================================================================
# PREDICTIONS JSON
# =====================================================================

def load_predictions():
    global predictions
    import os

    try:
        if not os.path.exists(PREDICTIONS_FILE):
            predictions = []
            return

        with open(PREDICTIONS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)

        predictions = data if isinstance(data, list) else []
        # Never settle a pending +15 forecast against a target wrapped at 720.
        for item in predictions:
            trigger = item.get("trigger_number")
            if item.get("status") != "pending" or not trigger:
                continue
            corrected = parsers.add_game_offset(trigger, 15, GAME_CYCLE)
            if item.get("target_number") == corrected:
                continue
            if item.get("sent") or item.get("next_step"):
                item.update(status="recycle", close_reason="old_cycle")
            else:
                item["target_number"] = corrected

    except Exception as e:
        print(f"⚠️ Ошибка чтения {PREDICTIONS_FILE}: {e}", flush=True)
        predictions = []


def save_predictions():
    import os
    try:
        tmp = PREDICTIONS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(predictions, f, ensure_ascii=False, indent=2)
        os.replace(tmp, PREDICTIONS_FILE)
    except Exception as e:
        print(f"⚠️ Ошибка сохранения прогнозов: {e}", flush=True)


# =====================================================================
# ГЕНЕРАЦИЯ СТАТИСТИКИ
# =====================================================================

def generate_stats():
    stats_module.generate_stats(predictions)


# =====================================================================
# ОБНОВЛЕНИЕ BETS У PENDING ПРОГНОЗОВ
# =====================================================================

def refresh_pending_bets():
    """Обновляет ставки pending-прогнозов из банка соответствующей стратегии."""
    for p in predictions:
        if p.get("status") == "pending" and not p.get("sent") and not p.get("next_step"):
            if p.get("strategy") == "additional":
                new_bet, new_step, _ = bank_module.get_current_additional_bet()
            else:
                new_bet, new_step, _ = bank_module.get_current_bet(
                    p.get("algorithm", MAIN_ALGORITHM)
                )
            p["bets"] = [
                round(new_bet, 2),
                round(new_bet * DOGON_MULT, 2),
                round(new_bet * DOGON_MULT ** 2, 2),
                round(new_bet * DOGON_MULT ** 3, 2),
            ]
            p["bet_amount"] = p["bets"][0]
            p["bet_step"] = new_step


# =====================================================================
# НОЧНАЯ ОЧИСТКА (03:00)
# =====================================================================

def should_cleanup_now(now=None):
    global last_cleanup_date

    if now is None:
        now = datetime.now(MOSCOW_TZ)

    if last_cleanup_date == now.date():
        return False

    from datetime import time as dtime
    cleanup_time = dtime(CLEANUP_HOUR, CLEANUP_MINUTE)

    if now.time() >= cleanup_time:
        return True

    return False


def cleanup_nightly():
    global games_cache, pending_games, processed_triggers, predictions
    global last_cleanup_date

    now = datetime.now(MOSCOW_TZ)

    print("", flush=True)
    print("🧹 НОЧНАЯ ОЧИСТКА (03:00)", flush=True)

    games_count = len(games_cache)
    cleanup_games_cache()
    print(f"   🗑️ games_cache: удалено {games_count - len(games_cache)} игр", flush=True)

    pending_count = len(pending_games)
    # Keep the last in-flight posts until their 30-second finalization.
    print(f"   🗑️ pending_games: сохранено {pending_count}", flush=True)

    triggers_count = len(processed_triggers)
    processed_triggers.clear()
    print(f"   🗑️ processed_triggers: удалено {triggers_count}", flush=True)

    expired_count = 0
    for p in predictions:
        if p.get("status") == "pending":
            try:
                created = datetime.fromisoformat(p["created_at"])
                if 0 <= (now-created).total_seconds() <= 60*(15 + DOGON_GAMES + 3):
                    continue
            except (TypeError, KeyError, ValueError):
                pass
            p["status"] = "expired"
            p["closed_at"] = now.isoformat()
            p["close_reason"] = "nightly_cleanup"
            expired_count += 1

    if expired_count:
        save_predictions()

    print(
        f"   🗑️ predictions: pending → expired — {expired_count}",
        flush=True,
    )

    last_cleanup_date = now.date()

    print("✅ Ночная очистка завершена", flush=True)
    print("", flush=True)


# =====================================================================
# РАСПИСАНИЕ СНА
# =====================================================================

def is_sleep_time(now=None):
    from datetime import time as dtime

    if now is None:
        now = datetime.now(MOSCOW_TZ)

    current = now.time()
    sleep_start = dtime(SLEEP_HOUR, SLEEP_MINUTE)
    wake_start = dtime(WAKE_HOUR, WAKE_MINUTE)

    if sleep_start <= current or current < wake_start:
        return True

    return False


def has_pending_predictions():
    for p in predictions:
        if p.get("status") == "pending":
            return True
    return False


def update_sleep_state():
    global sleeping

    now = datetime.now(MOSCOW_TZ)
    sleep_now = is_sleep_time(now)

    if sleep_now:
        if not sleeping:
            if has_pending_predictions():
                print(
                    "😴 Время сна. Ждём закрытия открытых прогнозов...",
                    flush=True,
                )
            else:
                sleeping = True
                print(
                    "😴 Время сна. Открытых прогнозов нет.",
                    flush=True,
                )
        elif has_pending_predictions():
            sleeping = False
    else:
        if sleeping:
            sleeping = False
            print("☀️ Бот проснулся.", flush=True)


# =====================================================================
# PREDICTION MESSAGES
# =====================================================================

def get_prediction_pair(prediction):
    """Возвращает обе стратегии одного целевого прогноза, включая старые записи."""
    pair_id = prediction.get("pair_id")
    target = prediction.get("target_number")
    if pair_id:
        pair = [p for p in predictions if p.get("pair_id") == pair_id]
    else:
        pair = []
    # Совмещаем записи по target_number даже если у старой записи был
    # несовпадающий/устаревший pair_id.
    if len(pair) < 2:
        by_target = [
            p for p in predictions
            if p.get("target_number") == target
            and p.get("algorithm") in (MAIN_ALGORITHM, ADDITIONAL_ALGORITHM)
            and p.get("status") == "pending"
        ]
        known = {id(p) for p in pair}
        pair.extend(p for p in by_target if id(p) not in known)
    if not pair:
        pair = [prediction]
    return sorted(
        pair,
        key=lambda p: 1 if p.get("strategy") == "additional"
        or p.get("algorithm") == ADDITIONAL_ALGORITHM else 0,
    )


def _prediction_bet_and_step(prediction):
    if prediction.get("status") in ("win", "lose"):
        step = prediction.get("dogon", 0)
    else:
        step = prediction.get("next_step", prediction.get("bet_step", 0))
    bets = prediction.get("bets") or [prediction.get("bet_amount", 0)]
    bet = bets[step] if step < len(bets) else bets[-1]
    return bet, step


def make_prediction_message(pair):
    target = pair[0]["target_number"]
    lines = [f"🎯 Игра: <b>#N{target}</b>"]
    for prediction in pair:
        bet, step = _prediction_bet_and_step(prediction)
        label = "Дополнительная масть" if prediction.get("strategy") == "additional" else "Основная масть"
        lines.append(
            f"{label}: <b>{prediction['predicted_suit']}</b>\n"
            f"💰 Ставка: <b>{bet:.2f} ₽</b> (Д{step})"
        )
    lines.append("🧠 Алгоритм: <b>Cyber Baccarat +15</b>")
    return "\n".join(lines)


def make_result_message(pair):
    target = pair[0]["target_number"]
    lines = [f"🎯 Игра: <b>#N{target}</b>"]
    for prediction in pair:
        bet, step = _prediction_bet_and_step(prediction)
        status = prediction.get("status")
        mark = {"win": "✅", "lose": "❌", "recycle": "♻️"}.get(status, "⏳")
        if prediction.get("strategy") == "additional":
            label = "Дополнительная масть"
            state = bank_module.load_additional_bank()
        else:
            label = "Основная масть"
            state = bank_module.load_bank()

        if status == "recycle":
            lines.append(
                f"{label}: <b>{prediction['predicted_suit']}</b> {mark}\n"
                f"♻️ Результат неизвестен — ставка не списана\n"
                f"🏦 Банк: <b>{state['balance']:.0f} ₽</b>"
            )
        elif status == "pending":
            number = parsers.add_game_offset(target, step, GAME_CYCLE)
            lines.append(
                f"{label}: <b>{prediction['predicted_suit']}</b> {mark}\n"
                f"💰 #N{number} · Д{step} · {bet:.2f} ₽"
            )
        else:
            lines.append(
                f"{label}: <b>{prediction['predicted_suit']}</b> {mark}\n"
                f"💰 Ставка: {bet:.2f} ₽ (Д{step})\n"
                f"🏦 Банк: <b>{state['balance']:.0f} ₽</b>"
            )
    return "\n".join(lines)


def has_later_game_after(target_number, missing_dogon):
    """True, если поток уже содержит игру после отсутствующей игры прогноза."""
    for cached_number in games_cache:
        offset = (int(cached_number) - int(target_number)) % GAME_CYCLE
        if missing_dogon < offset <= 100:
            return True
    return False


def mark_prediction_recycle(prediction, missing_game_number):
    """Закрывает прогноз как неизвестный без изменения банка и догона."""
    prediction["status"] = "recycle"
    prediction["result_game"] = missing_game_number
    prediction["dogon"] = None
    prediction["close_reason"] = "result_unknown"
    prediction["closed_at"] = datetime.now(MOSCOW_TZ).isoformat()


# =====================================================================
# CREATE PREDICTIONS
# =====================================================================

def create_predictions(game):
    game_number = game["game_number"]
    game_id = game.get("game_id")

    for base_prediction in parsers.get_algorithm_predictions(
        game, GAME_CYCLE, games_history=games_cache
    ):
        algorithm = base_prediction["algorithm"]
        trigger_key = (algorithm, game_id or game_number)
        if trigger_key in processed_triggers:
            continue
        target_number = base_prediction["target_number"]
        additional_suit = parsers.opposite_suit(base_prediction.get("predicted_suit"))
        if not additional_suit:
            print(f"⚠️ Нет дополнительной масти для #N{target_number}", flush=True)
            continue

        pair_id = f"{game_id or game_number}:{target_number}:21classic15"
        specs = (
            (MAIN_ALGORITHM, "main", base_prediction["predicted_suit"]),
            (ADDITIONAL_ALGORITHM, "additional", additional_suit),
        )
        created_any = False
        for strategy_algorithm, strategy, suit in specs:
            existing = next(
                (
                    p for p in predictions
                    if p.get("target_number") == target_number
                    and p.get("algorithm") == strategy_algorithm
                    and p.get("status") == "pending"
                ),
                None,
            )
            if existing:
                # Восстанавливаем связь старой записи с парой, не меняя её ставку,
                # банк, догон или уже отправленное сообщение.
                if not existing.get("pair_id"):
                    existing["pair_id"] = pair_id
                continue

            prediction = dict(base_prediction)
            prediction["algorithm"] = strategy_algorithm
            prediction["strategy"] = strategy
            prediction["pair_id"] = pair_id
            prediction["predicted_suit"] = suit
            if strategy == "additional":
                bet, step, _ = bank_module.get_current_additional_bet()
            else:
                bet, step, _ = bank_module.get_current_bet(strategy_algorithm)
            prediction["bets"] = [
                round(bet, 2),
                round(bet * DOGON_MULT, 2),
                round(bet * DOGON_MULT ** 2, 2),
                round(bet * DOGON_MULT ** 3, 2),
            ]
            prediction["bet_amount"] = prediction["bets"][0]
            prediction["bet_step"] = step
            prediction["message_id"] = None
            prediction["sent"] = False
            predictions.append(prediction)
            created_any = True
            print(
                f"🔮 {strategy_algorithm}: #N{target_number} {suit}; "
                f"Д0–Д3 {prediction['bets'][0]:.0f}/"
                f"{prediction['bets'][1]:.0f}/"
                f"{prediction['bets'][2]:.0f}/"
                f"{prediction['bets'][3]:.0f} ₽",
                flush=True,
            )
        processed_triggers.add(trigger_key)
        if created_any or any(
            p.get("target_number") == target_number
            and p.get("algorithm") in (MAIN_ALGORITHM, ADDITIONAL_ALGORITHM)
            and p.get("status") == "pending"
            for p in predictions
        ):
            save_predictions()


def create_prediction(game):
    create_predictions(game)


# =====================================================================
# TRY SEND PREDICTION (за 1 игру до цели)
# =====================================================================

def try_send_prediction(current_game_number):
    changed = False
    processed_pairs = set()
    for prediction in predictions:
        if prediction.get("status") != "pending" or prediction.get("sent"):
            continue
        pair = get_prediction_pair(prediction)
        pair_key = prediction.get("pair_id") or f"target:{prediction.get('target_number')}"
        if pair_key in processed_pairs:
            continue
        processed_pairs.add(pair_key)
        target = prediction.get("target_number")
        if not target:
            continue

        roles = {
            "additional" if p.get("strategy") == "additional"
            or p.get("algorithm") == ADDITIONAL_ALGORITHM else "main"
            for p in pair
        }
        if roles != {"main", "additional"}:
            print(
                f"⏳ Неполная пара #N{target}: прогноз не отправлен, "
                "ожидается основная или дополнительная масть",
                flush=True,
            )
            continue

        if current_game_number in (parsers.add_game_offset(target, -1, GAME_CYCLE), target):
            existing_message_id = next(
                (
                    p.get("message_id") for p in pair
                    if p.get("sent") and p.get("message_id")
                ),
                None,
            )
            if existing_message_id:
                edited = telegram_api.telegram_edit(
                    existing_message_id, make_prediction_message(pair)
                )
                message_id = existing_message_id if edited else telegram_api.telegram_send(
                    make_prediction_message(pair)
                )
            else:
                message_id = telegram_api.telegram_send(make_prediction_message(pair))

            if message_id:
                for item in pair:
                    if item.get("status") == "pending":
                        item["message_id"] = message_id
                        item["sent"] = True
                changed = True
                print(f"📤 Одно сообщение с двумя прогнозами отправлено на #N{target}", flush=True)
            else:
                print(f"❌ Не удалось отправить парный прогноз #N{target}", flush=True)
    if changed:
        save_predictions()


# =====================================================================
# CHECK PREDICTIONS
# =====================================================================

def check_predictions():
    changed = False

    for prediction in predictions:

        if prediction.get("status") != "pending":
            continue

        target = prediction.get("target_number")
        if not target:
            continue

        predicted_suit = prediction.get("predicted_suit")
        if not predicted_suit:
            continue

        algorithm = prediction.get("algorithm", "21 Classic +15")

        all_games_checked = True

        for dogon in range(prediction.get("next_step", 0), DOGON_GAMES + 1):

            game_number = parsers.add_game_offset(target, dogon, GAME_CYCLE)
            game = games_cache.get(game_number)

            if not game:
                all_games_checked = False
                if has_later_game_after(target, dogon):
                    mark_prediction_recycle(prediction, game_number)
                    telegram_api.telegram_edit(
                        prediction.get("message_id"),
                        make_result_message(get_prediction_pair(prediction)),
                    )
                    print(
                        f"♻️ #N{target} [{algorithm}]: "
                        f"результат #N{game_number} неизвестен; "
                        f"прогноз закрыт без изменения банка и догона",
                        flush=True,
                    )
                    changed = True
                else:
                    print(
                        f"⏳ #N{target}: ждём #N{game_number} (догон {dogon})",
                        flush=True,
                    )
                break

            found_card = parsers.check_prediction_suit(game, predicted_suit)

            if found_card:
                prediction["status"] = "win"
                prediction["result_game"] = game_number
                prediction["found_card"] = found_card
                prediction["dogon"] = dogon

                bets = prediction.get("bets") or [prediction.get("bet_amount", 0)]
                actual_bet = bets[dogon] if dogon < len(bets) else bets[-1]

                if prediction.get("strategy") == "additional":
                    bank_module.apply_additional_result(
                        "win", actual_bet, dogon,
                        telegram_send_func=telegram_api.telegram_send,
                    )
                else:
                    bank_module.apply_result(
                        algorithm, "win", actual_bet, dogon,
                        telegram_send_func=telegram_api.telegram_send,
                    )
                refresh_pending_bets()
                telegram_api.telegram_edit(
                    prediction.get("message_id"),
                    make_result_message(get_prediction_pair(prediction)),
                )

                print("", flush=True)
                print(f"✅ PLUS #N{target} [{algorithm}]", flush=True)
                print(
                    f"🎯 Масть {predicted_suit} "
                    f"найдена у игрока в #N{game_number} "
                    f"({found_card})",
                    flush=True,
                )
                print(f"🔄 Догон: {dogon}, ставка: {actual_bet:.0f} ₽", flush=True)

                changed = True
                all_games_checked = False
                break

            if dogon < DOGON_GAMES:
                prediction["next_step"] = dogon + 1
                changed = True
                if prediction.get("message_id"):
                    telegram_api.telegram_edit(
                        prediction["message_id"],
                        make_result_message(get_prediction_pair(prediction)),
                    )

            if game.get("is_draw"):
                print(
                    f"🔰 #N{game_number} — #X, масти нет → дальше",
                    flush=True,
                )
            else:
                print(
                    f"🔍 #N{game_number} — масти нет → дальше",
                    flush=True,
                )

        if not all_games_checked:
            continue

        prediction["status"] = "lose"
        prediction["result_game"] = parsers.add_game_offset(
            target, DOGON_GAMES, GAME_CYCLE
        )
        prediction["dogon"] = DOGON_GAMES

        bets = prediction.get("bets") or [prediction.get("bet_amount", 0)]
        actual_bet = bets[DOGON_GAMES] if DOGON_GAMES < len(bets) else bets[-1]

        if prediction.get("strategy") == "additional":
            bank_module.apply_additional_result(
                "lose", actual_bet, DOGON_GAMES,
                telegram_send_func=telegram_api.telegram_send,
            )
        else:
            bank_module.apply_result(
                algorithm, "lose", actual_bet, DOGON_GAMES,
                telegram_send_func=telegram_api.telegram_send,
            )
        refresh_pending_bets()
        telegram_api.telegram_edit(
            prediction.get("message_id"),
            make_result_message(get_prediction_pair(prediction)),
        )

        print("", flush=True)
        print(f"❌ MINUS #N{target} [{algorithm}]", flush=True)
        print(
            f"🏁 Проверены все игры "
            f"#N{target} — #N{parsers.add_game_offset(target, DOGON_GAMES, GAME_CYCLE)}",
            flush=True,
        )
        print(f"💰 Списано: {actual_bet:.0f} ₽ (Д{DOGON_GAMES})", flush=True)

        changed = True

    if changed:
        save_predictions()
        generate_stats()


# =====================================================================
# FINALIZE PENDING GAMES
# =====================================================================

def finalize_pending_games():
    now = time.time()
    ready = []

    for game_number, info in list(pending_games.items()):
        first_seen = info.get("first_seen", now)
        if now - first_seen >= FINALIZE_WAIT_SECONDS:
            ready.append(game_number)

    for game_number in ready:
        info = pending_games.pop(game_number, None)
        if not info:
            continue

        text = info.get("text", "")
        observer.submit(text, info, eligible=not sleeping)
        game = parsers.parse_game_message(text)

        if not game:
            print(
                f"⚠️ #N{game_number} не удалось разобрать "
                f"после {FINALIZE_WAIT_SECONDS} секунд",
                flush=True,
            )
            continue

        games_cache[game_number] = game
        parsers.log_game(game)

        # N+1 от какого-то триггера — проверяем на аномалию и отменяем
        if sleeping:
            print(
                f"😴 #N{game_number}: бот спит — прогноз не создаём",
                flush=True,
            )
            continue

        create_prediction(game)


# =====================================================================
# TELEGRAM UPDATES
# =====================================================================

def process_telegram_updates(offset):
    updates = telegram_api.get_updates(offset)

    for update in updates:
        update_id = update.get("update_id")

        if update_id is not None:
            offset = update_id + 1
            telegram_api.save_offset(offset)

        chat_id, text = telegram_api.extract_channel_post(update)

        if not chat_id or not text:
            continue

        if not telegram_api.is_stats_channel(chat_id):
            continue

        number_match = re.search(r"#N(\d+)", text)
        if not number_match:
            continue

        game_number = int(number_match.group(1))
        if not 1 <= game_number <= GAME_CYCLE:
            continue

        game = parsers.parse_game_message(text)

        # проверяем, не пора ли отправить прогноз
        try_send_prediction(game_number)

        if game_number in pending_games:
            pending_games[game_number]["text"] = text
            print(
                f"🔄 Обновлена игра #N{game_number} "
                f"до окончания {FINALIZE_WAIT_SECONDS} секунд",
                flush=True,
            )
            continue

        if game_number in games_cache:
            if game:
                games_cache[game_number] = game
                print(
                    f"🔄 Обновлена завершённая игра #N{game_number}",
                    flush=True,
                )
                # N+1 от какого-то триггера — проверяем на аномалию
            continue

        if re.search(r"[✅🔰]", text):
            if game_number in processed_triggers:
                continue

            post = update.get("channel_post") or update.get("edited_channel_post") or {}
            pending_games[game_number] = {
                "stamp": post.get("date") or int(time.time()),
                "message_id": post.get("message_id") or update_id,
                "first_seen": time.time(),
                "text": text,
            }

            print("", flush=True)
            print(f"👀 НОВАЯ ИГРА #N{game_number}", flush=True)
            print(
                f"⏳ Увидели завершение — ждём "
                f"{FINALIZE_WAIT_SECONDS} секунд",
                flush=True,
            )

    return offset


# =====================================================================
# CLEANUP
# =====================================================================

def cleanup_games_cache():
    if len(games_cache) <= 100:
        return

    numbers = list(games_cache)  # порядок поступления сохраняется и после #1440
    keep = set(numbers[-100:])

    for number in list(games_cache.keys()):
        if number not in keep:
            del games_cache[number]


def cleanup_predictions():
    global predictions

    if len(predictions) > 1000:
        predictions = predictions[-1000:]
        save_predictions()


# =====================================================================
# MAIN
# =====================================================================

def main():
    global telegram_offset

    print("", flush=True)
    print("==================================================", flush=True)
    print("🚀 OLD_GROUP — TELEGRAM STATS FORECAST", flush=True)
    print("==================================================", flush=True)
    print("📡 Игры: CHANNEL_STATS", flush=True)
    print(f"⏳ Финализация: {FINALIZE_WAIT_SECONDS} сек", flush=True)
    print("🧠 Алгоритм: Cyber Baccarat (+15 игр)", flush=True)
    print("⭕ Запрет триггера: #O / #X / #R", flush=True)
    print("🎰 Фильтр: у дилера должны быть карты", flush=True)
    print(
        f"😴 Сон: с {SLEEP_HOUR:02d}:{SLEEP_MINUTE:02d} "
        f"до {WAKE_HOUR:02d}:{WAKE_MINUTE:02d}",
        flush=True,
    )
    print(
        f"🧹 Ночная очистка: {CLEANUP_HOUR:02d}:{CLEANUP_MINUTE:02d}",
        flush=True,
    )
    print(f"🔄 Догонов: {DOGON_GAMES} (0, 1, 2, ..., {DOGON_GAMES})", flush=True)
    print(f"🔁 Цикл нумерации игр: {GAME_CYCLE}", flush=True)
    print(f"💰 Стартовый банк: {START_BALANCE} ₽", flush=True)
    print(f"📈 Коэффициент: {WIN_COEF}, множитель догона: {DOGON_MULT}", flush=True)
    print("📤 Отправка прогноза: за 1 игру до цели", flush=True)
    print("==================================================", flush=True)

    load_predictions()

    telegram_offset = telegram_api.load_offset()

    print(f"📌 Telegram offset: {telegram_offset}", flush=True)
    print(f"📊 Загружено прогнозов: {len(predictions)}", flush=True)
    print("==================================================", flush=True)

    generate_stats()

    observer.start()
    threading.Thread(
        target=web_server.start_web_server,
        daemon=True,
    ).start()

    last_stats_hour = datetime.now(MOSCOW_TZ).hour

    while True:
        try:
            update_sleep_state()

            if should_cleanup_now():
                cleanup_nightly()

            telegram_offset = process_telegram_updates(telegram_offset)
            finalize_pending_games()
            check_predictions()
            cleanup_games_cache()
            cleanup_predictions()

            now = datetime.now(MOSCOW_TZ)
            if last_stats_hour != now.hour:
                generate_stats()
                last_stats_hour = now.hour

            time.sleep(POLL_INTERVAL)

        except KeyboardInterrupt:
            print("\n🛑 Бот остановлен", flush=True)
            break

        except Exception as e:
            print(f"❌ Критическая ошибка: {e}", flush=True)
            time.sleep(3)


# =====================================================================
# START
# =====================================================================

if __name__ == "__main__":
    main()
