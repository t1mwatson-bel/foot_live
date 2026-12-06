import os
import json
from datetime import datetime

from config import (
    MOSCOW_TZ, START_BALANCE, DOGON_MULT, WIN_COEF,
    DOGON_GAMES, LOW_BALANCE_THRESHOLD,
)

# Основной банк сохраняет прежний файл и прежнюю механику.
BANK_FILE = "bank_bas.json"
ADDITIONAL_BANK_FILE = "bank_additional_suit.json"


def get_base(balance):
    if balance < 50000:
        return 20000
    if balance < 100000:
        return 50000
    if balance < 200000:
        return 100000
    if balance < 400000:
        return 200000
    return 400000


def get_first_bet(balance):
    return round(get_base(balance) * 0.0025, 2)


def get_default_bank():
    return {
        "balance": START_BALANCE,
        "start_balance": START_BALANCE,
        "current_bet": get_first_bet(START_BALANCE),
        "step": 0,
        "history": [],
        "last_updated": None,
    }


def _load_bank_file(file_name):
    if not os.path.exists(file_name):
        state = get_default_bank()
        _save_bank_file(state, file_name)
        return state
    try:
        with open(file_name, "r", encoding="utf-8") as f:
            state = json.load(f)
        if not isinstance(state, dict):
            raise ValueError("Формат банка должен быть JSON-объектом")
    except Exception as e:
        print(f"⚠️ Ошибка чтения {file_name}: {e}", flush=True)
        state = get_default_bank()
    if not state.get("current_bet"):
        state["current_bet"] = get_first_bet(state["balance"])
    state.setdefault("history", [])
    state.setdefault("step", 0)
    state.setdefault("start_balance", START_BALANCE)
    return state


def _save_bank_file(state, file_name):
    state["last_updated"] = datetime.now(MOSCOW_TZ).isoformat()
    tmp = file_name + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
        os.replace(tmp, file_name)
    except Exception as e:
        print(f"⚠️ Ошибка сохранения {file_name}: {e}", flush=True)


def load_bank(algorithm=None):
    return _load_bank_file(BANK_FILE)


def save_bank(state, algorithm=None):
    _save_bank_file(state, BANK_FILE)


def load_additional_bank():
    return _load_bank_file(ADDITIONAL_BANK_FILE)


def save_additional_bank(state):
    _save_bank_file(state, ADDITIONAL_BANK_FILE)


def get_current_bet(algorithm=None):
    state = load_bank()
    return state.get("current_bet", 0), state.get("step", 0), state.get("balance", 0)


def get_current_additional_bet():
    state = load_additional_bank()
    return state.get("current_bet", 0), state.get("step", 0), state.get("balance", 0)


def _apply_result_to_file(file_name, status, bet_amount, dogon=None,
                          telegram_send_func=None):
    state = _load_bank_file(file_name)
    bet = bet_amount if bet_amount else state.get("current_bet", 0)
    profit = 0.0

    if status == "win":
        # Формула основной банковской системы сохранена без изменений.
        profit = bet * (WIN_COEF - 1)
        state["balance"] += profit
        state["current_bet"] = get_first_bet(state["balance"])
        state["step"] = 0
    elif status == "lose":
        is_full_minus = (dogon or 0) >= DOGON_GAMES
        if is_full_minus:
            profit = -bet
            state["balance"] += profit
            state["current_bet"] = round(bet * DOGON_MULT, 2)
            state["step"] = 0
        else:
            profit = 0.0
            state["current_bet"] = round(bet * DOGON_MULT, 2)
            state["step"] = (dogon or 0) + 1

    state["history"].append({
        "time": datetime.now(MOSCOW_TZ).isoformat(),
        "status": status,
        "bet": bet,
        "profit": profit,
        "balance_after": state["balance"],
    })
    state["history"] = state["history"][-500:]
    _save_bank_file(state, file_name)

    if state["balance"] < LOW_BALANCE_THRESHOLD:
        print(
            f"⚠️ Банк {file_name} ниже {LOW_BALANCE_THRESHOLD} ₽ "
            f"(сейчас {state['balance']:.0f} ₽)",
            flush=True,
        )
        if telegram_send_func:
            try:
                telegram_send_func(
                    f"⚠️ <b>ВНИМАНИЕ</b>\n"
                    f"Банк {file_name} упал ниже {LOW_BALANCE_THRESHOLD} ₽\n"
                    f"Текущий банк: <b>{state['balance']:.0f} ₽</b>"
                )
            except Exception:
                pass
    return state, profit


def apply_result(algorithm, status, bet_amount, dogon=None,
                 telegram_send_func=None):
    return _apply_result_to_file(
        BANK_FILE, status, bet_amount, dogon, telegram_send_func
    )


def apply_additional_result(status, bet_amount, dogon=None,
                            telegram_send_func=None):
    return _apply_result_to_file(
        ADDITIONAL_BANK_FILE, status, bet_amount, dogon, telegram_send_func
    )
