import re
from datetime import datetime

from config import MOSCOW_TZ, GAME_CYCLE, MAIN_ALGORITHM


# =====================================================================
# SUITS
# =====================================================================

SUITS = {
    "\u2660": "\u2660\ufe0f",  # ♠
    "\u2663": "\u2663\ufe0f",  # ♣
    "\u2666": "\u2666\ufe0f",  # ♦
    "\u2665": "\u2665\ufe0f",  # ♥
}


def normalize_suit(suit):
    if suit is None:
        return None

    suit = str(suit).strip()
    suit = suit.replace("\ufe0f", "")

    return SUITS.get(suit)


def opposite_suit(suit):
    """Возвращает дополнительную масть по согласованным парам."""
    normalized = normalize_suit(suit)
    opposite = {
        SUITS["\u2660"]: SUITS["\u2666"],
        SUITS["\u2666"]: SUITS["\u2660"],
        SUITS["\u2663"]: SUITS["\u2665"],
        SUITS["\u2665"]: SUITS["\u2663"],
    }
    return opposite.get(normalized)


def normalize_rank(rank):
    if rank is None:
        return None

    rank = str(rank).strip().upper()

    if rank == "А":
        rank = "A"

    if rank in {
        "2", "3", "4", "5", "6", "7", "8", "9", "10",
        "J", "Q", "K", "A",
    }:
        return rank

    return None


def card_to_text(card):
    if not card:
        return ""

    rank = normalize_rank(card.get("rank"))
    suit = normalize_suit(card.get("suit"))

    if not rank or not suit:
        return ""

    return f"{rank}{suit}"


def cards_to_text(cards):
    result = []

    for card in cards:
        value = card_to_text(card)
        if value:
            result.append(value)

    return " ".join(result)


# =====================================================================
# Baccarat — последняя цифра суммы очков руки.
CARD_VALUES = {str(n): n for n in range(2, 10)}
CARD_VALUES.update({"A": 1, "10": 0, "J": 0, "Q": 0, "K": 0})


def baccarat_score(cards):
    return sum(CARD_VALUES[normalize_rank(c["rank"])] for c in cards) % 10


# PARSE CARDS
# =====================================================================

CARD_RE = re.compile(
    r"(10|[2-9AJQKА])\s*"
    r"(\u2660|\u2663|\u2666|\u2665)"
    r"\ufe0f?"
)


def parse_cards(text):
    result = []

    if not text:
        return result

    for match in CARD_RE.finditer(text):
        rank = normalize_rank(match.group(1))
        suit = normalize_suit(match.group(2))

        if not rank or not suit:
            continue

        result.append({
            "rank": rank,
            "suit": suit,
        })

    return result


# =====================================================================
# PARSE GAME MESSAGE
# =====================================================================

def parse_game_message(text):
    if not text:
        return None

    number_match = re.search(r"#N(\d+)", text)
    if not number_match:
        return None

    game_number = int(number_match.group(1))

    groups = re.findall(r"\(([^()]*)\)", text)
    if len(groups) < 2:
        return None

    player_text = groups[0]
    dealer_text = groups[1]

    player_cards = parse_cards(player_text)
    dealer_cards = parse_cards(dealer_text)

    if not 1 <= game_number <= GAME_CYCLE:
        return None
    if any(CARD_RE.sub("", hand).strip(" ,\t\n") for hand in groups[:2]):
        return None
    if not (2 <= len(player_cards) <= 3 and 2 <= len(dealer_cards) <= 3):
        return None

    player_score = baccarat_score(player_cards)
    dealer_score = baccarat_score(dealer_cards)

    id_match = re.search(r"ID:\s*(\d+)", text)
    game_id = id_match.group(1) if id_match else None

    is_draw = bool(re.search(r"#X\b", text))
    has_o_tag = bool(re.search(r"#O\b", text))
    is_r = bool(re.search(r"#R\b", text))
    is_g = bool(re.search(r"#G\b", text))
    is_finished = bool(re.search(r"[✅🔰]", text))

    return {
        "game_number": game_number,
        "game_id": game_id,
        "player_cards": player_cards,
        "dealer_cards": dealer_cards,
        "player_score": player_score,
        "dealer_score": dealer_score,
        "is_draw": is_draw,
        "has_o_tag": has_o_tag,
        "is_r": is_r,
        "is_g": is_g,
        "is_finished": is_finished,
        "raw_text": text,
    }


# =====================================================================
# LOG GAME
# =====================================================================

def log_game(game):
    player = game.get("player_cards", [])
    dealer = game.get("dealer_cards", [])

    print("", flush=True)
    print("────────────────────────────────────", flush=True)
    print(f"🔒 ИГРА ЗАФИКСИРОВАНА #N{game['game_number']}", flush=True)
    print(f"👤 Игрок: {game['player_score']} ({cards_to_text(player)})", flush=True)
    print(f"🎰 Банкир: {game['dealer_score']} ({cards_to_text(dealer)})", flush=True)

    if game.get("is_draw"):
        print("🔰 #X — НИЧЬЯ", flush=True)

    if game.get("has_o_tag"):
        print("⭕ #O", flush=True)

    if game.get("is_g"):
        print("🟢 #G — АНОМАЛИЯ", flush=True)

    if game.get("is_r"):
        print("⚠️ #R — АНОМАЛИЯ", flush=True)

    print("────────────────────────────────────", flush=True)


# =====================================================================
# GAME NUMBER (cycle)
# =====================================================================

def add_game_offset(number, offset, cycle):
    return ((int(number) - 1 + int(offset)) % cycle) + 1


# =====================================================================
# ANOMALY CHECK
# =====================================================================

def has_anomaly(game):
    """Триггер запрещён только при наличии #R, #O или #X."""
    if not game:
        return True
    return bool(
        game.get("is_r")
        or game.get("has_o_tag")
        or game.get("is_draw")
    )


def has_disallowed_player_suit_pattern(player_cards):
    """Проверяет согласованные сочетания повторяющихся мастей у игрока."""
    suits = [
        normalize_suit(card.get("suit"))
        for card in (player_cards or [])
    ]
    count = len(suits)

    if count == 2:
        pairs = ((0, 1),)
    elif count == 3:
        return any(
            suits[i] and suits[i] == suits[j]
            for i in range(count)
            for j in range(i + 1, count)
        )
    elif count in (4, 5):
        pairs = ((0, 1), (1, 2))
    else:
        return False

    return any(
        suits[first] and suits[first] == suits[second]
        for first, second in pairs
    )


# =====================================================================
# ALGORITHM: CYBER BACCARAT (+15 ИГР)
# =====================================================================

def get_baccarat_prediction(game, cycle):
    player = game.get("player_cards", [])
    dealer = game.get("dealer_cards", [])

    # В обеих руках должны присутствовать карты.
    if len(player) not in (2, 3) or len(dealer) not in (2, 3):
        return None

    # Пропускаем триггеры с согласованными повторяющимися мастями игрока.
    if has_disallowed_player_suit_pattern(player):
        return None

    # Запрещённые метки исходной игры: #O, #X, #R.
    if game.get("has_o_tag") or game.get("is_draw") or game.get("is_r"):
        return None

    # Вторая карта игрока не должна быть десяткой.
    second_card = player[1]
    rank = normalize_rank(second_card.get("rank"))
    if rank == "10":
        return None

    # Вторая карта игрока должна быть числовой 6, 7, 8 или 9.
    if rank not in {"6", "7", "8", "9"}:
        return None

    suit = normalize_suit(second_card.get("suit"))
    if not suit:
        return None

    trigger_number = game["game_number"]
    target_number = add_game_offset(trigger_number, 15, cycle)

    return {
        "algorithm": MAIN_ALGORITHM,
        "trigger_number": trigger_number,
        "trigger_game_id": game.get("game_id"),
        "target_number": target_number,
        "predicted_suit": suit,
        "trigger_player": [card_to_text(c) for c in player],
        "trigger_dealer": [card_to_text(c) for c in dealer],
        "trigger_player_score": game["player_score"],
        "trigger_dealer_score": game["dealer_score"],
        "status": "pending",
        "created_at": datetime.now(MOSCOW_TZ).isoformat(),
        "result_game": None,
        "found_card": None,
        "dogon": None,
        "message_id": None,
        "sent": False,
        "target_offset": 15,
    }


# =====================================================================
# ОБЩАЯ ФУНКЦИЯ ЗАПУСКА АЛГОРИТМА
# =====================================================================

def get_algorithm_predictions(game, cycle, games_history=None):
    prediction = get_baccarat_prediction(game, cycle)
    return [prediction] if prediction else []


# =====================================================================
# CHECK PLAYER SUIT
# =====================================================================

def check_prediction_suit(game, predicted_suit):
    player_cards = game.get("player_cards", [])

    for card in player_cards:
        suit = normalize_suit(card.get("suit"))

        if suit == predicted_suit:
            return card_to_text(card)

    return None
