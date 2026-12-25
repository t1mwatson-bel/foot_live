import os
import tempfile
import unittest

import bank
import parsers


class DualSuitTests(unittest.TestCase):
    def test_opposite_suit_mapping(self):
        self.assertEqual(parsers.opposite_suit("♠️"), "♦️")
        self.assertEqual(parsers.opposite_suit("♦️"), "♠️")
        self.assertEqual(parsers.opposite_suit("♣️"), "♥️")
        self.assertEqual(parsers.opposite_suit("♥️"), "♣️")

    def test_repeated_suit_filter_rules(self):
        same = {"suit": "♣️"}
        other = {"suit": "♦️"}
        third = {"suit": "♥️"}

        # 2 карты: совпадение первой и второй масти блокирует игру.
        self.assertTrue(parsers.has_disallowed_player_suit_pattern([same, same]))
        self.assertFalse(parsers.has_disallowed_player_suit_pattern([same, other]))

        # 3 карты: любая повторяющаяся масть блокирует игру.
        self.assertTrue(parsers.has_disallowed_player_suit_pattern([same, other, same]))
        self.assertFalse(parsers.has_disallowed_player_suit_pattern([same, other, third]))

        # 4 и 5 карт: блокируются только пары 1-2 и 2-3.
        self.assertTrue(parsers.has_disallowed_player_suit_pattern(
            [same, same, other, third]
        ))
        self.assertTrue(parsers.has_disallowed_player_suit_pattern(
            [other, same, same, third]
        ))
        self.assertFalse(parsers.has_disallowed_player_suit_pattern(
            [same, other, same, third]
        ))
        self.assertFalse(parsers.has_disallowed_player_suit_pattern(
            [same, other, third, same]
        ))
        self.assertTrue(parsers.has_disallowed_player_suit_pattern(
            [same, other, other, third, same]
        ))
        self.assertFalse(parsers.has_disallowed_player_suit_pattern(
            [same, other, third, same, other]
        ))

    def test_second_player_card_ten_is_skipped(self):
        game = {
            "game_number": 234,
            "game_id": "777512988",
            "player_cards": [
                {"rank": "7", "suit": "♦️"},
                {"rank": "10", "suit": "♣️"},
            ],
            "dealer_cards": [
                {"rank": "6", "suit": "♠️"},
                {"rank": "J", "suit": "♣️"},
                {"rank": "8", "suit": "♥️"},
                {"rank": "8", "suit": "♠️"},
            ],
            "player_score": 17,
            "dealer_score": 24,
            "has_o_tag": False,
            "is_draw": False,
            "is_r": False,
        }
        self.assertIsNone(parsers.get_baccarat_prediction(game, 1000))

    def test_ten_in_first_player_card_or_dealer_hand_does_not_block(self):
        game = {
            "game_number": 235,
            "game_id": "test",
            "player_cards": [
                {"rank": "10", "suit": "♦️"},
                {"rank": "9", "suit": "♣️"},
            ],
            "dealer_cards": [
                {"rank": "10", "suit": "♠️"},
                {"rank": "3", "suit": "♥️"},
            ],
            "player_score": 19,
            "dealer_score": 10,
            "has_o_tag": False,
            "is_draw": False,
            "is_r": False,
        }
        prediction = parsers.get_baccarat_prediction(game, 1000)
        self.assertIsNotNone(prediction)
        self.assertEqual(prediction["predicted_suit"], "♣️")

    def test_bank_files_are_independent(self):
        with tempfile.TemporaryDirectory() as directory:
            old_main, old_extra = bank.BANK_FILE, bank.ADDITIONAL_BANK_FILE
            try:
                bank.BANK_FILE = os.path.join(directory, "main.json")
                bank.ADDITIONAL_BANK_FILE = os.path.join(directory, "additional.json")
                main_before = bank.load_bank()
                extra_before = bank.load_additional_bank()
                bank.apply_result("21 Classic +15", "win", 100, 0)
                self.assertGreater(bank.load_bank()["balance"], main_before["balance"])
                self.assertEqual(bank.load_additional_bank()["balance"], extra_before["balance"])

                bank.apply_additional_result("win", 100, 0)
                self.assertGreater(
                    bank.load_additional_bank()["balance"], extra_before["balance"]
                )
                self.assertEqual(
                    bank.load_bank()["balance"],
                    main_before["balance"] + 100 * (bank.WIN_COEF - 1),
                )
            finally:
                bank.BANK_FILE, bank.ADDITIONAL_BANK_FILE = old_main, old_extra


if __name__ == "__main__":
    unittest.main()

class BaccaratHands(unittest.TestCase):
    def test_baccarat_points(self):
        for rank,value in zip("2 3 4 5 6 7 8 9 10 J Q K A".split(),[2,3,4,5,6,7,8,9,0,0,0,0,1]):
            game=parsers.parse_game_message(f"#N534 ✅({rank}♠10♣) - (А♥9♦5♣)")
            self.assertEqual((game["player_score"],game["dealer_score"]),(value,5))

    def test_partial_then_complete(self):
        self.assertIsNone(parsers.parse_game_message("#N534 ✅(6♠10♣) - (10♣)"))
        game=parsers.parse_game_message("#N534 ✅(6♠10♣) - (3♥10♣)")
        self.assertEqual((game["player_score"],game["dealer_score"]),(6,3))
        self.assertIsNone(parsers.parse_game_message("#N534 ✅(2♣3♥4♦5♣) - (3♥10♣)"))
