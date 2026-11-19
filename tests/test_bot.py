import tempfile
import sqlite3
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
import bot

CFG = {
    "budget_pln": 1500,
    "min_price_pln": 700,
    "models": [15],
    "variants": ["iPhone 15", "iPhone 15 Plus", "iPhone 15 Pro", "iPhone 15 Pro Max"],
    "queries": ["iphone 15"],
    "max_results_per_query": 2,
    "olx_pages_per_query": 2,
    "olx_respect_robots": False,
    "report_limit": 60,
    "max_highlights_per_summary": 5,
    "min_score_to_highlight": 70,
    "sources": {"olx": True, "allegro_lokalnie": True},
}


class FilteringTests(unittest.TestCase):
    def make(self, name, price, description=""):
        return bot.analyze(bot.Offer("OLX", name, "https://www.olx.pl/d/oferta/test", price, description), CFG)

    def test_good_iphone15(self):
        item = self.make("iPhone 15 128 GB, bateria 94%", 1390, "Bez blokady iCloud, dowód zakupu")
        self.assertIsNotNone(item)
        self.assertEqual(item.model, 15)
        self.assertEqual(item.battery, 94)
        self.assertGreaterEqual(item.score, 80)

    def test_accept_entire_iphone15_family(self):
        for title, variant in [
            ("iPhone 15 128GB", "iPhone 15"),
            ("iPhone 15 Plus 128GB", "iPhone 15 Plus"),
            ("iPhone 15 Pro 256 GB", "iPhone 15 Pro"),
            ("iPhone 15 Pro Max 256 GB", "iPhone 15 Pro Max"),
            ("iPhone 15Pro 128GB", "iPhone 15 Pro"),
            ("iPhone 15ProMax 256GB", "iPhone 15 Pro Max"),
        ]:
            with self.subTest(title=title):
                item = self.make(title, 1500)
                self.assertIsNotNone(item)
                self.assertEqual(item.variant, variant)

    def test_reject_other_models_and_parts(self):
        self.assertIsNone(self.make("iPhone 14", 1000))
        self.assertIsNone(self.make("iPhone 14 Plus", 1000))
        self.assertIsNone(self.make("iPhone 16 Pro", 1000))
        self.assertIsNone(self.make("Wyświetlacz iPhone 15 oryginał", 900))
        self.assertIsNone(self.make("Etui do iPhone 14", 900))
        self.assertIsNone(self.make("iPhone 15 na części", 950))
        self.assertIsNone(self.make("iPhone 15", 1600))
        self.assertIsNone(self.make("iPhone 15 Pro", 1500.01))
        self.assertIsNone(self.make("iPhone 15 Pro", bot.parse_price("1 500,01 zł")))

    def test_iphone_with_case_is_ok(self):
        self.assertIsNotNone(self.make("iPhone 15 128 GB + etui", 1300))

    def test_known_damage(self):
        self.assertIsNone(self.make("iPhone 15 Pro 128GB", 950, "Face ID nie działa"))
        self.assertIsNone(self.make("iPhone 15 Plus 128GB", 950, "blokada iCloud"))

    def test_price_format(self):
        self.assertEqual(bot.parse_price("Kup teraz 1 420 zł"), 1420)
        self.assertEqual(bot.parse_price({"value": 1300, "label": "1 300 zł"}), 1300)
        self.assertEqual(bot.parse_price("999,99 zł"), 999.99)

    def test_lokalnie_html(self):
        markup = '''<html><body>
          <div class="card"><a href="/oferta/iphone-15-128gb">iPhone 15 128GB 92% baterii</a>
             <span>Promowane</span><span>Kup teraz 1 399 zł</span></div>
          <div class="card"><a href="/oferta/case">Etui do iPhone 15</a><span>30 zł</span></div>
          </body></html>'''
        offers = bot.allegro_lokalnie_from_html(markup, 'iphone 15', CFG)
        self.assertEqual(len(offers), 1)
        self.assertEqual(offers[0].price, 1399)
        self.assertEqual(offers[0].battery, 92)

    def test_report_and_db_dedup(self):
        with tempfile.TemporaryDirectory() as t:
            with patch.object(bot, 'DATA', Path(t)):
                db = bot.get_db()
                good = self.make('iPhone 15 128GB bateria 90%', 1350)
                self.assertEqual(len(bot.save_offers(db, [good])), 1)
                self.assertEqual(len(bot.save_offers(db, [good])), 0)
                found = bot.report(db, CFG)
                self.assertEqual(len(found), 1)
                self.assertTrue((Path(t) / 'ranking.html').exists())
                self.assertIn('1350 zł', (Path(t) / 'ranking.html').read_text(encoding='utf-8'))
                self.assertTrue((Path(t) / 'ranking.csv').exists())
                db.close()


    def test_report_excludes_previous_models_and_old_budget(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(bot, "DATA", Path(folder)):
            db = bot.get_db()
            bot.save_offers(db, [
                bot.Offer("OLX", "iPhone 14 bateria 100%", "https://example.org/old14", 900, model=14, score=100),
                bot.Offer("OLX", "iPhone 15 Pro bateria 100%", "https://example.org/expensive", 1600, model=15, score=100),
                self.make("iPhone 15 Pro bateria 94%", 1500),
            ])
            offers = bot.report(db, CFG)
            self.assertEqual(len(offers), 1)
            self.assertEqual(offers[0].variant, "iPhone 15 Pro")
            self.assertNotIn("old14", (Path(folder) / "ranking.html").read_text(encoding="utf-8"))
            db.close()

    def test_existing_database_gets_variant_column(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(bot, "DATA", Path(folder)):
            db = sqlite3.connect(Path(folder) / "oferty.sqlite")
            db.execute("""CREATE TABLE offers (url TEXT PRIMARY KEY, source TEXT, title TEXT,
                price INTEGER, description TEXT, location TEXT, model INTEGER, battery INTEGER,
                score INTEGER, status TEXT, notes TEXT, first_seen TEXT, last_seen TEXT)""")
            db.close()
            db = bot.get_db()
            offer = self.make("iPhone 15 Pro Max bateria 94%", 1500)
            bot.save_offers(db, [offer])
            self.assertEqual(bot.report(db, CFG)[0].variant, "iPhone 15 Pro Max")
            db.close()


class OLXTests(unittest.TestCase):
    def payload_offer(self, title="iPhone 15 Pro 256GB", price=1400):
        return {
            "title": title, "url": "https://www.olx.pl/d/oferta/test-CID99-IDabc.html",
            "description": "Bateria <b>94%</b>, bez blokady iCloud, dowód zakupu.",
            "location": {"city": {"name": "Warszawa"}},
            "params": [
                {"key": "price", "value": {"value": price, "currency": "PLN"}},
                {"key": "state", "value": {"key": "used", "label": "Używane"}},
            ],
        }

    def test_reads_olx_price_from_params_and_description(self):
        offer = bot.olx_offer(self.payload_offer(), CFG)
        self.assertEqual(offer.price, 1400)
        self.assertEqual(offer.battery, 94)
        self.assertEqual(offer.variant, "iPhone 15 Pro")
        self.assertEqual(offer.location, "Warszawa")

    def test_filters_damaged_expensive_other_models_and_currency(self):
        damaged = self.payload_offer()
        damaged["params"][1]["value"] = {"key": "damaged", "label": "Uszkodzone"}
        self.assertIsNone(bot.olx_offer(damaged, CFG))
        self.assertIsNone(bot.olx_offer(self.payload_offer(price=1500.01), CFG))
        self.assertIsNone(bot.olx_offer(self.payload_offer(title="iPhone 14 Pro"), CFG))
        foreign = self.payload_offer()
        foreign["params"][0]["value"]["currency"] = "EUR"
        self.assertIsNone(bot.olx_offer(foreign, CFG))

    def test_pagination_and_disabled_robots(self):
        robots = Mock()
        first, second = Mock(), Mock()
        first.json.return_value = {"data": [self.payload_offer(), self.payload_offer()]}
        second.json.return_value = {"data": []}
        with patch.object(bot.curl_requests, "Session") as factory, patch.object(bot.time, "sleep"):
            session = factory.return_value.__enter__.return_value
            session.get.side_effect = [first, second]
            result = bot.olx_offers(Mock(), robots, CFG)
            self.assertEqual(len(result), 2)
            robots.allowed.assert_not_called()
            self.assertIn("offset=0", session.get.call_args_list[0].args[0])
            self.assertIn("offset=2", session.get.call_args_list[1].args[0])
            self.assertIn("filter_float_price%3Ato=1500", session.get.call_args_list[0].args[0])

    def test_optional_robots_check_prevents_fetch(self):
        robots = Mock()
        robots.allowed.return_value = False
        with patch.object(bot.curl_requests, "Session") as factory:
            self.assertEqual(bot.olx_offers(Mock(), robots, {**CFG, "olx_respect_robots": True}), [])
            factory.return_value.__enter__.return_value.get.assert_not_called()


class SummaryTests(unittest.TestCase):
    def test_summary_history_latest_and_highlights(self):
        offers = [
            bot.Offer("OLX", "iPhone 15 bateria 94%", "https://example.org/good", 1350,
                      battery=94, score=90),
            bot.Offer("OLX", "iPhone 15", "https://example.org/low", 1400, score=50),
            bot.Offer("OLX", "iPhone 15", "https://example.org/second", 1400, score=80),
        ]
        with tempfile.TemporaryDirectory() as folder, patch.object(bot, "DATA", Path(folder)):
            cfg = {**CFG, "max_highlights_per_summary": 1}
            first = bot.write_summary(offers, offers, offers, cfg)
            content = first.read_text(encoding="utf-8")
            self.assertIn("Nowe oferty w bazie: 3", content)
            self.assertIn("NOWA", content)
            self.assertIn("https://example.org/good", content)
            self.assertNotIn("https://example.org/low", content)
            self.assertNotIn("https://example.org/second", content)
            second = bot.write_summary(offers, offers, [], cfg)
            self.assertNotEqual(first, second)
            self.assertEqual(first.read_text(encoding="utf-8"), content)
            latest = (second.parent / "najnowsze.md").read_text(encoding="utf-8")
            self.assertEqual(latest, second.read_text(encoding="utf-8"))
            self.assertNotIn("NOWA", latest)

    def test_empty_cycle_reports_source_errors_without_old_highlights(self):
        old = bot.Offer("OLX", "iPhone 15", "https://example.org/old", 1300, score=90)
        with tempfile.TemporaryDirectory() as folder, patch.object(bot, "DATA", Path(folder)):
            path = bot.write_summary([old], [], [], CFG, "ERROR: OLX: brak dostępu")
            content = path.read_text(encoding="utf-8")
            self.assertIn("Pasujące oferty w tym sprawdzeniu: 0", content)
            self.assertIn("Brak ofert spełniających próg", content)
            self.assertIn("ERROR: OLX: brak dostępu", content)
            self.assertNotIn(old.url, content)

    def test_run_saves_local_reports_and_never_posts_messages(self):
        offer = bot.analyze(bot.Offer("OLX", "iPhone 15 bateria 94%",
                                     "https://example.org/offer", 1350), CFG)
        with tempfile.TemporaryDirectory() as folder, patch.object(bot, "DATA", Path(folder)), \
             patch.object(bot, "olx_offers", return_value=[offer]), \
             patch.object(bot, "allegro_lokalnie_offers", return_value=[offer]), \
             patch.object(bot.requests.Session, "post") as post:
            first = bot.run_once(CFG)
            second = bot.run_once(CFG)
            self.assertIn("Nowe oferty w bazie: 1", first.read_text(encoding="utf-8"))
            self.assertIn("Nowe oferty w bazie: 0", second.read_text(encoding="utf-8"))
            self.assertTrue((Path(folder) / "ranking.html").exists())
            self.assertTrue((Path(folder) / "ranking.csv").exists())
            post.assert_not_called()

    def test_run_preserves_source_warnings_in_summary(self):
        def unavailable(*args):
            bot.logging.warning("OLX: źródło niedostępne")
            return []

        with tempfile.TemporaryDirectory() as folder, patch.object(bot, "DATA", Path(folder)), \
             patch.object(bot, "olx_offers", side_effect=unavailable), \
             patch.object(bot, "allegro_lokalnie_offers", return_value=[]):
            path = bot.run_once(CFG)
            self.assertIn("OLX: źródło niedostępne", path.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
