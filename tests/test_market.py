import copy
import json
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch

from app import create_app
from market.analysis import extract_specs, evaluate, comparison_key, compare_prices
from market.database import Store
from market.models import Listing, money, validate_search, canonical_url, stable_id
from market.providers.base import SourceResult
from market.providers.olx import from_json, OLX, category_filter
from market.providers.allegro_lokalnie import from_html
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

    def test_network_exception_does_not_raise_attribute_error(self):
        from curl_cffi.requests.exceptions import Timeout
        with patch('market.providers.olx.requests.Session') as factory:
            factory.return_value.__enter__.return_value.get.side_effect=Timeout('network timeout')
            result=OLX().search(search(),lambda *args:None,{'olx_pages_per_query':1})
        self.assertEqual(result.status,'unavailable')
        self.assertIn('network timeout',result.message)


class ServiceTests(unittest.TestCase):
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
