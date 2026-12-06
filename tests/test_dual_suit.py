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
