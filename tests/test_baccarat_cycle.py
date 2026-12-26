import importlib
import io
import unittest
from contextlib import redirect_stdout
from datetime import datetime
from unittest.mock import patch, Mock

import config
from parsers import add_game_offset


class BotCycleTests(unittest.TestCase):
    def setUp(self):
        with patch.object(config, "validate_env"):
            self.bot = importlib.import_module("bot")
        def replace(name, value):
            context = patch.object(self.bot, name, value)
            context.start()
            self.addCleanup(context.stop)
        self.tg = Mock()
        self.tg.telegram_send.return_value = 15
        self.bank = Mock()
        self.bank.load_bank.return_value = {"balance":20000}
        self.bank.load_additional_bank.return_value = {"balance":20000}
        for name, value in dict(predictions=[], games_cache={}, pending_games={},
                                processed_triggers=set(), last_cleanup_date=None,
                                telegram_api=self.tg, bank_module=self.bank,
                                generate_stats=Mock(),save_predictions=Mock()).items():
            replace(name,value)
        output = redirect_stdout(io.StringIO())
        output.__enter__()
        self.addCleanup(output.__exit__,None,None,None)

    def signal(self, target=1440):
        return dict(pair_id="example",status="pending", target_number=target,
                    algorithm=config.MAIN_ALGORITHM,predicted_suit="♠️",
                    created_at=datetime.now(config.MOSCOW_TZ).isoformat(),
                    message_id=15,bets=[50,135,364.5,984.15],sent=True)

    def test_wrap_and_publication(self):
        self.assertEqual(config.GAME_CYCLE,1440)
        self.assertEqual(add_game_offset(720,15,1440),735)
        self.assertEqual(add_game_offset(1426,15,1440),1)
        item = dict(self.signal(1), sent=False, message_id=None)
        self.bot.predictions.extend([item,dict(item,strategy="additional",
                                                algorithm=config.ADDITIONAL_ALGORITHM)])
        self.bot.try_send_prediction(1440)
        self.tg.telegram_send.assert_called_once()
        self.bot.try_send_prediction(1)
        self.tg.telegram_send.assert_called_once()

    def test_dogons_persist_through_cleanup_and_restart(self):
        p = self.signal()
        self.bot.predictions.append(p)
        for k, number in enumerate([1440,1,2]):
            self.bot.games_cache[number] = {"player_cards":[{"suit":"♣️","rank":"7"}]}
            self.bot.check_predictions()
            self.assertEqual(p["next_step"], k+1)
            self.assertIn(f"#N{number%1440+1} · Д{k+1}",self.tg.telegram_edit.call_args.args[1])
            self.bot.check_predictions()
            self.assertEqual(self.tg.telegram_edit.call_count,k+1)
            self.bot.cleanup_nightly()
            self.bot.games_cache.clear()
        self.bot.games_cache[3] = {"player_cards":[{"suit":"♠️","rank":"7"}]}
        self.bot.check_predictions()
        self.assertEqual((p["status"],p["dogon"],p["result_game"]),("win",3,3))
        self.bank.apply_result.assert_called_once()

    def test_cache_survives_rollover(self):
        self.bot.games_cache.update(dict.fromkeys(range(1341,1441)))
        self.bot.games_cache[1] = None
        self.bot.cleanup_games_cache()
        self.assertIn(1,self.bot.games_cache)
        self.assertNotIn(1341,self.bot.games_cache)

    def test_round_the_clock(self):
        self.bank.get_current_bet.return_value = (50,0,20000)
        self.bank.get_current_additional_bet.return_value = (50,0,20000)
        with patch.object(self.bot.observer, "submit") as submit:
            for i,(hour,minute) in enumerate([(23,59),(0,0),(3,0),(8,59)],1):
                now = datetime.now(config.MOSCOW_TZ).replace(hour=hour,minute=minute)
                n = (hour*60+minute-180)%1440+1
                self.bot.pending_games[n] = dict(first_seen=0,
                    text=f"#N{n}. ✅8(7♣8♠) - 9(K♠9♥) (ID: {n})")
                with patch.object(self.bot,"datetime",wraps=datetime) as clock:
                    clock.now.return_value = now
                    if hour == 3:
                        self.bot.cleanup_nightly()
                    self.bot.finalize_pending_games()
                self.assertEqual(len(self.bot.predictions),0)
                self.assertEqual(submit.call_count,i)
                self.assertTrue(submit.call_args.kwargs["eligible"])

    def test_instant_final_in_same_batch(self):
        texts = ["#N4. (7♣8♠) (K♠9♥)", "#N5. ✅8(7♣8♠) - 9(K♠9♥)",
                 "#N5. ✅8(7♣8♦) - 9(K♠9♥)", "#N6. 🔰8(7♣8♠) - 9(K♠9♥)"]
        self.tg.get_updates.return_value = [dict(update_id=i,text=t) for i,t in enumerate(texts)]
        self.tg.extract_channel_post.side_effect = lambda u: (1,u["text"])
        order = []
        with patch.object(self.bot.observer,"submit") as submit, patch.object(
            self.bot,"create_prediction",side_effect=lambda g: order.append(g["game_number"])
        ), patch.object(self.bot,"try_send_prediction",side_effect=lambda n: order.append(-n)):
            self.bot.process_telegram_updates(0)
            self.assertEqual(order,[])
            self.tg.telegram_send.assert_not_called()
            self.assertEqual(submit.call_count,2)
            self.assertEqual(submit.call_args_list[0].args[0],texts[2])
            self.assertFalse(self.bot.pending_games)
