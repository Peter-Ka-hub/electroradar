# ElectroRadar — lokalna wyszukiwarka elektroniki

Działająca aplikacja Python + Flask + SQLite z panelem w przeglądarce. Obsługuje telefony, laptopy, konsole i monitory. Nie wymaga płatnych usług, klucza AI ani Telegrama.

## Uruchomienie

Wymagany Python 3.10 lub nowszy. Z folderu projektu:

```bash
cd /Users/piotrkaminski/Developer/04-experiments/iphone_okazje_bot
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python manage.py start
```

Panel: **http://127.0.0.1:8765**. Aplikacja nasłuchuje wyłącznie na komputerze lokalnym.

```bash
.venv/bin/python manage.py status
.venv/bin/python manage.py stop
```

Start w otwartym terminalu (Ctrl+C zatrzymuje proces): `./start_mac_linux.sh` lub `.venv/bin/python app.py`. Skrypt `start_windows.bat` przygotowuje środowisko i uruchamia panel na Windows. Polecenia zarządzające na Windows wykonuj przez `.venv\Scripts\python.exe manage.py start|status|stop`. Testy procesu i GUI przeprowadzono na macOS; launcher Windows nie był sprawdzony na Windows.

Log procesu: `storage/app.log`. PID: `storage/app.pid`. Druga instancja na tym samym porcie nie uruchamia drugiego harmonogramu. `manage.py start` sprawdza, czy nadal działa poprzedni `bot.py --loop`, i w takim przypadku odmawia uruchomienia równoległego monitoringu.

## Korzystanie z panelu

1. Kliknij **Nowe wyszukiwanie**, wybierz kategorię i wpisz produkt.
2. Ustaw budżet, stan, lokalizację, dostawę oraz portale. Dokładna lokalizacja i wymagany stan/dostawa eliminują oferty, które nie potwierdzają tych danych.
3. Dodaj obowiązkowe parametry z operatorami równe/zawiera/minimum/maksimum. Brak wymaganego parametru eliminuje ofertę. Preferencje jedynie wpływają na kolejność.
4. Wpisz alternatywy, jeśli dopuszczasz inne produkty: np. `iPhone 15 Pro, iPhone 15 Plus`. Samo `iPhone 15` oznacza model podstawowy. Parametry i ceny wariantów są porównywane osobno.
5. **Szukaj teraz** uruchamia jednorazowe wyszukiwanie. **Zapisz i monitoruj** zapisuje niezależne ustawienia i włącza cykliczne sprawdzanie (od 5 minut).
6. Zatrzymuj i wznawiaj wybrane wyszukiwanie przyciskiem nad wynikami. Przycisk na dole bocznego panelu wstrzymuje/wznawia cały harmonogram. Zatrzymanie monitoringu nie urywa już rozpoczętych zapytań.

Lista zawiera zdjęcia, rozpoznane parametry, cenę, źródło, lokalizację, datę sprawdzenia, wyjaśnienie oceny i link. Dostępne są filtry, sortowanie, ulubione, ukrywanie, historia ceny i eksport CSV. Zaznacz od 2 do 4 ofert i kliknij **Porównaj**. Zakładka **Historia wyszukiwań** udostępnia migawki poprzednich cykli oraz podsumowania Markdown. **Stan portali** pokazuje postęp i błędy każdego źródła.

Domyślnie widoczne są wyniki ostatniego zakończonego cyklu. Opcja **Starsze wyniki** pozwala wrócić do wcześniejszych ofert. Lista ofert i historia cykli mają przyciski do pobierania kolejnych stron. Panel sprawdza postęp co cztery sekundy i pobiera listę ofert ponownie po zmianie wyników lub filtrów. Zmiana kryteriów wymaga nowego wyszukiwania. Ulubione i ukryte oferty są przypisane do danego wyszukiwania.

Monitoring działa bez otwartej karty, gdy działa proces aplikacji i komputer nie śpi. Stan zapisanych wyszukiwań oraz globalne wstrzymanie są zachowane po restarcie. Nie dodano automatycznego uruchamiania po włączeniu komputera.

## Portale — stan zweryfikowany 27.10.2026

| Portal | Stan | Zakres / ograniczenie |
| --- | --- | --- |
| OLX | Działa | Publiczny JSON przez curl_cffi z profilem Chrome; cena i stan z parametrów, zdjęcia, opisy, lokalizacja. Kilka stron na frazę, niezależny odczyt każdego źródła. |
| Allegro Lokalnie | Działa | Publiczny HTML kart wyszukiwania. Jedna strona na frazę. Pełny opis sprzedawcy nie jest pobierany; stan, lokalizacja i koszty bywają nieznane. |
| Allegro | Niedostępny | Test publicznej listy zwrócił HTTP 403. Oficjalny dostęp do API ofert nie jest skonfigurowany; nie używamy fikcyjnego adaptera ani danych demonstracyjnych. |
| Vinted | Niedostępny | Testowany endpoint katalogu zwrócił HTTP 404 i HTML zamiast JSON; brak potwierdzonej niezawodnej integracji bez sesji konta. |

Każdy portal ma osobny moduł w `market/providers/`. Rejestr adapterów i wspólny `Listing` pozwalają dodać nowe źródło bez zmiany panelu i bazy. Błędy pobierania są widoczne w panelu; działające źródła nadal dostarczają wyniki. Dostęp może się zmienić po stronie portali, dlatego każdy cykl zapisuje własny stan źródeł.

Zachowano `olx_respect_robots: false` z wcześniejszej konfiguracji. Dla Allegro Lokalnie kontrola robots.txt pozostaje włączona. Skrypt nie loguje się do kont i nie rozwiązuje CAPTCHA.

## Jak działa ocena

- Wymagania obowiązkowe: budżet, produkt lub wskazane alternatywy, stan, lokalizacja, dostawa, wykluczenia i określone parametry. Domyślnie odrzucane są jawne uszkodzenia, blokady aktywacji, akcesoria, pudełka, części, usługi i oferty podające ratę zamiast ceny zakupu.
- Preferencje: dopasowanie opcjonalnych fraz, oddzielone od wymagań.
- Ryzyka i kompletność: brak danych jest nieznany, a nie zerem ani potwierdzeniem dobrego stanu. Naprawy, słaba bateria i podejrzanie niska cena są pokazane oddzielnie.
- Opłacalność: mediana co najmniej **pięciu innych** unikalnych ofert o tej samej rozpoznanej konfiguracji i stanie. Próba obejmuje bieżący cykl oraz najnowszą obserwację każdego ogłoszenia z ostatnich 30 dni dla danej kategorii i wybranych portali. Może zawierać ceny poza budżetem i pochodzić z innych zapisanych wyszukiwań. OLX pobiera też po jednej stronie na frazę bez limitu budżetu. Panel pokazuje podstawę, liczebność, daty i zakres cen próby. Dla laptopów wymagany jest dokładny CPU, RAM, dysk, GPU, ekran i model, dla monitorów model, przekątna, rozdzielczość, Hz i matryca, dla konsol wersja, pamięć i liczba padów, a dla telefonów model i pamięć. Nieznana konfiguracja albo stan wyłącza automatyczną cenę odniesienia.
- Koszt całkowity jest znany, gdy w odczytanych danych są cena urządzenia, koszt dostawy i opłaty kupującego. Opisy OLX i karty Allegro Lokalnie mogą podawać obie kwoty, lecz część ofert pokazuje je dopiero przy zakupie. Opcja wymagania znanego kosztu całkowitego odrzuca oferty bez tych danych. Podstawa porównania cen wskazuje, czy uwzględnia koszty.

Rozpoznawanie jest deterministyczne i oparte na tekście oraz polach portali. Nie jest pełnym katalogiem wszystkich modeli. Nie analizuje zdjęć, IMEI, numerów seryjnych ani autentyczności deklaracji. Nie rozstrzyga każdej niejednoznacznej negacji w opisie. Nie ma pełnego skanu wszystkich stron ani potwierdzenia, że ogłoszenie wciąż jest dostępne poza ostatnim sprawdzeniem.

## Dane i zgodność z poprzednim projektem

- Baza pozostaje w **`storage/oferty.sqlite`**. Tabela `offers` i oryginalne dane nie są usuwane ani nadpisywane przez panel.
- Migracje wersjonowane w `app_migrations` tworzą nowe tabele `app_*` transakcyjnie. Przed migracją danych powstają kopie SQLite w `storage/backups/`.
- Dotychczasowe oferty są importowane jako historyczny cykl starego wyszukiwania. Oryginalne daty pozostają zachowane. Model może zostać ponownie rozpoznany według nowych zasad.
- Deduplikacja używa identyfikatora ogłoszenia i kanonicznego URL. Zmiana tytułu i adresu opisowego OLX nie tworzy nowej oferty. Zmiany ceny, dostawy lub opłat zapisujemy w `app_price_history`; historia cykli zachowuje migawki ofert i ocen.
- Wszystkie wcześniejsze pliki w `storage/podsumowania/` pozostają na miejscu. Nowe podsumowania trafiają do **`storage/podsumowania/wyszukiwanie-ID/`**, osobno dla każdego wyszukiwania.
- Poprzedni `bot.py` oraz jego testy są zachowane. Nie uruchamiaj jego pętli równolegle z panelem. Naprawiono w nim obsługę błędów curl_cffi.

Kategorie i ich pola opisuje `market/models.py`; rozpoznawanie, wymagania i porównywanie cen znajdują się w `market/analysis.py`; zapis i migracje w `market/database.py`; niezależne zadania i harmonogram w `market/service.py`. Frontend to zwykły HTML/CSS/JS, bez Node.js i procesu budowania.

## Testy

```bash
.venv/bin/python -m unittest discover -s tests -v
node --test tests/test_panel.js
```

Testy obejmują rozpoznawanie modeli i konfiguracji czterech kategorii, wymagania i preferencje, ceny z groszami, nieznane koszty, wykrywanie akcesoriów/uszkodzeń/rat, minimalną próbę do mediany, niskie ceny, deduplikację, migracje i kopie, historię cen i wyników, zachowanie ulubionych, niezależność wyszukiwań, awarię jednego źródła, monitoring bez GUI oraz lokalne API.
