"""All methods predict presence of one suit in the player's hand at +15."""
from collections import Counter
import math
import random

import parsers

SUITS = "♠♣♦♥"
OFFSET = 15
NAMES = {
    "Original": "Вторая карта по действующему алгоритму",
    "Mirror": "Парная масть по правилам бота",
    "Full Parser": "Архив до перехода на единый парсер баккары",
    "First Card": "Масть первой карты игрока",
    "Frequency": "Частая масть за 20 или 60 игр. Окно выбирается по прошлым Д0",
    "Pattern": "Масть через 15 игр после такой же пары первых мастей",
    "AntiPattern": "Наименее частая масть при той же паре",
    "Sequence": "Переход через 15 игр после двух первых мастей соседних игр",
    "Machine Learning": "Четыре логистические регрессии по мастям игрока",
    "Hybrid": "Голосование по точности прошлых Д0 с поправкой на объём выборки",
    "Random Control": "Равномерный случайный выбор на тех же триггерах",
}

SIX_HANDS = {"SIX PLAYER": "player", "SIX DEALER": "banker"}
NAMES.update({
    "SIX PLAYER": "Одна шестёрка у игрока. Зеркальная масть у игрока через 15 игр.",
    "SIX DEALER": "Одна шестёрка у банкира. Зеркальная масть у игрока через 15 игр.",
})
SIX_MIRROR = dict(zip("♠♦♣♥", "♦♠♥♣"))


def six_picks(game):
    # Normalized hands contain concatenated rank/suit pairs, including 10.
    for method, key in SIX_HANDS.items():
        hand = game[key]
        if hand.count("6") == 1:
            yield method, SIX_MIRROR[hand[hand.index("6")+1]]


def features(hand):
    return [1, len(hand) / 3] + [
        int(test) for suit in SUITS
        for test in (suit in hand, hand[0] == suit, hand[1:2] == suit)
    ]


def logistic(pairs, hand):
    """Bounded rolling training, ordered from oldest to newest."""
    x = features(hand)
    weights = [[0.] * len(x) for _ in SUITS]
    for _, source, result in pairs:
        row = features(source)
        for suit, w in zip(SUITS, weights):
            z = sum(a * b for a, b in zip(row, w))
            delta = .08 * (int(suit in result) - 1 / (1 + math.exp(-z)))
            for i, v in enumerate(row):
                w[i] += delta * v
    return [sum(a*b for a, b in zip(x, w)) for w in weights]


def predict(history, original, past, seed):
    """history maps absolute game index to player suits, past holds settled D0 only."""
    picks = {}
    if not original:
        return picks, {}
    n = max(history)
    hand = history[n]
    rng = random.Random("bac-v1-" + str(seed))

    def best(scores):
        return rng.choice([s for s, v in zip(SUITS, scores) if v == max(scores)])

    def freq(rows):
        return [sum(s in h for h in rows) for s in SUITS]

    def weight(method):
        hits, count = past.get(method, (0, 0))
        return (hits + 10) / (count + 20)

    picks.update({"Original": original, "Mirror": parsers.opposite_suit(original)[0],
                  "First Card": hand[0], "Random Control": rng.choice(SUITS)})
    windows = {}
    for k in (20, 60):
        rows = [history.get(i) for i in range(n-k+1, n+1)]
        if all(rows):
            windows[str(k)] = best(freq(rows))
    if windows:
        picks["Frequency"] = windows[max(windows, key=weight)]

    pairs = [(history.get(i-1, ""), h, history[i+OFFSET])
             for i, h in sorted(history.items()) if i+OFFSET in history]
    matches = [r for _, h, r in pairs if h[:2] == hand[:2]]
    if len(matches) >= 12:
        scores = freq(matches)
        picks["Pattern"] = best(scores)
        picks["AntiPattern"] = best([-s for s in scores])
    if n-1 in history:
        matches = [r for prev, h, r in pairs
                   if prev and (prev[0], h[0]) == (history[n-1][0], hand[0])]
        if len(matches) >= 12:
            picks["Sequence"] = best(freq(matches))
    if len(pairs) >= 50:
        picks["Machine Learning"] = best(logistic(pairs, hand))
    votes = Counter()
    for method, suit in picks.items():
        if method not in ("Full Parser", "Random Control"):
            votes[suit] += weight(method)
    picks["Hybrid"] = best([votes[s] for s in SUITS])
    return picks, windows
