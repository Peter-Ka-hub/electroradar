from concurrent.futures import ThreadPoolExecutor
import copy
import csv
from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from app import create_app
from market.analysis import extract_specs, evaluate, comparison_key, compare_prices
from market.database import Store
from market.models import Listing, money, validate_search, canonical_url, stable_id
from market.providers.base import SourceResult
from market.providers.olx import from_json, OLX, category_filter
from market.providers.allegro_lokalnie import AllegroLokalnie, from_html
from market.service import SearchService


def search(**overrides):
    return validate_search({'query':'iPhone 15','category':'phones','budget_max':1500, **overrides})


def listing(title='iPhone 15 128GB', **kwargs):
    return Listing('olx', kwargs.pop('external_id','1'), title, kwargs.pop('url','https://www.olx.pl/d/oferta/test-IDabc.html'), kwargs.pop('price',1200), **kwargs)


class AnalysisTests(unittest.TestCase):
    def test_money_keeps_grosze_and_currency(self):
        self.assertEqual(money('1 500,01 zł'),1500.01)
        self.assertEqual(money({'value':1499.99,'currency':'PLN'}),1499.99)
        self.assertIsNone(money({'value':400,'currency':'EUR'}))
        self.assertIsNone(money('nan'))
        self.assertIsNone(money('Zamienię'))
        self.assertIsNone(money(-100))
        self.assertEqual(money('1.500,01 zł'),1500.01)

    def test_phone_variants_not_same_model(self):
        a=listing('iPhone 15 Pro Max 256GB, bateria 93%')
        p=extract_specs(a,'phones')
        self.assertEqual(p['model'],'iPhone 15 Pro Max')
        self.assertEqual(p['storage_gb'],256)
        self.assertEqual(p['battery_pct'],93)
        self.assertFalse(evaluate(a,search())['accepted'])
        self.assertTrue(evaluate(a,search(alternatives='iPhone 15 Pro Max'))['accepted'])
        iphone_e = listing('iPhone 16e 128 GB')
        self.assertFalse(evaluate(iphone_e, search(query='iPhone 16'))['accepted'])
        self.assertTrue(evaluate(iphone_e, search(query='iPhone 16e'))['accepted'])

    def test_iphone_query_requires_the_stated_storage(self):
        settings = search(query='iPhone 15 256 GB', alternatives='iPhone 15 Pro 128 GB, Nothing Phone 2')
        for offer, accepted in [
            (listing('iPhone 15 128 GB'), False),
            (listing('iPhone 15 256GB'), True),
            (listing('iPhone 15', raw_specs={'builtinmemory_phones': '256 GB'}), True),
            (listing('iPhone 15'), False),
            (listing('iPhone 15 Pro 128 GB'), True),
            (listing('iPhone 15 Pro 256 GB'), False),
            (listing('Nothing Phone 2'), True),
            (listing('iPhone 15 128 GB', description='Zamienię na Nothing Phone 2'), False),
        ]:
            with self.subTest(title=offer.title, raw=offer.raw_specs):
                self.assertEqual(evaluate(offer, settings)['accepted'], accepted)

    def test_galaxy_s23_plus_is_a_distinct_variant(self):
        base = listing('Samsung Galaxy S23 128 GB', condition='used')
        plus = listing('Samsung Galaxy S23+ 128 GB', condition='used')
        settings = search(query='Galaxy S23')
        self.assertTrue(evaluate(base, settings)['accepted'])
        self.assertFalse(evaluate(plus, settings)['accepted'])
        self.assertTrue(evaluate(plus, search(query='Galaxy S23 Plus'))['accepted'])
        self.assertTrue(evaluate(plus, search(query='Galaxy S23', alternatives='Galaxy S23+'))['accepted'])
        self.assertNotEqual(comparison_key(base, 'phones'), comparison_key(plus, 'phones'))

    def test_thinkpad_family_matches_generations_but_exact_generation_is_required_when_stated(self):
        family = search(query='ThinkPad T14', category='laptops')
        generation = search(query='ThinkPad T14 Gen 2', category='laptops')
        config = 'i5-1145G7 16GB RAM 512GB SSD Intel Iris Xe 14 cali 1920x1080'
        gen2 = listing(f'Lenovo ThinkPad T14 Gen 2 {config}', condition='used')
        gen3 = listing(f'Lenovo ThinkPad T14 Gen 3 {config}', condition='used')
        no_gen = listing('ThinkPad T14 16GB RAM 512GB SSD i5-1145G7 Intel Iris Xe 14 cali 1920x1080',
                         condition='used')
        similar_model = listing('ThinkPad T14s Gen 2', condition='used')

        for offer in (gen2, gen3, no_gen):
            with self.subTest(title=offer.title):
                self.assertTrue(evaluate(offer, family)['accepted'])
        self.assertEqual(no_gen.specs['model'], 'THINKPAD T14')
        self.assertFalse(evaluate(similar_model, family)['accepted'])
        self.assertTrue(evaluate(gen2, generation)['accepted'])
        self.assertFalse(evaluate(gen3, generation)['accepted'])
        self.assertFalse(evaluate(no_gen, generation)['accepted'])
        self.assertIsNotNone(comparison_key(gen2, 'laptops'))
        self.assertIsNotNone(comparison_key(gen3, 'laptops'))
        self.assertNotEqual(comparison_key(gen2, 'laptops'), comparison_key(gen3, 'laptops'))
        self.assertIsNone(comparison_key(no_gen, 'laptops'))

    def test_laptop_exact_cpu_ram_disk_gpu_screen(self):
        a=listing('Dell Latitude 5420 i5-1145G7 16GB RAM 512GB SSD',description='Intel Iris Xe, ekran 14 cali 1920x1080')
        p=extract_specs(a,'laptops')
        self.assertEqual(p['cpu'],'I5-1145G7')
        self.assertEqual(p['ram_gb'],16)
        self.assertEqual(p['storage_gb'],512)
        self.assertEqual(p['gpu'],'IRIS XE')
        self.assertEqual(p['screen_inches'],14)
        self.assertEqual(p['resolution'],'1920x1080')
        b=listing('Dell Latitude 5420 i5 16GB RAM 512GB SSD')
        self.assertNotIn('cpu',extract_specs(b,'laptops'))

    def test_structured_phone_storage_is_used_when_title_omits_it(self):
        offer=listing('iPhone 15',raw_specs={'builtinmemory_phones':'256GB'})
        self.assertEqual(extract_specs(offer,'phones')['storage_gb'],256)

    def test_phone_storage_does_not_become_ram_or_raise_its_completeness(self):
        for capacity in (128, 256):
            with self.subTest(capacity=capacity):
                offer = listing(f'iPhone 15 {capacity} GB', raw_specs={'rammemory_phones': 'Inna'})
                assessment = evaluate(offer, search())
                self.assertEqual(offer.specs['storage_gb'], capacity)
                self.assertNotIn('ram_gb', offer.specs)
                self.assertIn('RAM (GB)', assessment['missing'])
                self.assertEqual(assessment['completeness'], round(2 / 6 * 100))

    def test_ram_and_storage_use_separate_structured_fields(self):
        cases = [
            ('phones', 'iPhone 15', {'rammemory_phones': '6 GB', 'builtinmemory_phones': '128 GB'}, 6, 128),
            ('laptops', 'Dell Latitude 5420', {'ramsize_laptops': '16GB', 'disksize_laptops': '512GB'}, 16, 512),
            ('laptops', 'Dell Latitude 5420 16 GB RAM DDR4 512 GB SSD',
             {'ramsize_laptops': '6GB - 12GB', 'disksize_laptops': '257GB - 512GB'}, 16, 512),
            ('phones', 'iPhone 15 128 GB RAM: 6 GB', {}, 6, 128),
            ('laptops', 'Dell Latitude 5420 128 GB RAM', {'disksize_laptops': 'Do 128GB'}, 128, None),
        ]
        for category, title, raw, ram, storage in cases:
            with self.subTest(title=title, raw=raw):
                specs = extract_specs(listing(title, raw_specs=raw), category)
                self.assertEqual(specs.get('ram_gb'), ram)
                self.assertEqual(specs.get('storage_gb'), storage)

    def test_conflicting_capacity_claims_and_stale_specs_are_unknown(self):
        offer = listing('iPhone 15 128GB', description='6 GB RAM',
                        raw_specs={'rammemory_phones': '8 GB', 'builtinmemory_phones': '256GB'},
                        specs={'ram_gb': 28, 'storage_gb': 128})
        assessment = evaluate(offer, search())
        self.assertNotIn('ram_gb', offer.specs)
        self.assertNotIn('storage_gb', offer.specs)
        self.assertIn('RAM (GB)', assessment['missing'])
        self.assertIn('Pamięć (GB)', assessment['missing'])
        offer = listing(description='RAM: 6 GB. W specyfikacji: 8 GB RAM.')
        self.assertNotIn('ram_gb', extract_specs(offer, 'phones'))

    def test_explicit_screen_faults_are_rejected_by_default(self):
        for description in ('Matryca się rozlała (brak obrazu)', 'Brak obrazu', 'Matryca się rozlała'):
            with self.subTest(description=description):
                offer = listing('iPhone 15 Pro 128GB', description=description, price=1350, condition='used')
                assessment = evaluate(offer, search(query='iPhone 15 Pro'))
                self.assertFalse(assessment['accepted'])
                self.assertEqual(offer.condition, 'damaged')
                self.assertTrue(any('usterka ekranu' in reason.lower() for reason in assessment['rejections']))

    def test_screen_negation_and_completed_repair_are_not_damage(self):
        for description, repaired in [('Brak problemów z obrazem', False),
                                      ('Ekran wymieniony, działa poprawnie', True)]:
            with self.subTest(description=description):
                offer = listing(description=description, condition='used')
                assessment = evaluate(offer, search())
                self.assertTrue(assessment['accepted'])
                self.assertEqual(offer.condition, 'used')
                self.assertEqual(any('napraw' in risk.lower() for risk in assessment['risks']), repaired)

    def test_allowed_screen_fault_does_not_enter_used_price_sample(self):
        cfg = search(allow_damaged=True)
        used = [listing(condition='used', external_id=str(i)) for i in range(6)]
        damaged = listing(condition='used', external_id='damaged', price=800, description='Brak obrazu')
        items = [(offer, evaluate(offer, cfg)) for offer in [*used, damaged]]
        compare_prices(items, 'phones')
        self.assertTrue(items[-1][1]['accepted'])
        self.assertTrue(any('usterka ekranu' in risk.lower() for risk in items[-1][1]['risks']))
        self.assertEqual(comparison_key(damaged, 'phones')[1], 'damaged')
        self.assertIsNone(items[-1][1]['reference'])
        for _, assessment in items[:-1]:
            self.assertEqual(assessment['reference']['n'], 5)
            self.assertNotIn('olx:damaged', assessment['reference']['offer_ids'])

    def test_screen_range_is_not_an_exact_diagonal(self):
        offer=listing('Dell Latitude 5420',raw_specs={'screendiagonal_laptops':'14-14,9"'})
        self.assertNotIn('screen_inches',extract_specs(offer,'laptops'))
        offer.description='Ekran: 14” Full HD'
        self.assertEqual(extract_specs(offer,'laptops')['screen_inches'],14)

    def test_console_and_monitor(self):
        c=extract_specs(listing('PlayStation 5 Slim Digital 1TB 2 pady'),'consoles')
        self.assertEqual(c['model'],'PlayStation 5')
        self.assertEqual(c['edition'],'digital / slim')
        self.assertEqual(c['storage_gb'],1024)
        self.assertEqual(c['controllers'],2)
        m=extract_specs(listing('Dell U2720Q 27 cali 4K 60Hz IPS'),'monitors')
        self.assertEqual(m,{'model':'U2720Q','screen_inches':27.0,'resolution':'3840x2160','refresh_hz':60.0,'panel':'IPS'})

    def test_console_games_and_controllers_not_devices(self):
        cfg=search(query='PlayStation 5',category='consoles',budget_max=2000)
        for title in ['NBA 2K23 PS5','Gry PlayStation 5','Sony DualSense PS5','Star Wars Jedi Ocalały PS5','Napęd do PS5']:
            with self.subTest(title=title):self.assertFalse(evaluate(listing(title),cfg)['accepted'])
        self.assertFalse(evaluate(listing('PS5 FIFA 26',raw_specs={'product_kind':'game'}),cfg)['accepted'])
        self.assertTrue(evaluate(listing('Konsola Sony PlayStation 5 Slim 1TB 2 pady'),cfg)['accepted'])

    def test_mandatory_unknown_rejected_preferences_do_not_eliminate(self):
        cfg=search(requirements={'battery_pct':{'op':'gte','value':90}})
        self.assertFalse(evaluate(listing(),cfg)['accepted'])
        a=listing(description='Bateria 94%, paragon')
        e=evaluate(a,search(preferences='paragon, gwarancja'))
        self.assertTrue(e['accepted'])
        self.assertEqual(e['preference_score'],50)

    def test_accessories_parts_installments_and_damage(self):
        for title in ['Etui do iPhone 15','Pudełko iPhone 15','Naprawa iPhone 15','Bateria iPhone 15','iPhone 15 uszkodzony','iPhone 15 rata 100 zł/miesiąc']:
            with self.subTest(title=title):self.assertFalse(evaluate(listing(title),search())['accepted'])
        self.assertTrue(evaluate(listing('iPhone 15 128GB z etui',description='Bez uszkodzeń, bez blokady iCloud'),search())['accepted'])
        self.assertFalse(evaluate(listing(description='Blokada iCloud'),search())['accepted'])

    def test_delivery_and_total_do_not_assume_zero(self):
        a=listing(price=1499)
        e=evaluate(a,search())
        self.assertIsNone(a.total_cost)
        self.assertIn('Koszt dostawy',e['missing'])
        self.assertFalse(evaluate(a,search(require_total_known=True))['accepted'])
        self.assertFalse(evaluate(a,search(delivery='shipping'))['accepted'])
        a.shipping_cost=10;a.fees=0
        self.assertEqual(a.total_cost,1509)
        self.assertFalse(evaluate(a,search())['accepted'])

    def test_budget_grosze_and_excluded_location(self):
        self.assertFalse(evaluate(listing(price=1500.01),search())['accepted'])
        self.assertFalse(evaluate(listing(location='Kraków'),search(location='Warszawa'))['accepted'])
        self.assertFalse(evaluate(listing(description='Tylko zamiana'),search(excluded_words='zamiana'))['accepted'])

    def test_different_configurations_have_different_comparison_keys(self):
        a=listing(condition='used');b=listing('iPhone 15 256GB',condition='used');c=listing('iPhone 15 Pro 128GB',condition='used')
        for o in (a,b,c):o.specs=extract_specs(o,'phones')
        self.assertNotEqual(comparison_key(a,'phones'),comparison_key(b,'phones'))
        self.assertNotEqual(comparison_key(a,'phones'),comparison_key(c,'phones'))
        a.condition='unknown';self.assertIsNone(comparison_key(a,'phones'))

    def test_reference_needs_five_other_same_config_and_low_price_is_risk(self):
        cfg=search(budget_max=5000)
        offers=[listing(price=p,condition='used',external_id=str(i),url=f'https://www.olx.pl/d/oferta/x-ID{i}.html') for i,p in enumerate([400,1300,1400,1450,1500,1550])]
        items=[(o,evaluate(o,cfg)) for o in offers]
        compare_prices(items,'phones')
        self.assertEqual(items[0][1]['reference']['n'],5)
        self.assertIsNone(offers[0].total_cost)
        self.assertEqual(items[0][1]['reference']['basis'],'cena urządzenia bez dostawy i opłat')
        self.assertLess(items[0][1]['value_score'],50)
        self.assertTrue(items[0][1]['risks'])
        tiny=[(o,evaluate(o,cfg)) for o in offers[:5]]
        compare_prices(tiny,'phones')
        self.assertTrue(all(e['reference'] is None for _,e in tiny))

    def test_validation(self):
        for fields in [{'budget_max':'NaN'},{'category':'shoes'},{'query':''},{'budget_min':2000,'budget_max':1000},{'sources':[]}]:
            with self.subTest(fields=fields),self.assertRaises(ValueError):search(**fields)


class DatabaseTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.path=Path(self.temp.name)/'offers.sqlite'
    def tearDown(self):self.temp.cleanup()
    def test_migration_preserves_legacy_and_idempotent(self):
        with sqlite3.connect(self.path) as db:
            db.execute('CREATE TABLE offers(url TEXT PRIMARY KEY,source TEXT,title TEXT,price INTEGER,description TEXT,location TEXT,model INTEGER,battery INTEGER,score INTEGER,status TEXT,notes TEXT,first_seen TEXT,last_seen TEXT)')
            db.execute("INSERT INTO offers VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",('https://www.olx.pl/d/oferta/x-IDabc.html','OLX','iPhone 15 128GB',1200,'Bateria 90%','Warszawa',15,90,80,'ok','','2026-10-20T10:00:00+00:00','2026-10-21T10:00:00+00:00'))
        db.close()
        store=Store(self.path);Store(self.path)
        with store.connect() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM offers').fetchone()[0],1)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM app_searches').fetchone()[0],1)
        self.assertEqual(len(list((self.path.parent/'backups').glob('*.sqlite'))),2)
        self.assertEqual(store.listings(1)[0]['checked_at'],'2026-10-21T10:00:00+00:00')

    def test_dedup_price_changes_flags_and_search_histories(self):
        store=Store(self.path);cfg=search()
        one=store.create_search(cfg,'one');two=store.create_search(cfg,'two')
        a=listing();run=store.create_run(one['id'],cfg)
        self.assertEqual(store.save_results(one['id'],run,[(a,evaluate(a,cfg))]),(1,0))
        lid=store.listings(one['id'])[0]['id'];store.flags(one['id'],lid,{'favorite':True,'hidden':True})
        a.price=1100;a.url='https://www.olx.pl/d/oferta/zmiana-IDabc.html'
        run2=store.create_run(one['id'],cfg)
        self.assertEqual(store.save_results(one['id'],run2,[(a,evaluate(a,cfg))]),(0,1))
        values=store.listings(one['id']);self.assertEqual(len(values),1)
        self.assertTrue(values[0]['favorite']);self.assertTrue(values[0]['hidden'])
        self.assertEqual(len(store.price_history(lid)),2)
        self.assertEqual(store.listings(two['id']),[])
        self.assertEqual(store.listings(one['id'],run)[0]['price'],1200)

    def test_olx_identity_ignores_title_slug_and_tracking(self):
        self.assertEqual(stable_id('olx','https://www.olx.pl/d/oferta/stary-IDAbc12.html'),'Abc12')
        self.assertEqual(stable_id('olx','https://www.olx.pl/d/oferta/nowy-IDAbc12.html?x=1'),'Abc12')

    def test_identity_migration_merges_duplicates_preserving_flags_and_prices(self):
        store=Store(self.path);cfg=search();s=store.create_search(cfg,'migration')
        run=store.create_run(s['id'],cfg)
        with store.connect() as db:
            db.execute('DELETE FROM app_migrations WHERE version=2')
            for index in (1,2):
                o=listing(url=f'https://www.olx.pl/d/oferta/slug{index}-IDabc.html',price=1200-index*10)
                payload=json.dumps(o.to_dict());assessment=json.dumps(evaluate(o,cfg))
                lid=db.execute('INSERT INTO app_listings(source,external_id,url,payload,first_seen,last_seen) VALUES(?,?,?,?,?,?)',('olx',f'old{index}',o.url,payload,o.checked_at,o.checked_at)).lastrowid
                db.execute('INSERT INTO app_matches VALUES(?,?,?,?,?,?,?)',(s['id'],lid,run,assessment,1,index==1,index==2))
                db.execute('INSERT INTO app_run_results VALUES(?,?,?,?)',(run,lid,payload,assessment))
                db.execute('INSERT INTO app_price_history(listing_id,checked_at,price,run_id) VALUES(?,?,?,?)',(lid,o.checked_at,o.price,run))
        store=Store(self.path)
        results=store.listings(s['id'])
        self.assertEqual(len(results),1)
        self.assertTrue(results[0]['favorite']);self.assertTrue(results[0]['hidden'])
        self.assertEqual(len(store.price_history(results[0]['id'])),2)
        self.assertEqual(len(store.listings(s['id'],run)),1)


class ProviderTests(unittest.TestCase):
    def test_verified_category_filters(self):
        self.assertEqual(category_filter('consoles','PlayStation 5'),2268)
        self.assertEqual(category_filter('consoles','Xbox Series X'),2269)
        self.assertEqual(category_filter('monitors','Dell U2720Q'),1201)
        self.assertIsNone(category_filter('phones','Nieznany smartfon'))

    def test_olx_params_photo_and_state(self):
        item=from_json({'id':1,'url':'https://www.olx.pl/d/oferta/x-ID1.html','title':'iPhone 15 256GB',
          'params':[{'key':'price','value':{'value':1400,'currency':'PLN'}},{'key':'state','value':{'key':'used'}}],
          'photos':[{'link':'https://img.example/image;s={width}x{height}'}],
          'delivery':{'rock':{'active':True}}})
        self.assertEqual(item.price,1400);self.assertEqual(item.condition,'used');self.assertEqual(item.delivery,'shipping')
        self.assertIn('320x240',item.image_url);self.assertIsNone(item.total_cost)

    def test_allegro_generic_not_just_iphone(self):
        markup='<a href="/oferta/laptop" data-card-analytics-click="uuid"><h3>Dell Latitude 5420 16GB RAM</h3><img src="https://img.example/laptop.jpg"><div class="mlc-itembox__price__offer-price">1 499,99 zł</div><span>Stan: Używany</span></a>'
        offers=from_html(markup)
        self.assertEqual(len(offers),1);self.assertEqual(offers[0].price,1499.99)
        self.assertEqual(offers[0].title,'Dell Latitude 5420 16GB RAM')
        self.assertEqual(offers[0].condition,'used')
        with self.assertRaises(ValueError):from_html('<html>Access denied</html>')

    def test_allegro_fallback_keeps_title_and_shipping_out_of_device_price(self):
        markup = '''
            <article>
                <a href="/oferta/telefon"><h3>iPhone 15</h3></a>
                <del>1 499 zł</del>
                <span>1 299,50 zł</span>
                <div>Dostawa: <span>12 zł</span></div>
            </article>
        '''
        offer, = from_html(markup)
        self.assertEqual(offer.price, 1299.50)
        self.assertEqual(offer.shipping_cost, 12)
        self.assertIsNone(offer.total_cost)
        split_price = markup.replace('<span>1 299,50 zł</span>', '<div><span>1 299,50</span><span>zł</span></div>')
        self.assertEqual(from_html(split_price)[0].price, 1299.50)
        broken = markup.replace('<span>1 299,50 zł</span>', '')
        with self.assertRaises(ValueError):
            from_html(broken)

    def test_allegro_auction_only_page_finishes_with_no_fixed_price_offers(self):
        markup = '<article><a href="/oferta/telefon"><h3>iPhone 15</h3></a><span>Licytacja 1 299 zł</span></article>'
        with patch('market.providers.allegro_lokalnie.requests.Session') as session:
            session.return_value.__enter__.return_value.get.return_value.text = markup
            result = AllegroLokalnie().search(search(), lambda *args: None, {'allegro_respect_robots': False})
        self.assertEqual(result.status, 'ok')
        self.assertEqual(result.offers, [])
        broken = markup + '<article><a href="/oferta/inny"><h3>iPhone 15</h3></a></article>'
        with self.assertRaises(ValueError):
            from_html(broken)

    def test_required_total_uses_only_explicit_costs_from_portals(self):
        markup = '''
            <article><a href="/oferta/telefon"><h3>iPhone 15</h3></a>
                <span>1 290 zł</span><div>Darmowa dostawa</div>
                <div>Opłata dla kupującego: 9,99 zł</div>
            </article>
        '''
        olx_item = {'url': 'https://www.olx.pl/d/oferta/telefon-IDabc.html', 'title': 'iPhone 15',
                    'price': {'value': 1290, 'currency': 'PLN'}, 'delivery': {'rock': {'active': True}}}
        settings = search(require_total_known=True, budget_max=1300)
        for parse, complete, incomplete, expected in [
            (lambda html: from_html(html)[0], markup, markup.replace('Darmowa dostawa', 'Dostawa od 0 zł'), 1299.99),
            (from_json, {**olx_item, 'description': 'Wysyłka: 9,99 zł\nOpłata kupującego: 0 zł'},
             {**olx_item, 'description': '<p>Wysyłka: 9,99 zł</p>'}, 1299.99),
        ]:
            with self.subTest(input=complete):
                offer = parse(complete)
                self.assertEqual(offer.total_cost, expected)
                self.assertTrue(evaluate(offer, settings)['accepted'])
                self.assertFalse(evaluate(offer, search(require_total_known=True, budget_max=1299))['accepted'])
                unknown = parse(incomplete)
                self.assertIsNone(unknown.total_cost)
                self.assertIn('Nieznany koszt całkowity', evaluate(unknown, settings)['rejections'])

    def test_olx_keeps_budget_for_results_and_fetches_a_separate_unbounded_page(self):
        cfg = search(budget_max=1500)
        payload = {'url': 'https://www.olx.pl/d/oferta/telefon-IDabc.html', 'title': 'iPhone 15 128 GB',
                   'price': {'value': 1800, 'currency': 'PLN'}}
        with patch('market.providers.olx.requests.Session') as session, patch('market.providers.olx.time.sleep'):
            get = session.return_value.__enter__.return_value.get
            get.side_effect = [Mock(json=Mock(return_value={'data': []})),
                               Mock(json=Mock(return_value={'data': [payload]}))]
            result = OLX().search(cfg, lambda *args: None, {})
        normal, sample = [call.kwargs['params'] for call in get.call_args_list]
        self.assertEqual(normal['filter_float_price:to'], 1500)
        self.assertNotIn('filter_float_price:to', sample)
        self.assertNotIn('filter_float_price:from', sample)
        offer, = result.offers
        assessment = evaluate(offer, cfg)
        self.assertFalse(assessment['accepted'])
        self.assertTrue(assessment['comparable'])

        with patch('market.providers.olx.requests.Session') as session, patch('market.providers.olx.time.sleep'):
            get = session.return_value.__enter__.return_value.get
            get.side_effect = [Mock(json=Mock(return_value={'data': [{**payload, 'price': 1200}]})),
                               Mock(json=Mock(return_value=[]))]
            result = OLX().search(cfg, lambda *args: None, {})
        self.assertEqual(result.status, 'ok')
        self.assertEqual([offer.price for offer in result.offers], [1200])
        self.assertIn('Nie pobrano dodatkowej próby cen', result.message)

    def test_network_exception_does_not_raise_attribute_error(self):
        from curl_cffi.requests.exceptions import Timeout
        with patch('market.providers.olx.requests.Session') as factory:
            factory.return_value.__enter__.return_value.get.side_effect=Timeout('network timeout')
            result=OLX().search(search(),lambda *args:None,{'olx_pages_per_query':1})
        self.assertEqual(result.status,'unavailable')
        self.assertIn('network timeout',result.message)


class ServiceTests(unittest.TestCase):
    def test_reference_uses_recent_cycles_and_counts_each_listing_once(self):
        with tempfile.TemporaryDirectory() as folder:
            cfg = search(sources=['olx'])
            store = Store(Path(folder) / 'db.sqlite')
            current = store.create_search(cfg, 'Bieżące wyszukiwanie')['id']
            earlier = store.create_search(cfg, 'Poprzednie wyszukiwanie')['id']
            stamp = datetime.now(timezone.utc).replace(microsecond=0)

            def offer(identifier, price, days_ago=0):
                return listing(url=f'https://www.olx.pl/d/oferta/test-ID{identifier}.html',
                               external_id=identifier, price=price, condition='used',
                               checked_at=(stamp - timedelta(days=days_ago)).isoformat())

            def save_cycle(items, status):
                rid = store.create_run(earlier, cfg)
                store.save_results(earlier, rid, [(item, evaluate(item, cfg)) for item in items])
                store.update_run(rid, status=status, finished_at=items[0].checked_at)

            save_cycle([offer('a', 2500, 5), offer('b', 1600, 5), offer('c', 1700, 5),
                        offer('d', 1800, 5), offer('target', 1200, 5)], 'completed')
            save_cycle([offer('a', 1850, 2)], 'partial')
            target = offer('target', 1300)
            provider = Mock(search=Mock(return_value=SourceResult([target, offer('e', 1900)])))
            service = SearchService(store, folder, providers={'olx': provider})
            try:
                rid = service.trigger(current)
                self.wait_for(lambda: current not in service.running)
                snapshot = next(o for o in store.listings(current, rid) if o['external_id'] == 'target')
                reference = snapshot['evaluation']['reference']
                self.assertEqual(reference['n'], 5)
                self.assertEqual(reference['median'], 1800)
                self.assertCountEqual(reference['offer_ids'], ['olx:a', 'olx:b', 'olx:c', 'olx:d', 'olx:e'])
                self.assertEqual((reference['price_min'], reference['price_max']), (1600, 1900))
                self.assertEqual(reference['sample_from'], (stamp - timedelta(days=5)).isoformat())
                self.assertEqual(reference['sample_to'], stamp.isoformat())
            finally:
                service.stop()

    def test_reference_excludes_expired_and_incomparable_observations(self):
        with tempfile.TemporaryDirectory() as folder:
            cfg = search(sources=['olx'])
            store = Store(Path(folder) / 'db.sqlite')
            sid = store.create_search(cfg, 'Porównanie cen')['id']
            stamp = datetime.now(timezone.utc).replace(microsecond=0)

            def offer(identifier, *, days_ago=0, title='iPhone 15 128GB'):
                return listing(title, url=f'https://www.olx.pl/d/oferta/test-ID{identifier}.html',
                               external_id=identifier, condition='used',
                               checked_at=(stamp - timedelta(days=days_ago)).isoformat())

            older, recent = store.create_run(sid, cfg), store.create_run(sid, cfg)
            expired = offer('expired', days_ago=31)
            store.save_results(sid, older, [(expired, evaluate(expired, cfg))])
            store.update_run(older, status='completed', finished_at=expired.checked_at)
            fresh = [offer('a', days_ago=1), offer('b', days_ago=1), offer('c', days_ago=1), offer('d', days_ago=1),
                     offer('accessory', days_ago=1, title='Etui iPhone 15 128GB'),
                     offer('storage', days_ago=1, title='iPhone 15 256GB'),
                     offer('damage', days_ago=1, title='iPhone 15 128GB uszkodzony')]
            store.save_results(sid, recent, [(item, evaluate(item, cfg)) for item in fresh])
            store.update_run(recent, status='completed', finished_at=fresh[0].checked_at)

            target = offer('target')
            provider = Mock(search=Mock(return_value=SourceResult([target])))
            service = SearchService(store, folder, providers={'olx': provider})
            try:
                rid = service.trigger(sid)
                self.wait_for(lambda: sid not in service.running)
                snapshot, = store.listings(sid, rid)
                self.assertTrue(snapshot['evaluation']['accepted'])
                self.assertIsNone(snapshot['evaluation']['reference'])
            finally:
                service.stop()

    def wait_for(self, predicate):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(.01)
        self.fail('Przekroczono czas oczekiwania na stan harmonogramu')

    def test_scheduler_retries_sqlite_read_and_runs_due_search(self):
        provider = Mock(search=Mock(return_value=SourceResult()))
        with tempfile.TemporaryDirectory() as folder:
            app = create_app(Path(folder) / 'db.sqlite', providers={'olx': provider})
            client = app.test_client()
            store = app.extensions['store']
            service = app.extensions['search_service']
            sid = store.create_search(search(sources=['olx']), 'due', enabled=True)['id']
            attempts = []
            allow_read = threading.Event()
            read = store.searches

            def intermittent_read():
                attempts.append(time.monotonic())
                if len(attempts) == 1:
                    raise sqlite3.OperationalError('database is locked')
                if not allow_read.wait(5):
                    raise sqlite3.OperationalError('test timed out')
                return read()

            def cycle_completed():
                runs = store.runs(sid)
                return runs and runs[0]['status'] == 'completed' and sid not in service.running

            with patch.object(store, 'searches', side_effect=intermittent_read), \
                    patch('market.service.SCHEDULER_INTERVAL', .1), self.assertLogs(level='WARNING') as logs:
                try:
                    service.start()
                    self.wait_for(lambda: service.scheduler_status()['status'] == 'retrying')
                    response = client.get('/api/health')
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.json['status'], 'ok')
                    self.assertEqual(response.json['scheduler'], {'status': 'retrying', 'last_checked_at': None})
                    self.assertTrue(service.scheduler.is_alive())
                    allow_read.set()
                    self.wait_for(cycle_completed)
                    self.assertGreaterEqual(attempts[1] - attempts[0], .09)
                    state = client.get('/api/health').json['scheduler']
                    self.assertEqual(state['status'], 'running')
                    self.assertIsNotNone(state['last_checked_at'])
                finally:
                    allow_read.set()
                    service.stop()
                    service.scheduler.join(5)
            self.assertIn('database is locked', '\n'.join(logs.output))
            self.assertEqual(client.get('/api/health').json['scheduler']['status'], 'failed')

    def test_failed_submit_marks_cycle_and_keeps_retry_available(self):
        provider = Mock(search=Mock(return_value=SourceResult()))
        with tempfile.TemporaryDirectory() as folder:
            app = create_app(Path(folder) / 'db.sqlite', providers={'olx': provider})
            client = app.test_client()
            store = app.extensions['store']
            service = app.extensions['search_service']
            saved = store.create_search(search(sources=['olx']), 'due', enabled=True)
            sid = saved['id']
            url = f'/api/searches/{sid}/run'
            headers = {'X-Local-App': '1'}
            submit = service.pool.submit

            def reject_after_enqueue(*args):
                # Pula może wstawić zadanie do kolejki przed błędem uruchomienia wątku.
                submit(*args)
                raise RuntimeError('pool rejected')

            try:
                with patch.object(service.pool, 'submit', side_effect=reject_after_enqueue), \
                        self.assertLogs(level='ERROR'):
                    failed = client.post(url, headers=headers)
                self.assertEqual(failed.status_code, 503)
                self.assertIn('ponowić', failed.json['error'])
                self.assertNotIn(sid, service.running)
                self.assertEqual(store.search(sid)['next_run'], saved['next_run'])
                run, = store.runs(sid)
                self.assertEqual(run['status'], 'not_started')
                self.assertIsNotNone(run['finished_at'])
                self.assertEqual([s['status'] for s in run['sources']], ['not_started'])

                retry = client.post(url, headers=headers)
                self.assertEqual(retry.status_code, 202)
                rid = retry.json['run_id']
                self.assertNotEqual(rid, run['id'])
                self.wait_for(lambda: sid not in service.running)
                self.assertEqual(store.run(rid)['status'], 'completed')
                provider.search.assert_called_once()
            finally:
                service.stop()

    def test_simultaneous_manual_and_scheduled_trigger_share_a_cycle(self):
        with tempfile.TemporaryDirectory() as folder:
            release = threading.Event()

            class Provider:
                def search(self, *args):
                    release.wait(5)
                    return SourceResult()

            store = Store(Path(folder) / 'db.sqlite')
            service = SearchService(store, folder, providers={'olx': Provider()})
            sid = store.create_search(search(sources=['olx']), 'due', enabled=True)['id']
            barrier = threading.Barrier(2)

            def trigger(scheduled):
                barrier.wait(5)
                return service.trigger(sid, scheduled=scheduled)

            try:
                with ThreadPoolExecutor(max_workers=2) as callers:
                    manual = callers.submit(trigger, False)
                    automatic = callers.submit(trigger, True)
                    rid = manual.result(5)
                    self.assertEqual(rid, automatic.result(5))
                    self.assertEqual([r['id'] for r in store.runs(sid)], [rid])
                release.set()
                self.wait_for(lambda: sid not in service.running)
                self.assertEqual(store.run(rid)['status'], 'completed')
                self.assertIsNone(service.trigger(sid, scheduled=True))
                self.assertEqual([r['id'] for r in store.runs(sid)], [rid])
            finally:
                release.set()
                service.stop()

    def test_one_source_failure_keeps_other_source_and_summary(self):
        class Good:
            def search(self,*args):
                return SourceResult([listing(),listing()],fetched=2)
        class Bad:
            def search(self,*args):raise RuntimeError('source down')
        with tempfile.TemporaryDirectory() as folder:
            store=Store(Path(folder)/'db.sqlite');cfg=search();s=store.create_search(cfg,'source independence')
            service=SearchService(store,folder,providers={'olx':Good(),'allegro_lokalnie':Bad()})
            rid=service.trigger(s['id'])
            deadline=time.monotonic()+5
            while s['id'] in service.running and time.monotonic()<deadline:time.sleep(.02)
            result=store.run(rid)
            self.assertEqual(result['status'],'partial');self.assertEqual(result['total'],1)
            self.assertEqual(result['accepted'],1)
            self.assertTrue((Path(folder)/result['summary_path']).exists())
            self.assertEqual(len(store.listings(s['id'])),1)
            service.stop()

    def test_monitor_runs_without_gui_and_pauses(self):
        class Good:
            def search(self,*args):return SourceResult([listing()],fetched=1)
        with tempfile.TemporaryDirectory() as folder:
            store=Store(Path(folder)/'db.sqlite');s=store.create_search(search(sources=['olx']),'monitor',enabled=True)
            service=SearchService(store,folder,providers={'olx':Good()})
            service.start()
            deadline=time.monotonic()+5
            while not store.runs(s['id']) and time.monotonic()<deadline:time.sleep(.02)
            while s['id'] in service.running and time.monotonic()<deadline:time.sleep(.02)
            self.assertTrue(store.runs(s['id']))
            store.update_search(s['id'],{'enabled':False})
            self.assertFalse(store.search(s['id'])['enabled'])
            service.stop()


class APITests(unittest.TestCase):
    def test_panel_status_reports_progress_without_loading_offers_or_history(self):
        with tempfile.TemporaryDirectory() as folder:
            app = create_app(Path(folder) / 'db.sqlite')
            store, service = (app.extensions[key] for key in ('store', 'search_service'))
            self.addCleanup(service.stop)
            cfg = search(sources=['olx'])
            sid = store.create_search(cfg, 'Monitoring')['id']
            completed = store.create_run(sid, cfg)
            store.update_run(completed, status='completed')
            for _ in range(25):
                store.create_run(sid, cfg)
            active = store.create_run(sid, cfg)
            service.running[sid] = active
            store.source_update(active, 'olx', 'running', 'Strona 2', fetched=40)
            client = app.test_client()

            with patch.object(store, 'listings', side_effect=AssertionError('Odczyt ofert')), \
                    patch.object(store, 'runs', side_effect=AssertionError('Odczyt historii')), \
                    patch.object(store, 'searches', side_effect=AssertionError('Odczyt panelu bocznego')):
                response = client.get(f'/api/panel/status?search={sid}')
                self.assertEqual(response.status_code, 200)
                state = response.json
                self.assertEqual(response.headers['Cache-Control'], 'no-store')
                self.assertEqual(state['latest']['id'], completed)
                self.assertEqual(state['active']['id'], active)
                self.assertEqual(state['active']['sources'][0]['fetched'], 40)
                self.assertNotIn('offers', state)
                self.assertNotIn('runs', state)
                self.assertLess(len(response.data), 3500)
                store.source_update(active, 'olx', 'running', 'Strona 3', fetched=60)
                progress = client.get(f'/api/panel/status?search={sid}').json
                self.assertEqual(progress['active']['sources'][0]['fetched'], 60)
                self.assertEqual(progress['offers_version'], state['offers_version'])
                store.update_run(active, status='completed')
                done = client.get(f'/api/panel/status?search={sid}').json
                self.assertEqual(done['latest']['id'], active)
                self.assertNotEqual(done['offers_version'], progress['offers_version'])

    def test_older_runs_and_filtered_offers_can_be_paged(self):
        with tempfile.TemporaryDirectory() as folder:
            app = create_app(Path(folder) / 'db.sqlite')
            store = app.extensions['store']
            self.addCleanup(app.extensions['search_service'].stop)
            cfg = search(sources=['olx'])
            sid = store.create_search(cfg, 'Historia')['id']
            original = store.create_run(sid, cfg)
            items = []
            for name, price in [('Łódź A', 1300), ('Łódź B', 1200), ('Łódź C', 1450), ('Warszawa', 1100)]:
                offer = listing(title=f'iPhone 15 128 GB {name}', price=price,
                                url=f'https://www.olx.pl/d/oferta/test-ID{price}.html')
                items.append((offer, evaluate(offer, cfg)))
            store.save_results(sid, original, items)
            store.update_run(original, status='completed')
            for _ in range(101):
                latest = store.create_run(sid, cfg)
            store.update_run(latest, status='completed')
            client = app.test_client()
            base = f'/api/searches/{sid}'

            page = client.get(f'{base}/history?limit=100').json
            self.assertEqual(len(page['runs']), 100)
            older = client.get(f'{base}/history?before={page["next_before"]}&limit=100').json
            self.assertEqual([row['id'] for row in older['runs']], [original + 1, original])
            self.assertIsNone(older['next_before'])
            self.assertEqual(client.get(f'{base}/offers').json['offers'], [])

            query = f'{base}/offers?limit=2&sort=price&q=ŁÓDŹ'
            first = client.get(query + '&older=1').json
            self.assertEqual([offer['price'] for offer in first['offers']], [1200, 1300])
            self.assertEqual(first['total'], 3)
            last = client.get(query + f'&older=1&offset={first["next_offset"]}').json
            self.assertEqual([offer['price'] for offer in last['offers']], [1450])
            self.assertEqual(last['version'], first['version'])
            self.assertIsNone(last['next_offset'])
            snapshot = client.get(query + f'&run={original}').json
            self.assertEqual(snapshot['offers'], first['offers'])
            first_id = first['offers'][0]['id']
            store.flags(sid, first_id, {'hidden': True, 'favorite': True})
            self.assertNotEqual(client.get(query + '&older=1').json['version'], first['version'])
            favorites = client.get(query + '&favorite=1&hidden=1').json
            self.assertEqual([offer['id'] for offer in favorites['offers']], [first_id])

    def test_results_history_and_export_use_the_selected_observation(self):
        with tempfile.TemporaryDirectory() as folder:
            app = create_app(Path(folder) / 'db.sqlite')
            self.addCleanup(app.extensions['search_service'].stop)
            client = app.test_client()
            store = app.extensions['store']
            first_settings = search(budget_max=1500)
            second_settings = search(budget_max=1700)
            first = store.create_search(first_settings, 'Pierwsze wyszukiwanie')['id']
            second = store.create_search(second_settings, 'Drugie wyszukiwanie')['id']
            first_checked = '2026-11-01T10:00:00+00:00'
            second_checked = '2026-11-01T11:00:00+00:00'
            later_checked = '2026-11-01T12:00:00+00:00'

            def save_observation(sid, run_id, settings, price, checked_at):
                offer = listing(price=price, checked_at=checked_at)
                store.save_results(sid, run_id, [(offer, evaluate(offer, settings))])
                store.update_run(run_id, status='completed', finished_at=checked_at)

            first_run = store.create_run(first, first_settings)
            save_observation(first, first_run, first_settings, 1200, first_checked)
            second_run = store.create_run(second, second_settings)
            save_observation(second, second_run, second_settings, 1800, second_checked)

            first_url = f'/api/searches/{first}'
            second_url = f'/api/searches/{second}'
            live = client.get(f'{first_url}/results').json['offers'][0]
            self.assertEqual(live['price'], 1200)
            self.assertEqual(live['checked_at'], first_checked)
            self.assertTrue(live['evaluation']['accepted'])
            self.assertIsNone(live['price_change'])
            self.assertEqual(live['last_run_id'], first_run)
            lid = live['id']

            other = client.get(f'{second_url}/results').json['offers'][0]
            self.assertEqual(other['id'], lid)
            self.assertEqual(other['price'], 1800)
            self.assertEqual(other['checked_at'], second_checked)
            self.assertFalse(other['evaluation']['accepted'])
            self.assertEqual(other['price_change'], 600)

            def export_rows(url):
                response = client.get(url)
                self.assertEqual(response.status_code, 200)
                return list(csv.DictReader(io.StringIO(response.data.decode('utf-8-sig')), delimiter=';'))

            first_export = export_rows(f'{first_url}/export.csv')
            self.assertEqual(len(first_export), 1)
            self.assertEqual(float(first_export[0]['Cena PLN']), 1200)
            self.assertEqual(first_export[0]['Sprawdzono'], first_checked)
            self.assertEqual(export_rows(f'{second_url}/export.csv'), [])

            # Kolejność utworzenia cykli może się różnić od kolejności zapisu.
            # Obie obserwacje mieszczą się w tej samej sekundzie.
            overlapping_run = store.create_run(second, second_settings)
            later_run = store.create_run(first, first_settings)
            save_observation(first, later_run, first_settings, 1300, later_checked)
            save_observation(second, overlapping_run, second_settings, 1600, later_checked)

            self.assertEqual(client.get(f'{first_url}/results?run={first_run}').json['offers'][0], live)
            self.assertEqual(client.get(f'{second_url}/results?run={second_run}').json['offers'][0], other)
            latest = client.get(f'{first_url}/results').json['offers'][0]
            self.assertEqual(latest['price'], 1300)
            self.assertEqual(latest['checked_at'], later_checked)
            self.assertEqual(latest['price_change'], -500)
            self.assertEqual(export_rows(f'{first_url}/export.csv?run={first_run}'), first_export)

            prices_url = f'/api/offers/{lid}/prices'
            self.assertEqual([p['price'] for p in client.get(f'{prices_url}?run={first_run}').json], [1200])
            self.assertEqual([p['price'] for p in client.get(f'{prices_url}?run={later_run}').json], [1200, 1800, 1300])

    def test_health_reports_persisted_pause_and_keeps_manage_contract(self):
        import os
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'db.sqlite'
            Store(path).setting('monitoring_paused', True)
            app = create_app(path, start_scheduler=True, providers={})
            service = app.extensions['search_service']
            try:
                client = app.test_client()
                response = client.get('/api/health')
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json['status'], 'ok')
                self.assertEqual(response.json['pid'], os.getpid())
                self.assertEqual(response.json['root'], str(Path(__file__).resolve().parents[1]))
                self.assertTrue(response.json['monitoring_paused'])
                self.assertEqual(response.json['scheduler'], {'status': 'paused', 'last_checked_at': None})
                self.assertIn(b'id="schedulerLabel"', client.get('/').data)
            finally:
                service.stop()
                service.scheduler.join(5)

    def test_validation_local_protection_and_multiple_searches(self):
        with tempfile.TemporaryDirectory() as folder:
            app=create_app(Path(folder)/'db.sqlite');client=app.test_client();h={'X-Local-App':'1'}
            self.assertEqual(client.get('/').status_code,200)
            self.assertEqual(client.post('/api/searches',json={'settings':search()}).status_code,403)
            self.assertEqual(client.post('/api/searches',json={'settings':{'query':'a'}},headers=h).status_code,400)
            ids=[]
            for query in ('iPhone 15','Pixel 8'):
                response=client.post('/api/searches',json={'settings':search(query=query)},headers=h)
                self.assertEqual(response.status_code,201);ids.append(response.get_json()['id'])
            self.assertNotEqual(*ids)
            self.assertEqual(client.get('/api/bootstrap',headers={'Host':'external.example'}).status_code,403)
            app.extensions['search_service'].stop()


if __name__=='__main__':unittest.main()
