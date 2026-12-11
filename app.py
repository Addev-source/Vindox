#!/usr/bin/env python3
"""Vindox — wyszukiwarka ofert z drugiej ręki w JEDNYM pliku.
OLX, Vinted, Allegro Lokalnie, Sprzedajemy.pl. Czysty Python stdlib.
Start: python3 app.py (port z env PORT, domyślnie 8000)
"""
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs


# ===== vindox/models.py =====
from dataclasses import dataclass, field, asdict


@dataclass
class Offer:
    source: str            # olx | vinted | allegro | sprzedajemy
    offer_id: str
    title: str
    price: float           # PLN
    url: str
    image: str | None = None
    city: str | None = None
    region: str | None = None      # województwo
    country: str | None = None     # np. "Polska"; None = nieustalone
    created_at: str | None = None  # ISO 8601
    price_with_protection: float | None = None
    seller_reviews: int | None = None
    seller_stars: float | None = None   # 0-5
    description: str | None = None
    legitimacy: dict | None = None
    duplicate: bool = False
    phrase: str | None = None

    @property
    def key(self):
        return f"{self.source}:{self.offer_id}"

    def to_dict(self):
        d = asdict(self)
        d["key"] = self.key
        return d

# ===== vindox/sources.py =====
"""Skanery publicznych wyszukiwarek: OLX, Vinted, Allegro Lokalnie,
Sprzedajemy.pl. Bez logowania, bez omijania zabezpieczeń: zwykłe
zapytania HTTP z przeglądarkowym User-Agentem, cache i limitem
częstotliwości per host. Błąd jednego źródła nie blokuje pozostałych.
"""
import html as html_mod
import http.cookiejar
import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request


UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")


class SourceError(Exception):
    pass


class Http:
    """GET z cache (5 min) i minimalnym odstępem per host. Thread-safe."""

    def __init__(self, delay_s=0.05, cache_ttl_s=300):
        self.delay_s = delay_s
        self.cache_ttl_s = cache_ttl_s
        self._cache = {}
        self._last = {}
        self._lock = threading.Lock()
        cj = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(cj))

    def get(self, url, accept="application/json"):
        now = time.time()
        with self._lock:
            hit = self._cache.get(url)
            if hit and now - hit[0] < self.cache_ttl_s:
                return hit[1]
            host = urllib.parse.urlparse(url).netloc
            wait = self.delay_s - (now - self._last.get(host, 0))
            self._last[host] = now + max(0, wait)
        if wait > 0:
            time.sleep(wait)
        req = urllib.request.Request(url, headers={
            "User-Agent": UA, "Accept": accept,
            "Accept-Language": "pl-PL,pl;q=0.9",
        })
        try:
            with self.opener.open(req, timeout=12) as r:
                body = r.read().decode("utf-8", "ignore")
        except urllib.error.HTTPError as e:
            raise SourceError(f"HTTP {e.code} ({host})") from e
        except Exception as e:
            raise SourceError(f"błąd sieci: {e}") from e
        with self._lock:
            self._cache[url] = (time.time(), body)
        return body


# ---------------- OLX ----------------

def parse_olx_json(payload):
    offers = []
    for item in payload.get("data", []):
        price = None
        for p in item.get("params", []):
            if p.get("key") == "price":
                price = (p.get("value") or {}).get("value")
        if price is None:
            continue
        image = None
        photos = item.get("photos") or []
        if photos:
            link = photos[0].get("link", "")
            image = link.replace("{width}", "400").replace("{height}", "300") or None
        loc = item.get("location") or {}
        offers.append(Offer(
            source="olx", offer_id=str(item.get("id")),
            title=(item.get("title") or "").strip(), price=float(price),
            url=item.get("url", ""), image=image,
            city=(loc.get("city") or {}).get("name"),
            region=(loc.get("region") or {}).get("name"),
            country="Polska",
            created_at=item.get("created_time")))
    return offers


def fetch_olx(http, query, limit=50):  # OLX API: limit > 50 = HTTP 400
    params = urllib.parse.urlencode({"offset": 0, "limit": limit, "query": query})
    body = http.get(f"https://www.olx.pl/api/v1/offers/?{params}")
    try:
        return parse_olx_json(json.loads(body))
    except (ValueError, AttributeError) as e:
        raise SourceError(f"OLX: nieoczekiwana odpowiedź ({e})") from e


# ---------------- Vinted ----------------

_IMG_RE = re.compile(
    r'<img src="([^"]+)" alt="([^"]+)"[^>]*'
    r'data-testid="product-item-id-(\d+)--image--img"')
_PRICE_RE = re.compile(r"(\d+(?:[.,]\d+)?)\s*zł")


def parse_vinted_html(page):
    offers, seen = [], set()
    for image, alt, item_id in _IMG_RE.findall(page):
        if item_id in seen:
            continue
        seen.add(item_id)
        alt = html_mod.unescape(alt)
        prices = _PRICE_RE.findall(alt)
        if not prices:
            continue
        title = alt.split(", marka:")[0].split(", stan:")[0].strip()
        offers.append(Offer(
            source="vinted", offer_id=item_id, title=title,
            price=float(prices[0].replace(",", ".")),
            price_with_protection=(float(prices[1].replace(",", "."))
                                   if len(prices) > 1 else None),
            url=f"https://www.vinted.pl/items/{item_id}",
            image=html_mod.unescape(image)))
    return offers


def fetch_vinted(http, query):
    # publiczna strona główna ustawia anonimowe ciasteczka sesji
    http.get("https://www.vinted.pl/", accept="text/html")
    params = urllib.parse.urlencode({"search_text": query})
    page = http.get(f"https://www.vinted.pl/catalog?{params}", accept="text/html")
    offers = parse_vinted_html(page)
    if not offers:
        raise SourceError("Vinted: brak ofert w odpowiedzi "
                          "(możliwa blokada albo pusta fraza)")
    return offers


# ---------------- Allegro Lokalnie / Sprzedajemy (JSON-LD) ----------------

_LD_RE = re.compile(
    r'<script type="application/ld\+json"[^>]*>(.*?)</script>', re.S)


def _ld_items(page):
    items = []
    for m in _LD_RE.finditer(page):
        try:
            data = json.loads(html_mod.unescape(m.group(1)))
        except ValueError:
            continue
        if isinstance(data, dict) and data.get("@type") == "ItemList":
            for entry in data.get("itemListElement", []):
                items.append(entry.get("item", entry))
    return items


def _visible_text(page):
    text = re.sub(r"<script.*?</script>", " ", page, flags=re.S)
    text = re.sub(r"<[^>]+>", " ", text)
    return html_mod.unescape(re.sub(r"\s+", " ", text))


def parse_allegro_html(page):
    text = _visible_text(page)
    offers = []
    for item in _ld_items(page):
        url = item.get("url", "")
        price = (item.get("offers") or {}).get("price")
        if not url or price is None:
            continue
        image = item.get("image") or {}
        if isinstance(image, dict):
            image = image.get("url") or image.get("contentUrl")
        # miasto jest w karcie HTML po „Sprzedający: ... <Miasto>”
        city = None
        idx = text.find(item.get("name", ""))
        if idx >= 0:
            m = re.search(r"Sprzedający: (?:osoba prywatna|firma)\s+"
                          r"([A-ZĄĆĘŁŃÓŚŹŻ][\wąćęłńóśźżĄĆĘŁŃÓŚŹŻ -]{1,40}?)"
                          r"\s+(?:Promowane|Kup teraz|[A-ZĄĆĘŁŃÓŚŹŻ])",
                          text[idx:idx + 600])
            if m:
                city = m.group(1).strip()
        offers.append(Offer(
            source="allegro", offer_id=url.rstrip("/").rsplit("-", 1)[-1],
            title=(item.get("name") or "").strip(), price=float(price),
            url=url, image=image, city=city, country="Polska"))
    return offers


def fetch_allegro(http, query):
    q = urllib.parse.quote(query)
    page = http.get(f"https://allegrolokalnie.pl/oferty/q/{q}", accept="text/html")
    offers = parse_allegro_html(page)
    if not offers:
        raise SourceError("Allegro Lokalnie: brak ofert w odpowiedzi")
    return offers


def parse_sprzedajemy_html(page):
    offers = []
    for item in _ld_items(page):
        url = item.get("url", "")
        if not url or item.get("price") is None:
            continue
        # slug: ...-<miasto>-4-<hash>-nr<id>
        m = re.search(r"-([a-z0-9-]+)-4-[0-9a-f]+-nr(\d+)$", url)
        # miasto to ostatni człon sluga (ew. dwuwyrazowe znane miasto)
        city = None
        if m:
            parts = m.group(1).split("-")
            two = "-".join(parts[-2:]) if len(parts) > 1 else ""
            city = (two if two in _TWO_WORD_CITIES else parts[-1])
            city = city.replace("-", " ").title()
        offers.append(Offer(
            source="sprzedajemy",
            offer_id=m.group(2) if m else url,
            title=(item.get("name") or "").strip(),
            price=float(item["price"]), url=url,
            image=item.get("image"), city=city, country="Polska"))
    return offers


def fetch_sprzedajemy(http, query):
    params = urllib.parse.urlencode({"inp_text": query})
    page = http.get(f"https://sprzedajemy.pl/szukaj?{params}", accept="text/html")
    offers = parse_sprzedajemy_html(page)
    if not offers:
        raise SourceError("Sprzedajemy.pl: brak ofert w odpowiedzi")
    return offers


_TWO_WORD_CITIES = {
    "nowy-sacz", "bielsko-biala", "gorzow-wielkopolski", "ruda-slaska",
    "dabrowa-gornicza", "jastrzebie-zdroj", "ostrow-wielkopolski",
    "tomaszow-mazowiecki", "kedzierzyn-kozle", "siemianowice-slaskie",
    "piekary-slaskie", "zielona-gora", "nowa-sol", "starogard-gdanski",
    "ostrowiec-swietokrzyski", "wodzislaw-slaski", "skarzysko-kamienna",
}

SOURCES = {
    "olx": fetch_olx,
    "vinted": fetch_vinted,
    "allegro": fetch_allegro,
    "sprzedajemy": fetch_sprzedajemy,
}
SOURCE_LABELS = {"olx": "OLX", "vinted": "Vinted",
                 "allegro": "Allegro Lokalnie", "sprzedajemy": "Sprzedajemy.pl"}

# ===== vindox/relevance.py =====
"""Trafność ofert względem frazy użytkownika.

Źródła (zwłaszcza Vinted) zwracają wyniki OR: „rower miejski” daje
plecaki miejskie i kaski rowerowe, „ps5” daje stojaki i gry, a
„konsola PlayStation 5” także PS2/PS3/PS4. Ten moduł filtruje tytuły
lokalnie, zanim policzymy medianę:

1. AND: każde słowo frazy musi wystąpić w tytule, z polską odmianą
   (miejski/miejskiego, rower/roweru — ale NIE rowerowy, bo to
   przymiotnik od akcesorium) i bez znaków diakrytycznych.
2. Akcesoria (stojak, etui, gra, pad itd.) odpadają, chyba że
   użytkownik sam ich szuka albo są dodatkiem w zestawie
   („PS5 + pad”, „rower z koszykiem”).
3. Wersja/model: fraza z wersją (ps5, PlayStation 5, iPhone 12)
   odrzuca oferty z inną wersją (PS4, iPhone 13); synonimy
   ps5 = playstation 5.
"""
import re
import unicodedata

# słowa generyczne: w tytule często ich nie ma („PS5” bez „konsola”)
OPTIONAL_WORDS = {"konsola", "telefon", "smartfon", "smartphone",
                  "urzadzenie", "sprzet"}
STOPWORDS = {"do", "na", "z", "ze", "w", "i", "oraz", "dla", "the"}

# rdzenie akcesoriów: dopasowanie prefiksowe po normalizacji
ACCESSORY_STEMS = (
    "stojak", "etui", "pokrow", "uchwyt", "ladowark", "kabel", "kabl",
    "obudow", "nakladk", "folia", "foli", "szklo", "szkla", "pad",
    "kontroler", "joystick", "zasilacz", "adapter", "przejsciowk",
    "futeral", "case", "cover", "stand", "holder", "mount", "wieszak",
    "podstawk", "wentylator", "chlodzen", "naklejk", "bateria",
    "akumulator", "wyswietlacz", "sluchawk", "torba", "plecak",
    # rowerowe i podobne drobiazgi
    "kask", "dzwonek", "lampka", "blotnik", "bagaznik", "siodelk",
    "opona", "detka", "lancuch", "pedal", "kierownic", "koszyk",
    "sakwa", "pompka", "zapiec", "blokada", "licznik", "bidon",
    "rekawiczk", "spodenk", "kolark", "koszulka", "buty",
    # akcesoria w innych językach (Vinted sprzedaje międzynarodowo)
    "stojan", "drzak", "suport", "dopln", "dopinok", "breloc",
    "zabaw", "panouri", "controller", "kontroller", "gamepad",
    "dualsense", "dualshock", "naped", "panel", "plyt", "dysk",
    "tarto", "tartó", "drziak", "uchyt", "obal", "puzdro",
)
# gry osobno: tylko dokładne tokeny (nie „grafika”, nie „gram”)
GAME_TOKENS = {"gra", "gry", "gier", "gierka", "gierki", "game", "games"}

# końcówki odmiany: tytułowy token = rdzeń frazy + jedna z nich
_INFLECTIONS = {"", "a", "e", "i", "o", "u", "y", "em", "ie", "ach",
                "ami", "ow", "ego", "ej", "ym", "ych", "emu", "om",
                "iego", "iej", "im", "ich", "iemu",
                "ek", "ka", "ki", "ke", "ku", "s", "es"}
_SUFFIXES = ("ego", "emu", "ych", "ami", "ach", "ej", "ym", "em",
             "ie", "ow", "om", "a", "e", "i", "o", "u", "y")


def normalize(text):
    text = unicodedata.normalize("NFKD", (text or "").lower())
    text = "".join(c for c in text if not unicodedata.combining(c))
    return text.replace("ł", "l")


def tokens(text):
    return re.findall(r"[a-z0-9]+", normalize(text))


def stem(word):
    for suf in _SUFFIXES:
        if word.endswith(suf) and len(word) - len(suf) >= 4:
            return word[:-len(suf)]
    return word


def _token_matches(query_word, title_token):
    """Czy token tytułu jest odmianą słowa frazy (rower/roweru, nie rowerowy)."""
    if query_word.isdigit() or len(query_word) <= 3:
        return title_token == query_word
    if title_token == query_word:
        return True
    q_stem = stem(query_word)
    if title_token.startswith(q_stem):
        return title_token[len(q_stem):] in _INFLECTIONS
    # fraza w formie odmienionej, tytuł w mianowniku
    t_stem = stem(title_token)
    if query_word.startswith(t_stem) and len(t_stem) >= 4:
        return query_word[len(t_stem):] in _INFLECTIONS
    return False


# --- wersje / modele -------------------------------------------------

# rodzina -> wzorce w tokenach tytułu: (regex na token, czy numer w następnym)
_FAMILIES = {
    "playstation": ("ps", "playstation"),
    "iphone": ("iphone",),
    "pixel": ("pixel",),
    "galaxy": ("galaxy",),
}


def _family_versions(title_tokens, family):
    """Wersje danej rodziny występujące w tytule, np. {5} dla „PS5 slim”."""
    names = _FAMILIES[family]
    versions = set()
    for i, tok in enumerate(title_tokens):
        for name in names:
            m = re.fullmatch(name + r"(\d+)", tok)
            if m:
                versions.add(int(m.group(1)))
            elif tok == name and i + 1 < len(title_tokens) \
                    and title_tokens[i + 1].isdigit():
                versions.add(int(title_tokens[i + 1]))
    return versions


def _parse_query(query):
    """Zwraca (słowa_AND, {rodzina: wersja}, słowa_surowe)."""
    raw = tokens(query)
    words, versions, skip = [], {}, set()
    for i, tok in enumerate(raw):
        if i in skip:
            continue
        matched_family = False
        for family, names in _FAMILIES.items():
            for name in names:
                m = re.fullmatch(name + r"(\d+)", tok)
                if m:
                    versions[family] = int(m.group(1))
                    matched_family = True
                elif tok == name and i + 1 < len(raw) and raw[i + 1].isdigit():
                    versions[family] = int(raw[i + 1])
                    skip.add(i + 1)
                    matched_family = True
        if matched_family:
            continue
        if tok in STOPWORDS or tok in OPTIONAL_WORDS:
            continue
        words.append(tok)
    return words, versions, raw


def _is_accessory(title, title_tokens, query_raw):
    query_stems = {stem(w) for w in query_raw}
    # tokeny po „+” to dodatki w zestawie („PS5 + pad”)
    plus_at = len(tokens(normalize(title).split("+")[0])) \
        if "+" in title else None
    for i, tok in enumerate(title_tokens):
        if plus_at is not None and i >= plus_at:
            continue
        is_game = tok in GAME_TOKENS
        is_acc = is_game or any(
            tok.startswith(s) and (len(s) >= 4 or tok == s)
            for s in ACCESSORY_STEMS)
        if not is_acc:
            continue
        # użytkownik sam szuka akcesorium
        if tok in query_raw or stem(tok) in query_stems or \
                any(tok.startswith(s) for s in query_stems if len(s) >= 4):
            continue
        # dodatek w zestawie: „PS5 + pad”, „rower z koszykiem”, „etui gratis”
        prev = title_tokens[i - 1] if i else ""
        nxt = title_tokens[i + 1] if i + 1 < len(title_tokens) else ""
        if prev in ("z", "ze", "plus") or nxt == "gratis":
            continue
        return True
    return False


def is_relevant(title, query):
    """Czy tytuł oferty pasuje do frazy (AND + wersja + nie-akcesorium)."""
    words, versions, raw = _parse_query(query)
    title_tokens = tokens(title)
    if not title_tokens:
        return False
    # wersja: musi być dokładnie ta, żadnej innej z tej rodziny
    for family, version in versions.items():
        found = _family_versions(title_tokens, family)
        if version not in found or found - {version}:
            return False
    # AND wszystkich słów frazy
    for word in words:
        if not any(_token_matches(word, tok) for tok in title_tokens):
            return False
    if _is_accessory(title, title_tokens, raw):
        return False
    # inny produkt z nazwa modelu w tytule (laptop/Portal/gogle do PS5)
    if versions and any(tok.startswith(s) for tok in title_tokens
                        for s in ("laptop", "notebook", "portal", "gogle",
                                  "psvr", "monitor", "telewizor", "tablet")):
        if not any(w in raw for w in ("laptop", "portal", "gogle")):
            return False
    # wariant modelu: Pro/Max/Mini/Ultra tylko, gdy fraza go zawiera
    for variant in ("pro", "max", "mini", "ultra", "plus", "promax", "pro-max"):
        if variant in title_tokens and variant not in raw and versions:
            return False
    return True


def filter_relevant(offers, query):
    if not query:
        return list(offers)
    return [o for o in offers if is_relevant(o.title, query)]

# ===== vindox/legitimacy.py =====
"""Analiza legitności oferty na podstawie opisu ogłoszenia.

Dla każdej oferty pobieramy opis ze strony oferty (cache HTTP) i szukamy sygnałów ZA i PRZECIW. Twarde red
flagi (zaliczka, przelew z góry, uszkodzony) odrzucają okazję;
mocne (sprzedaż poza platformą, „nie sprzedaję przez Kup teraz”,
kontakt WhatsApp) dają werdykt co najmniej „Ostrożnie”.
Cena oferty NIE wpływa na rating; rating tylko z treści opisu
i sygnałów sprzedawcy (gwiazdki i liczba opinii).
"""
import html as html_mod
import re
from dataclasses import dataclass, field


# (regex na znormalizowanym tekście, etykieta, waga)
PRO_SIGNALS = [
    (r"sprawn|dziala bez|w pelni dziala|100% sprawn", "sprawny sprzęt", 10),
    (r"komplet|w zestawie|zestaw zawiera", "komplet/zestaw", 8),
    (r"pudelko|pudelku|oryginalne opakowanie", "pudełko", 6),
    (r"paragon|faktura|dowod zakupu", "paragon/faktura", 10),
    (r"gwarancj", "gwarancja", 10),
    (r"odbior osobist|odbioru osobistego|mozliwy odbior", "odbiór osobisty", 10),
    (r"stan idealny|stan bardzo dobry|jak nowy|jak nowa", "dobry stan", 6),
    (r"oryginaln", "oryginał", 5),
    (r"kup teraz|przesylka olx|wysylka przez (olx|vinted|allegro)",
     "sprzedaż przez platformę (ochrona kupującego)", 10),
    (r"mozliwosc zwrotu|zwrot w ciagu", "możliwość zwrotu", 6),
    (r"zapraszam do (kontaktu|obejrzenia|weryfikacji)|mozna obejrzec|"
     r"sprawdzic na miejscu", "można obejrzeć/sprawdzić", 8),
]

# mocne: werdykt co najmniej „Ostrożnie”
STRONG_CONS = [
    (r"nie sprzedaje przez kup teraz|nie sprzedam przez kup teraz|"
     r"nie wysylam (poprzez|przez) kup teraz|nie sprzedaje.{0,20}kup teraz|"
     r"bez kup teraz|nie przez kup teraz",
     "„nie sprzedaję przez Kup teraz” — poza ochroną kupującego", -30),
    (r"poza (platforma|vinted|olx|allegro)|nepredam cez|neprodavam pres|"
     r"nie sprzedam przez (vinted|olx|allegro)|sprzedaz poza",
     "sprzedaż poza platformą", -30),
    (r"whatsapp|whats app|telegram|signal|napisz na numer|"
     r"kontakt tylko telefon|dzwon tylko|tylko sms",
     "kontakt poza platformą (WhatsApp/telefon)", -25),
]

# krytyczne: odrzucenie okazji
CRITICAL_CONS = [
    (r"zaliczk", "zaliczka", -45),
    (r"przelew z gory|platnosc z gory|zaplat[ae] z gory|"
     r"wysylka po wplacie|wysle po wplacie|po wplacie wysylam|"
     r"tylko przelew|wylacznie przelew",
     "płatność z góry / wysyłka po wpłacie", -45),
    (r"uszkodzon|na czesci|nie dziala|niesprawn|do remontu|"
     r"popsut|zepsut", "uszkodzony/na części", -45),
]

CON_SIGNALS = [
    (r"nie wiem czy dziala|nie testowan|nie sprawdzan|nie mam jak sprawdzic",
     "„nie wiem, czy działa”", -20),
    (r"brak ladowarki|bez ladowarki|brak kabla|brak zasilacza|"
     r"brak pada|bez pada|brak kontrolera",
     "brak ładowarki/kabla/pada", -10),
    (r"brak pudelka|bez pudelka", "brak pudełka", -4),
    (r"wymaga napraw|wymaga remontu|do remontu|do podszykowania|"
     r"wymaga drobnych napraw", "wymaga naprawy", -15),
    (r"pilnie|okazja tylko dzis|tylko dzis|ostatnia sztuka|"
     r"nie negocjuj|bez negocjacji", "presja czasu", -6),
    (r"wysylka tylko|nie wysylam za pobraniem|bez pobrania",
     "brak wysyłki za pobraniem", -8),
]


@dataclass
class Legitimacy:
    score: int                 # 0-100
    verdict: str               # Wygląda legit / Ostrożnie / Podejrzana
    pros: list = field(default_factory=list)    # [(etykieta, fragment)]
    cons: list = field(default_factory=list)
    hard_flags: list = field(default_factory=list)
    description: str | None = None

    @property
    def rejected(self):
        return any(f.startswith("KRYTYCZNA") for f in self.hard_flags)

    def format(self):
        icon = {"Wygląda legit": "✅", "Ostrożnie": "⚠️",
                "Podejrzana": "🚨"}[self.verdict]
        lines = [f"{icon} Legitność: {self.verdict} ({self.score}/100)"]
        for label, frag in self.pros:
            lines.append(f"  ➕ {label}" + (f": „{frag}”" if frag else ""))
        for label, frag in self.cons:
            lines.append(f"  ➖ {label}" + (f": „{frag}”" if frag else ""))
        return "\n".join(lines)


def _fragment(text, match):
    """Zdanie/fragment opisu wokół dopasowania, do pokazania użytkownikowi."""
    start = max(0, match.start() - 40)
    end = min(len(text), match.end() + 60)
    frag = re.sub(r"\s+", " ", text[start:end]).strip(" .,;")
    return frag[:120]


def analyze(offer, description):
    text = (offer.title or "") + ". " + (description or "")
    norm = normalize(text)
    score, pros, cons, hard = 50, [], [], []

    def scan(signals, bucket, hard_prefix=None):
        nonlocal score
        for pattern, label, weight in signals:
            m = re.search(pattern, norm)
            if m and bucket is pros and re.search(
                    r"(nie|brak|bez) [a-z ]{0,18}$", norm[:m.start()]):
                continue  # np. „nie jest już na gwarancji”
            if m:
                score += weight
                bucket.append((label, _fragment(text, m)))
                if hard_prefix:
                    hard.append(f"{hard_prefix}: {label}")

    scan(PRO_SIGNALS, pros)
    scan(CON_SIGNALS, cons)
    scan(STRONG_CONS, cons, "MOCNA")
    scan(CRITICAL_CONS, cons, "KRYTYCZNA")

    # Tylko merytoryczne sygnały z treści opisu: cena (okazja jest
    # z definicji poniżej mediany) i długość opisu nie wpływają
    # na punktację ani werdykt.
    # konkretna wada nazwana wprost + niespójny opis
    m = re.search(r"nie dzialajacy modul ([a-z]+)|nie dziala ([a-z]+)", norm)
    if m and "uszkodzon" not in norm:
        score -= 25
        cons.append((f"wada sprzętu: nie działa {m.group(1) or m.group(2)}",
                     _fragment(text, m)))
    if re.search(r"fabrycznie nowy|idealny stan|jak nowy", norm) and \
            re.search(r"nie dziala|uszkodzon|wada", norm):
        score -= 15
        cons.append(("niespójny opis (nowy/idealny, a ma wadę)", ""))
    # oceny sprzedawcy: gwiazdki ważą mocniej niż sama liczba opinii
    if getattr(offer, "seller_stars", None) is not None:
        stars, reviews = offer.seller_stars, offer.seller_reviews or 0
        if stars >= 4.5 and reviews >= 50:
            score += 18
            pros.append((f"sprzedawca {stars:.1f}★ ({reviews} opinii)", ""))
        elif stars >= 4.0 and reviews >= 20:
            score += 10
            pros.append((f"sprzedawca {stars:.1f}★ ({reviews} opinii)", ""))
        elif stars < 3.5:
            score -= 15
            cons.append((f"słabe oceny sprzedawcy {stars:.1f}★", ""))
    elif getattr(offer, "seller_reviews", None):
        if offer.seller_reviews >= 100:
            score += 8
            pros.append((f"sprzedawca: {offer.seller_reviews} opinii", ""))
    if getattr(offer, "duplicate", False):
        score -= 12
        cons.append(("duplikat? ta sama oferta w kilku miejscach", ""))
    if not offer.image:
        score -= 10
        cons.append(("brak zdjęć", ""))
    if description is None:
        score -= 10
        cons.append(("nie udało się pobrać opisu", ""))

    if hard:  # „nie sprzedaje przez Kup teraz” to nie sygnal ZA
        pros = [p for p in pros if "ochrona kupującego" not in p[0]]
    score = max(0, min(100, score))
    strong = any(f.startswith("MOCNA") for f in hard)
    critical = any(f.startswith("KRYTYCZNA") for f in hard)
    if critical or score < 35:
        verdict = "Podejrzana"
    elif strong or score < 62:
        verdict = "Ostrożnie"
    else:
        verdict = "Wygląda legit"
    return Legitimacy(score, verdict, pros, cons, hard, description)


# --- pobieranie opisów -----------------------------------------------

_DESC_PATTERNS = [
    re.compile(r'property="og:description" content="([^"]+)"'),
    re.compile(r'"description"\s*:\s*"((?:[^"\\]|\\.){20,})"'),
]


def parse_description(page):
    for pat in _DESC_PATTERNS:
        m = pat.search(page)
        if m:
            raw = m.group(1)
            if "\\u" in raw or "\\n" in raw:  # JSON-owe escapowanie
                try:
                    raw = raw.encode().decode("unicode_escape")
                except (UnicodeDecodeError, UnicodeEncodeError):
                    pass
            text = html_mod.unescape(raw)
            # og:description Vinted: „Tytuł - opis”, zdejmij tytuł
            if " - " in text:
                text = text.split(" - ", 1)[1]
            return re.sub(r"\s+", " ", text).strip() or None
    return None


def fetch_description(http, offer):
    try:
        page = http.get(offer.url, accept="text/html")
    except SourceError:
        return None
    return parse_description(page)

# ===== vindox/search.py =====
"""Wyszukiwanie: równoległy skan źródeł, trafność, filtry, analiza
legitności ofert z bieżącej strony wyników. Bez mediany i rabatów —
prosta wyszukiwarka ofert z drugiej ręki, tylko Polska.
"""
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone


REGIONS = [
    "dolnośląskie", "kujawsko-pomorskie", "lubelskie", "lubuskie",
    "łódzkie", "małopolskie", "mazowieckie", "opolskie",
    "podkarpackie", "podlaskie", "pomorskie", "śląskie",
    "świętokrzyskie", "warmińsko-mazurskie", "wielkopolskie",
    "zachodniopomorskie",
]
# proste mapowanie większych miast na województwo (gdy źródło go nie daje)
CITY_REGION = {
    "warszawa": "mazowieckie", "krakow": "małopolskie", "lodz": "łódzkie",
    "wroclaw": "dolnośląskie", "poznan": "wielkopolskie",
    "gdansk": "pomorskie", "szczecin": "zachodniopomorskie",
    "bydgoszcz": "kujawsko-pomorskie", "lublin": "lubelskie",
    "bialystok": "podlaskie", "katowice": "śląskie", "gdynia": "pomorskie",
    "czestochowa": "śląskie", "radom": "mazowieckie", "torun": "kujawsko-pomorskie",
    "sosnowiec": "śląskie", "kielce": "świętokrzyskie", "gliwice": "śląskie",
    "zabrze": "śląskie", "olsztyn": "warmińsko-mazurskie",
    "bielsko-biala": "śląskie", "rzeszow": "podkarpackie",
    "ruda slaska": "śląskie", "rybnik": "śląskie", "tychy": "śląskie",
    "dabrowa gornicza": "śląskie", "plock": "mazowieckie",
    "elblag": "warmińsko-mazurskie", "opole": "opolskie",
    "gorzow wielkopolski": "lubuskie", "walbrzych": "dolnośląskie",
    "wloclawek": "kujawsko-pomorskie", "tarnow": "małopolskie",
    "chorzow": "śląskie", "kalisz": "wielkopolskie",
    "koszalin": "zachodniopomorskie", "legnica": "dolnośląskie",
    "grudziadz": "kujawsko-pomorskie", "jaworzno": "śląskie",
    "slupsk": "pomorskie", "nowy sacz": "małopolskie",
    "jastrzebie-zdroj": "śląskie", "siedlce": "mazowieckie",
    "myslowice": "śląskie", "konin": "wielkopolskie",
    "pila": "wielkopolskie", "inowroclaw": "kujawsko-pomorskie",
    "lubin": "dolnośląskie", "ostrow wielkopolski": "wielkopolskie",
    "suwalki": "podlaskie", "gniezno": "wielkopolskie",
    "stargard": "zachodniopomorskie", "glogow": "dolnośląskie",
    "siemianowice slaskie": "śląskie", "pabianice": "łódzkie",
    "leszno": "wielkopolskie", "zamosc": "lubelskie", "lomza": "podlaskie",
    "zory": "śląskie", "tomaszow mazowiecki": "łódzkie",
    "przemysl": "podkarpackie", "stalowa wola": "podkarpackie",
    "kedzierzyn-kozle": "opolskie", "bedzin": "śląskie",
    "zgierz": "łódzkie", "piekary slaskie": "śląskie",
    "raciborz": "śląskie", "swidnica": "dolnośląskie",
    "bedzin": "śląskie", "otwock": "mazowieckie", "elk": "warmińsko-mazurskie",
}

FOREIGN_MARKERS = re.compile(
    r"nepredam|neprodavam|prodám|predám|na prodej|k predaji|"
    r"versand|zustand|gebraucht|skelbiu|parduodu|pārdodu|"
    r"eladó|de vanzare|vanzare|prodajem|prodaja")


def fill_region(offer):
    if not offer.region and offer.city:
        offer.region = CITY_REGION.get(normalize(offer.city))
    return offer


def scan_sources(http, query, source_names):
    """Równolegle; zwraca (oferty, liczby_per_źródło, błędy)."""
    offers, counts, errors = [], {}, []

    def run(name):
        try:
            return name, SOURCES[name](http, query), None
        except SourceError as e:
            return name, [], str(e)

    with ThreadPoolExecutor(max_workers=len(source_names) or 1) as ex:
        for name, found, err in ex.map(run, source_names):
            counts[name] = len(found)
            offers += found
            if err:
                errors.append(f"{SOURCE_LABELS[name]}: {err}")
    return offers, counts, errors


def apply_filters(offers, f):
    out = []
    exclude = [normalize(w) for w in (f.get("exclude") or "").split(",") if w.strip()]
    for o in offers:
        fill_region(o)
        if f.get("min_price") is not None and o.price < f["min_price"]:
            continue
        if f.get("max_price") is not None and o.price > f["max_price"]:
            continue
        if f.get("city") and normalize(f["city"]) not in normalize(o.city or ""):
            continue
        if f.get("region") and normalize(f["region"]) != normalize(o.region or ""):
            continue
        if f.get("fresh_days") and o.created_at:
            try:
                created = datetime.fromisoformat(o.created_at)
                age = (datetime.now(timezone.utc) - created).days
                if age > f["fresh_days"]:
                    continue
            except ValueError:
                pass
        title_norm = normalize(o.title)
        if any(w in title_norm for w in exclude):
            continue
        if o.price < 5:  # akcesoria za grosze / przynęty
            continue
        out.append(o)
    # dedupe po źródło:id i oznaczanie duplikatów (ten sam tytuł+cena)
    seen, by_sig = set(), {}
    result = []
    for o in out:
        if o.key in seen:
            continue
        seen.add(o.key)
        sig = o.image or (normalize(o.title)[:60], round(o.price), normalize(o.city or ""))
        if sig in by_sig:
            o.duplicate = True
            by_sig[sig].duplicate = True
        else:
            by_sig[sig] = o
        result.append(o)
    return result


def _enrich(http, offer):
    """Opis + oceny sprzedawcy + kraj (Vinted: profil sprzedawcy)."""
    try:
        page = http.get(offer.url, accept="text/html")
    except SourceError:
        page = None
    if page:
        offer.description = parse_description(page)
        if offer.source == "allegro" and not offer.description:
            text = _visible_text(page)
            m = re.search(r"O przedmiocie\s+(.{20,2000}?)(?:Parametry|Kod producenta|"
                          r"Marka:|Model telefonu:|$)", text)
            if m:
                offer.description = m.group(1).strip()
        if offer.source == "vinted":
            m = re.search(r'feedback_count\\?":\s*(\d+)', page)
            if m:
                offer.seller_reviews = int(m.group(1))
            m = re.search(r'feedback_reputation\\?":\s*([\d.]+)', page)
            if m:
                offer.seller_stars = round(float(m.group(1)) * 5, 1)
            m = re.search(r'seller_id\\?":\s*\\?"(\d+)', page)
            if m:
                _vinted_country(http, offer, m.group(1))
    leg = analyze(offer, offer.description)
    offer.legitimacy = {
        "score": leg.score, "verdict": leg.verdict,
        "pros": [p[0] for p in leg.pros][:4],
        "cons": [c[0] for c in leg.cons][:4],
        "hard_flags": leg.hard_flags,
    }
    return offer


def _vinted_country(http, offer, seller_id):
    try:
        page = http.get(f"https://www.vinted.pl/member/{seller_id}",
                        accept="text/html")
    except SourceError:
        return
    text = re.sub(r"<script.*?</script>", " ", page, flags=re.S)
    text = re.sub(r"<[^>]+>", " ", text)
    import html as html_mod
    text = html_mod.unescape(re.sub(r"\s+", " ", text))
    m = re.search(r"O mnie:\s*([^|]{2,60}?)\s+Ostatnie logowanie", text)
    if m:
        loc = m.group(1).strip()
        parts = [p.strip() for p in loc.split(",")]
        offer.country = parts[-1]
        if len(parts) > 1:
            offer.city = parts[0]
            fill_region(offer)


def is_polish(offer):
    if offer.country:
        return normalize(offer.country) in ("polska", "poland", "pl")
    # kraj nieustalony: odrzuć tylko oczywiste zagraniczne sygnały
    text = normalize((offer.title or "") + " " + (offer.description or ""))
    return not FOREIGN_MARKERS.search(text)


def search(http, query, filters, page=1, per_page=24):
    started = time.time()
    source_names = [s for s in (filters.get("sources") or list(SOURCES))
                    if s in SOURCES]
    offers, counts, errors = scan_sources(http, query, source_names)
    offers = filter_relevant(offers, query)
    offers = apply_filters(offers, filters)
    # wymieszaj źródła (round-robin), żeby pierwsza strona nie była
    # z jednego serwisu
    by_source = {}
    for o in offers:
        by_source.setdefault(o.source, []).append(o)
    offers = []
    while any(by_source.values()):
        for name in source_names:
            if by_source.get(name):
                offers.append(by_source[name].pop(0))

    sort = filters.get("sort") or "rating"
    if sort == "price_asc":
        offers.sort(key=lambda o: o.price)
    elif sort == "price_desc":
        offers.sort(key=lambda o: -o.price)
    elif sort == "newest":
        offers.sort(key=lambda o: o.created_at or "", reverse=True)

    # analizujemy partiami: tyle, ile trzeba na stronę; kolejna partia
    # tylko, gdy po odrzuceniu zagranicznych/słabych ratingów brakuje
    need = page * per_page
    candidates, idx = [], 0
    while len(candidates) < need and idx < len(offers):
        batch = offers[idx:idx + per_page]
        idx += len(batch)
        with ThreadPoolExecutor(max_workers=12) as ex:
            list(ex.map(lambda o: _enrich(http, o), batch))
        if filters.get("poland_only", True):
            batch = [o for o in batch if is_polish(o)]
        if filters.get("min_rating"):
            batch = [o for o in batch
                     if (o.legitimacy or {}).get("score", 0) >= filters["min_rating"]]
        candidates += batch
    has_more = idx < len(offers) or len(candidates) > need
    if sort == "rating":
        candidates.sort(key=lambda o: -(o.legitimacy or {}).get("score", 0))

    total = len(candidates)
    page_offers = candidates[(page - 1) * per_page: page * per_page]
    for o in page_offers:
        o.phrase = query
    return {
        "query": query,
        "offers": [o.to_dict() for o in page_offers],
        "counts": counts,
        "total": total,
        "page": page,
        "per_page": per_page,
        "has_more": has_more,
        "errors": errors,
        "took_s": round(time.time() - started, 1),
    }

# ===== frontend (wbudowany) =====
INDEX_HTML = '<!DOCTYPE html>\n<html lang="pl">\n<head>\n<meta charset="utf-8">\n<meta name="viewport" content="width=device-width, initial-scale=1">\n<title>Vindox — wyszukiwarka ofert z drugiej ręki</title>\n<style>\n:root{\n  --bg:#faf6ec; --card:#fffdf6; --text:#1d2433; --muted:#6b7280;\n  --accent:#a8740a; --accent-text:#fff; --border:#e7dfc9; --chip:#f3ecd9;\n  --good:#157347; --warn:#b45309; --bad:#b42318;\n}\nbody.dark{\n  --bg:#0d1526; --card:#16213a; --text:#eef2f8; --muted:#9aa7bd;\n  --accent:#d4a017; --accent-text:#141414; --border:#2a3a5c; --chip:#1e2c49;\n}\n*{box-sizing:border-box}\nbody{margin:0;font-family:system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;\n  background:var(--bg);color:var(--text);padding-bottom:76px}\nheader{display:flex;justify-content:space-between;align-items:center;\n  padding:10px 14px;max-width:900px;margin:0 auto}\n.logo{font-size:26px;font-weight:800;letter-spacing:.5px}\n.logo b{color:var(--accent)}\n.logo-badge{background:var(--accent);color:var(--accent-text);border-radius:9px;\n  padding:2px 10px;margin-right:4px}\nmain{max-width:900px;margin:0 auto;padding:0 10px}\n.tab{display:none}.tab.active{display:block}\nh2{font-size:19px;margin:10px 0}h3{font-size:15px;margin:12px 0 6px}\n.search-box,.card{background:var(--card);border:1px solid var(--border);\n  border-radius:16px;padding:12px;margin-bottom:10px}\n.search-box label{font-weight:700;font-size:14px}\n.search-row{display:flex;gap:6px;margin-top:6px}\n.search-row input{flex:1;min-width:0}\ninput,select{padding:10px;border:1px solid var(--border);border-radius:10px;\n  background:var(--bg);color:var(--text);font-size:15px;width:100%}\n.btn{border:1px solid var(--border);border-radius:10px;padding:10px 14px;\n  font-weight:700;cursor:pointer;background:var(--card);color:var(--text);\n  white-space:nowrap;font-size:14px}\n.btn.primary{background:var(--accent);color:var(--accent-text);border-color:var(--accent)}\n.btn.heart{font-size:18px;padding:6px 12px}\n.btn.heart.on{color:#d6336c}\n.btn.wide{width:100%;margin:10px 0}\n.icon-btn{background:none;border:none;font-size:19px;cursor:pointer;color:var(--text);padding:6px}\n.icon-btn.small{font-size:15px}\n.recent-row{display:flex;align-items:center;gap:6px;margin-top:8px}\n.recent{display:flex;gap:6px;overflow-x:auto;flex:1;scrollbar-width:none}\n.recent::-webkit-scrollbar{display:none}\n.pill{background:var(--chip);border:1px solid var(--border);border-radius:999px;\n  padding:6px 12px;font-weight:600;cursor:pointer;white-space:nowrap;font-size:13px;color:var(--text)}\n.pill.on{background:var(--accent);color:var(--accent-text)}\n.pills{display:flex;gap:6px;flex-wrap:wrap;margin-bottom:8px}\n.info{color:var(--muted);font-size:13px;margin:8px 2px}\n.hidden{display:none!important}\n.grid{display:grid;grid-template-columns:1fr 1fr;gap:8px}\n@media(min-width:700px){.grid{grid-template-columns:repeat(3,1fr)}}\n.tile{background:var(--card);border:1px solid var(--border);border-radius:14px;\n  overflow:hidden;display:flex;flex-direction:column}\n.tile .imgwrap{position:relative;aspect-ratio:4/3;background:var(--chip)}\n.tile img{width:100%;height:100%;object-fit:cover;display:block}\n.src-badge{position:absolute;top:6px;right:6px;background:#0f766e;color:#fff;\n  font-size:11px;font-weight:700;border-radius:999px;padding:3px 8px}\n.phrase-badge{position:absolute;bottom:6px;left:6px;background:rgba(0,0,0,.65);\n  color:#fff;font-size:11px;border-radius:999px;padding:3px 8px}\n.new-badge{position:absolute;top:6px;left:6px;background:var(--good);color:#fff;\n  font-size:11px;font-weight:700;border-radius:999px;padding:3px 8px}\n.save-btn{position:absolute;bottom:6px;right:6px;background:rgba(0,0,0,.55);\n  color:#fff;border:none;border-radius:50%;width:32px;height:32px;font-size:16px;cursor:pointer}\n.save-btn.on{color:#ff7aa8}\n.tile-body{padding:8px;display:flex;flex-direction:column;gap:4px;flex:1}\n.price{font-size:19px;font-weight:800;color:var(--accent)}\n.protection{font-size:11px;color:var(--muted)}\n.title{font-size:13px;font-weight:600;line-height:1.25;\n  display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;min-height:32px}\n.verdict{font-size:12px;font-weight:700;border:1.5px solid;border-radius:999px;\n  padding:3px 9px;align-self:flex-start}\n.verdict.good{color:var(--good)}.verdict.warn{color:var(--warn)}.verdict.bad{color:var(--bad)}\n.chips{display:flex;flex-wrap:wrap;gap:4px;min-height:24px}\n.chip{font-size:11px;background:var(--chip);border-radius:999px;padding:3px 8px}\n.meta{font-size:12px;color:var(--muted);line-height:1.45}\n.desc{font-size:11px;color:var(--muted);font-style:italic;\n  display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}\n.tile a.open{margin-top:auto;font-size:13px;font-weight:700;color:var(--accent);text-decoration:none}\n#tabbar{position:fixed;bottom:0;left:0;right:0;background:var(--card);\n  border-top:1px solid var(--border);display:flex;z-index:20}\n#tabbar button{flex:1;background:none;border:none;padding:8px 0 10px;\n  font-size:19px;color:var(--muted);cursor:pointer;position:relative;\n  display:flex;flex-direction:column;align-items:center;gap:1px}\n#tabbar button span{font-size:11px;font-weight:600}\n#tabbar button.active{color:var(--accent)}\n.badge{position:absolute;top:4px;right:calc(50% - 22px);background:var(--good);\n  color:#fff;font-style:normal;font-size:10px;font-weight:700;\n  border-radius:999px;padding:1px 6px}\n.section-head{display:flex;justify-content:space-between;align-items:center}\n.row{display:flex;gap:8px;align-items:center;margin:8px 0}\n.check{display:flex;gap:8px;align-items:center;font-size:14px;padding:5px 0}\n.check input{width:auto}\n.muted{color:var(--muted);font-size:13px}\n.modal{position:fixed;inset:0;background:rgba(0,0,0,.45);z-index:30;\n  display:flex;align-items:flex-end;justify-content:center}\n.modal-box{background:var(--card);color:var(--text);width:100%;max-width:520px;\n  max-height:88vh;overflow:auto;border-radius:18px 18px 0 0;padding:16px}\n.modal-box label{display:block;font-size:13px;font-weight:600;margin:10px 0}\n.modal-box label input,.modal-box label select{margin-top:4px}\n.fav-manage-row{display:flex;justify-content:space-between;align-items:center;\n  gap:8px;border-bottom:1px solid var(--border);padding:10px 0}\n.tutorial{position:fixed;left:10px;right:10px;bottom:86px;z-index:40;\n  display:flex;justify-content:center}\n.tutorial-box{background:var(--card);border:2px solid var(--accent);\n  border-radius:16px;padding:14px;max-width:520px;width:100%;\n  box-shadow:0 10px 30px rgba(0,0,0,.25)}\n.tutorial-box p{margin:0 0 10px;font-size:15px}\n.highlight{outline:3px solid var(--accent);outline-offset:2px;border-radius:10px}\n\n</style>\n</head>\n<body>\n<header>\n  <div class="logo"><span class="logo-badge">V</span> VIN<b>DOX</b></div>\n  <button id="tutorialBtn" class="icon-btn" title="Poradnik">?</button>\n</header>\n\n<main>\n  <!-- WYSZUKIWARKA -->\n  <section id="tab-search" class="tab active">\n    <form id="searchForm" class="search-box">\n      <label for="query">Czego szukasz?</label>\n      <div class="search-row">\n        <input id="query" type="text" placeholder="Produkt" autocomplete="off">\n        <button type="button" id="filtersBtn" class="btn ghost">⚙ Filtry</button>\n        <button type="submit" id="searchBtn" class="btn primary">🔍 Szukaj</button>\n        <button type="button" id="favHeart" class="btn ghost heart" title="Dodaj frazę do ulubionych">♡</button>\n      </div>\n      <div class="recent-row">\n        <span title="Ostatnio wyszukiwane">🕐</span>\n        <div id="recent" class="recent"></div>\n        <button type="button" id="clearRecent" class="icon-btn small" title="Wyczyść historię wyszukań">🗑</button>\n      </div>\n    </form>\n    <div id="searchInfo" class="info"></div>\n    <div id="results" class="grid"></div>\n    <div id="loading" class="info hidden">Szukam ofert…</div>\n    <button id="moreBtn" class="btn ghost wide hidden">Pokaż więcej</button>\n  </section>\n\n  <!-- ULUBIONE -->\n  <section id="tab-favorites" class="tab">\n    <div class="section-head">\n      <h2>♡ Ulubione</h2>\n      <button id="favGear" class="icon-btn" title="Zarządzaj frazami">⚙</button>\n    </div>\n    <div id="favPills" class="pills"></div>\n    <div class="row">\n      <button id="favCheck" class="btn primary">↻ Sprawdź nowe</button>\n      <label class="check"><input type="checkbox" id="favOnlyNew"> Tylko nowe</label>\n    </div>\n    <div id="favInfo" class="info"></div>\n    <div id="favResults" class="grid"></div>\n  </section>\n\n  <!-- HISTORIA -->\n  <section id="tab-history" class="tab">\n    <div class="section-head">\n      <h2>🕐 Historia</h2>\n      <button id="clearHistory" class="icon-btn" title="Wyczyść historię">🗑</button>\n    </div>\n    <h3 id="savedHead" class="hidden">Zapisane</h3>\n    <div id="savedResults" class="grid"></div>\n    <h3 id="clickedHead" class="hidden">Kliknięte</h3>\n    <div id="historyResults" class="grid"></div>\n    <div id="historyEmpty" class="info">Brak klikniętych ofert. Kliknij ofertę w wynikach, a pojawi się tutaj.</div>\n  </section>\n\n  <!-- USTAWIENIA -->\n  <section id="tab-settings" class="tab">\n    <h2>⚙ Ustawienia</h2>\n    <div class="card">\n      <h3>Źródła</h3>\n      <label class="check"><input type="checkbox" class="src" value="olx" checked> OLX</label>\n      <label class="check"><input type="checkbox" class="src" value="vinted" checked> Vinted</label>\n      <label class="check"><input type="checkbox" class="src" value="allegro" checked> Allegro Lokalnie</label>\n      <label class="check"><input type="checkbox" class="src" value="sprzedajemy" checked> Sprzedajemy.pl</label>\n      <p class="muted">Facebook Marketplace — zaloguj się, by podłączyć</p>\n    </div>\n    <div class="card">\n      <h3>Wygląd</h3>\n      <label class="check"><input type="checkbox" id="darkToggle"> Tryb ciemny</label>\n    </div>\n    <div class="card">\n      <h3>Powiadomienia</h3>\n      <p class="muted">Wersja WWW powiadamia tylko przy otwartej stronie. Alerty 24/7 daje wersja Telegram.</p>\n    </div>\n  </section>\n</main>\n\n<nav id="tabbar">\n  <button data-tab="search" class="active">🔍<span>Wyszukiwarka</span></button>\n  <button data-tab="favorites">♡<span>Ulubione</span><i id="favBadge" class="badge hidden"></i></button>\n  <button data-tab="history">🕐<span>Historia</span></button>\n  <button data-tab="settings">⚙<span>Ustawienia</span></button>\n</nav>\n\n<!-- MODAL FILTRÓW -->\n<div id="filtersModal" class="modal hidden">\n  <div class="modal-box">\n    <div class="section-head"><h2>Filtry</h2><button class="icon-btn close-modal">✕</button></div>\n    <label>Cena od (zł)<input id="fMinPrice" type="number" min="0"></label>\n    <label>Cena do (zł)<input id="fMaxPrice" type="number" min="0"></label>\n    <label>Miasto<input id="fCity" type="text" placeholder="np. Warszawa"></label>\n    <label>Województwo<select id="fRegion"><option value="">— wszystkie —</option></select></label>\n    <label>Świeżość\n      <select id="fFresh">\n        <option value="7">ostatnie 7 dni</option>\n        <option value="30" selected>ostatnie 30 dni</option>\n        <option value="">wszystkie</option>\n      </select></label>\n    <label>Minimalny rating legitności\n      <select id="fMinRating">\n        <option value="">dowolny</option><option value="50">50+</option>\n        <option value="65">65+</option><option value="80">80+</option>\n      </select></label>\n    <label>Sortowanie\n      <select id="fSort">\n        <option value="rating">najwyższy rating</option>\n        <option value="price_asc">cena rosnąco</option>\n        <option value="price_desc">cena malejąco</option>\n        <option value="newest">najnowsze</option>\n      </select></label>\n    <label>Wyklucz słowa (po przecinku)<input id="fExclude" type="text" placeholder="np. uszkodzony, replika"></label>\n    <label class="check"><input type="checkbox" id="fPoland" checked> Tylko Polska</label>\n    <div class="row">\n      <button id="filtersClear" class="btn ghost">Wyczyść</button>\n      <button id="filtersApply" class="btn primary">Zastosuj</button>\n    </div>\n  </div>\n</div>\n\n<!-- MODAL ZARZĄDZANIA FRAZAMI -->\n<div id="favModal" class="modal hidden">\n  <div class="modal-box">\n    <div class="section-head"><h2>Twoje frazy</h2><button class="icon-btn close-modal">✕</button></div>\n    <div id="favManage"></div>\n  </div>\n</div>\n\n<!-- TUTORIAL -->\n<div id="tutorial" class="tutorial hidden">\n  <div class="tutorial-box">\n    <p id="tutorialText"></p>\n    <div class="row">\n      <button id="tutorialSkip" class="btn ghost">Pomiń</button>\n      <button id="tutorialNext" class="btn primary">Dalej</button>\n    </div>\n  </div>\n</div>\n\n<script>\n"use strict";\nconst $ = (id) => document.getElementById(id);\nconst store = {\n  get(k, d) { try { return JSON.parse(localStorage.getItem("vindox_" + k)) ?? d; } catch { return d; } },\n  set(k, v) { localStorage.setItem("vindox_" + k, JSON.stringify(v)); },\n};\nconst esc = (s) => String(s ?? "").replace(/[&<>"\']/g,\n  (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", \'"\': "&quot;", "\'": "&#39;" }[c]));\nconst SRC_LABEL = { olx: "OLX", vinted: "Vinted", allegro: "Allegro Lok.", sprzedajemy: "Sprzedajemy" };\n\nlet filters = store.get("filters", { sort: "rating", fresh_days: "30", poland_only: true });\nlet favorites = store.get("favorites", []);   // [{phrase, filters, notify, checked}]\nlet recent = store.get("recent", []);\nlet history = store.get("history", []);       // kliknięte oferty\nlet saved = store.get("saved", []);           // zapisane sercem\nlet seenKeys = new Set(store.get("seen", []));\nlet currentQuery = "", currentPage = 1, hasMore = false, favOffers = [];\n\n// ---------- zakładki ----------\ndocument.querySelectorAll("#tabbar button").forEach((b) => {\n  b.onclick = () => showTab(b.dataset.tab);\n});\nfunction showTab(name) {\n  document.querySelectorAll("#tabbar button").forEach(\n    (b) => b.classList.toggle("active", b.dataset.tab === name));\n  document.querySelectorAll(".tab").forEach(\n    (t) => t.classList.toggle("active", t.id === "tab-" + name));\n  if (name === "favorites") renderFavorites();\n  if (name === "history") renderHistory();\n  window.scrollTo(0, 0);\n}\n\n// ---------- kafelek oferty ----------\nfunction ageLabel(iso) {\n  if (!iso) return "";\n  const days = Math.floor((Date.now() - new Date(iso)) / 864e5);\n  const date = new Date(iso).toLocaleDateString("pl-PL", { day: "2-digit", month: "2-digit" });\n  const age = days <= 0 ? "dziś" : days === 1 ? "wczoraj" : days < 14 ? `wisi ${days} dni`\n    : days < 60 ? `wisi ${Math.round(days / 7)} tyg.` : `wisi ${Math.round(days / 30)} mies.`;\n  return `${age} (${date})`;\n}\nfunction tile(o, opts = {}) {\n  const leg = o.legitimacy || {};\n  const cls = leg.verdict === "Wygląda legit" ? "good"\n    : leg.verdict === "Podejrzana" ? "bad" : "warn";\n  const chips = [...(leg.pros || []).map((p) => "✓ " + p),\n                 ...(leg.cons || []).map((c) => "✗ " + c)].slice(0, 4);\n  const isSaved = saved.some((s) => s.key === o.key);\n  const loc = [o.city, o.region].filter(Boolean).join(", ");\n  const seller = o.seller_stars != null\n    ? `★ ${Number(o.seller_stars).toFixed(1).replace(".", ",")} · ${o.seller_reviews ?? 0} opinii`\n    : o.seller_reviews ? `${o.seller_reviews} opinii` : "";\n  const el = document.createElement("article");\n  el.className = "tile";\n  el.innerHTML = `\n    <div class="imgwrap">\n      ${o.image ? `<img src="${esc(o.image)}" alt="" loading="lazy">` : ""}\n      <span class="src-badge">${esc(SRC_LABEL[o.source] || o.source)}</span>\n      ${opts.isNew ? \'<span class="new-badge">NOWA</span>\' : ""}\n      ${opts.phrase ? `<span class="phrase-badge">${esc(opts.phrase)}</span>` : ""}\n      <button class="save-btn ${isSaved ? "on" : ""}" title="Zapisz ofertę">${isSaved ? "♥" : "♡"}</button>\n    </div>\n    <div class="tile-body">\n      <div><span class="price">${Number(o.price).toLocaleString("pl-PL")} zł</span>\n      ${o.price_with_protection ? `<div class="protection">z ochroną ${Number(o.price_with_protection).toLocaleString("pl-PL")} zł</div>` : ""}</div>\n      <div class="title">${esc(o.title)}</div>\n      ${leg.verdict ? `<span class="verdict ${cls}">🛡 ${esc(leg.verdict)} · ${leg.score}</span>` : ""}\n      <div class="chips">${chips.map((c) => `<span class="chip">${esc(c)}</span>`).join("")}</div>\n      <div class="meta">${seller ? esc(seller) + "<br>" : ""}${loc ? esc(loc) + "<br>" : ""}${esc(ageLabel(o.created_at))}</div>\n      ${o.description ? `<div class="desc">„${esc(o.description.slice(0, 140))}…”</div>` : ""}\n      <a class="open" href="${esc(o.url)}" target="_blank" rel="noopener">Otwórz ofertę ↗</a>\n    </div>`;\n  el.querySelector(".open").onclick = () => {\n    history = [o, ...history.filter((h) => h.key !== o.key)].slice(0, 100);\n    store.set("history", history);\n  };\n  el.querySelector(".save-btn").onclick = (e) => {\n    const i = saved.findIndex((s) => s.key === o.key);\n    if (i >= 0) saved.splice(i, 1); else saved.unshift(o);\n    store.set("saved", saved);\n    e.target.textContent = i >= 0 ? "♡" : "♥";\n    e.target.classList.toggle("on", i < 0);\n  };\n  return el;\n}\n\n// ---------- wyszukiwanie ----------\nfunction enabledSources() {\n  return [...document.querySelectorAll(".src:checked")].map((c) => c.value);\n}\nfunction filterParams(f) {\n  const p = new URLSearchParams();\n  for (const k of ["min_price", "max_price", "city", "region", "fresh_days",\n                   "min_rating", "exclude", "sort"]) {\n    if (f[k] !== undefined && f[k] !== "" && f[k] !== null) p.set(k, f[k]);\n  }\n  p.set("poland_only", f.poland_only === false ? "0" : "1");\n  p.set("sources", enabledSources().join(","));\n  return p;\n}\nasync function fetchSearch(query, f, page) {\n  const p = filterParams(f);\n  p.set("q", query); p.set("page", page); p.set("per_page", 24);\n  const r = await fetch("/api/search?" + p);\n  const data = await r.json();\n  if (!r.ok) throw new Error(data.error || "Błąd wyszukiwania");\n  return data;\n}\nasync function doSearch(page = 1) {\n  const q = $("query").value.trim();\n  if (!q) return;\n  currentQuery = q; currentPage = page;\n  $("loading").classList.remove("hidden");\n  $("moreBtn").classList.add("hidden");\n  if (page === 1) $("results").innerHTML = "";\n  try {\n    const data = await fetchSearch(q, filters, page);\n    for (const o of data.offers) $("results").appendChild(tile(o));\n    hasMore = data.has_more;\n    $("moreBtn").classList.toggle("hidden", !hasMore);\n    const counts = Object.entries(data.counts)\n      .map(([k, v]) => `${SRC_LABEL[k]} ${v}`).join(" · ");\n    $("searchInfo").textContent =\n      `Wyniki dla „${q}”: ${data.total} ofert (${counts})` +\n      (data.errors.length ? " ⚠ " + data.errors.join("; ") : "");\n    if (page === 1) {\n      recent = [q, ...recent.filter((r) => r !== q)].slice(0, 10);\n      store.set("recent", recent); renderRecent();\n    }\n  } catch (e) {\n    $("searchInfo").textContent = "⚠ " + e.message;\n  } finally {\n    $("loading").classList.add("hidden");\n    updateHeart();\n  }\n}\n$("searchForm").onsubmit = (e) => { e.preventDefault(); doSearch(1); };\n$("moreBtn").onclick = () => doSearch(currentPage + 1);\n// doczytywanie przy scrollu\nnew IntersectionObserver((entries) => {\n  if (entries[0].isIntersecting && hasMore && $("loading").classList.contains("hidden")\n      && $("tab-search").classList.contains("active")) doSearch(currentPage + 1);\n}).observe($("moreBtn"));\n\nfunction renderRecent() {\n  $("recent").innerHTML = "";\n  for (const q of recent) {\n    const b = document.createElement("button");\n    b.type = "button"; b.className = "pill"; b.textContent = q;\n    b.onclick = () => { $("query").value = q; doSearch(1); };\n    $("recent").appendChild(b);\n  }\n}\n$("clearRecent").onclick = () => { recent = []; store.set("recent", recent); renderRecent(); };\n\n// ---------- filtry (modal) ----------\nfunction openModal(id) { $(id).classList.remove("hidden"); }\nfunction closeModals() { document.querySelectorAll(".modal").forEach((m) => m.classList.add("hidden")); }\ndocument.querySelectorAll(".close-modal").forEach((b) => b.onclick = closeModals);\ndocument.querySelectorAll(".modal").forEach((m) =>\n  m.addEventListener("click", (e) => { if (e.target === m) closeModals(); }));\n\nfunction fillFilterForm(f) {\n  $("fMinPrice").value = f.min_price || ""; $("fMaxPrice").value = f.max_price || "";\n  $("fCity").value = f.city || ""; $("fRegion").value = f.region || "";\n  $("fFresh").value = f.fresh_days ?? "30"; $("fMinRating").value = f.min_rating || "";\n  $("fSort").value = f.sort || "rating"; $("fExclude").value = f.exclude || "";\n  $("fPoland").checked = f.poland_only !== false;\n}\nfunction readFilterForm() {\n  return {\n    min_price: $("fMinPrice").value, max_price: $("fMaxPrice").value,\n    city: $("fCity").value.trim(), region: $("fRegion").value,\n    fresh_days: $("fFresh").value, min_rating: $("fMinRating").value,\n    sort: $("fSort").value, exclude: $("fExclude").value.trim(),\n    poland_only: $("fPoland").checked,\n  };\n}\n$("filtersBtn").onclick = () => { fillFilterForm(filters); openModal("filtersModal"); };\n$("filtersApply").onclick = () => {\n  filters = readFilterForm(); store.set("filters", filters);\n  closeModals(); if (currentQuery) doSearch(1);\n};\n$("filtersClear").onclick = () => {\n  filters = { sort: "rating", fresh_days: "30", poland_only: true };\n  store.set("filters", filters); fillFilterForm(filters);\n};\nfetch("/api/regions").then((r) => r.json()).then(({ regions }) => {\n  for (const r of regions) {\n    const o = document.createElement("option"); o.value = r; o.textContent = r;\n    $("fRegion").appendChild(o);\n  }\n}).catch(() => {});\n\n// ---------- ulubione frazy ----------\nfunction isFavorite(q) { return favorites.some((f) => f.phrase.toLowerCase() === q.toLowerCase()); }\nfunction updateHeart() {\n  const q = $("query").value.trim();\n  const on = q && isFavorite(q);\n  $("favHeart").textContent = on ? "♥" : "♡";\n  $("favHeart").classList.toggle("on", !!on);\n}\n$("query").addEventListener("input", updateHeart);\n$("favHeart").onclick = () => {\n  const q = $("query").value.trim();\n  if (!q) return;\n  if (isFavorite(q)) favorites = favorites.filter((f) => f.phrase.toLowerCase() !== q.toLowerCase());\n  else favorites.push({ phrase: q, filters: { ...filters }, notify: true, checked: true });\n  store.set("favorites", favorites); updateHeart(); renderFavorites();\n};\nfunction renderFavorites() {\n  const pills = $("favPills"); pills.innerHTML = "";\n  for (const f of favorites) {\n    const b = document.createElement("button");\n    b.className = "pill" + (f.checked ? " on" : "");\n    const n = favOffers.filter((o) => o.phrase === f.phrase).length;\n    b.textContent = `${f.checked ? "☑" : "☐"} ${f.phrase}${n ? " " + n : ""}`;\n    b.onclick = () => { f.checked = !f.checked; store.set("favorites", favorites); renderFavorites(); };\n    pills.appendChild(b);\n  }\n  const grid = $("favResults"); grid.innerHTML = "";\n  const onlyNew = $("favOnlyNew").checked;\n  const visible = favOffers.filter((o) =>\n    favorites.some((f) => f.phrase === o.phrase && f.checked) && (!onlyNew || o._new));\n  for (const o of visible) grid.appendChild(tile(o, { phrase: o.phrase, isNew: o._new }));\n  if (!favorites.length)\n    $("favInfo").textContent = "Brak ulubionych fraz. Wyszukaj coś i kliknij serduszko.";\n}\n$("favOnlyNew").onchange = renderFavorites;\n$("favCheck").onclick = async () => {\n  const active = favorites.filter((f) => f.checked);\n  if (!active.length) { $("favInfo").textContent = "Zaznacz co najmniej jedną frazę."; return; }\n  $("favInfo").textContent = "Sprawdzam ulubione frazy…";\n  favOffers = [];\n  let newCount = 0;\n  for (const f of active) {\n    try {\n      const data = await fetchSearch(f.phrase, f.filters || filters, 1);\n      for (const o of data.offers) {\n        o._new = !seenKeys.has(o.key);\n        if (o._new) newCount++;\n        seenKeys.add(o.key);\n        favOffers.push(o);\n      }\n    } catch (e) { /* jedna fraza może paść */ }\n  }\n  store.set("seen", [...seenKeys].slice(-2000));\n  const badge = $("favBadge");\n  badge.textContent = newCount; badge.classList.toggle("hidden", !newCount);\n  $("favInfo").textContent = `Znaleziono ${favOffers.length} ofert, w tym ${newCount} nowych.`;\n  renderFavorites();\n};\n$("favGear").onclick = () => {\n  const box = $("favManage"); box.innerHTML = "";\n  if (!favorites.length) box.innerHTML = \'<p class="muted">Brak fraz.</p>\';\n  for (const f of favorites) {\n    const row = document.createElement("div");\n    row.className = "fav-manage-row";\n    const desc = [f.filters?.max_price ? `max ${f.filters.max_price} zł` : "",\n                  f.filters?.city || f.filters?.region || ""].filter(Boolean).join(" · ");\n    row.innerHTML = `<div><b>${esc(f.phrase)}</b><div class="muted">${esc(desc)}</div></div>`;\n    const notify = document.createElement("button");\n    notify.className = "btn ghost"; notify.textContent = f.notify ? "🔔 wł." : "🔕 wył.";\n    notify.onclick = () => { f.notify = !f.notify; store.set("favorites", favorites); $("favGear").onclick(); };\n    const del = document.createElement("button");\n    del.className = "btn ghost"; del.textContent = "🗑 Usuń";\n    del.onclick = () => {\n      favorites = favorites.filter((x) => x !== f);\n      store.set("favorites", favorites); updateHeart(); renderFavorites(); $("favGear").onclick();\n    };\n    row.append(notify, del); box.appendChild(row);\n  }\n  openModal("favModal");\n};\n\n// ---------- historia ----------\nfunction renderHistory() {\n  $("savedHead").classList.toggle("hidden", !saved.length);\n  $("clickedHead").classList.toggle("hidden", !history.length);\n  $("historyEmpty").classList.toggle("hidden", !!(saved.length || history.length));\n  const sg = $("savedResults"); sg.innerHTML = "";\n  for (const o of saved) sg.appendChild(tile(o));\n  const hg = $("historyResults"); hg.innerHTML = "";\n  for (const o of history) hg.appendChild(tile(o));\n}\n$("clearHistory").onclick = () => {\n  history = []; store.set("history", history); renderHistory();\n};\n\n// ---------- ustawienia ----------\nconst dark = store.get("dark", false);\ndocument.body.classList.toggle("dark", dark);\n$("darkToggle").checked = dark;\n$("darkToggle").onchange = (e) => {\n  document.body.classList.toggle("dark", e.target.checked);\n  store.set("dark", e.target.checked);\n};\ndocument.querySelectorAll(".src").forEach((c) => {\n  const savedSrc = store.get("sources", null);\n  if (savedSrc) c.checked = savedSrc.includes(c.value);\n  c.onchange = () => store.set("sources", enabledSources());\n});\n\n// ---------- tutorial demo ----------\nconst sleep = (ms) => new Promise((r) => setTimeout(r, ms));\nlet tutorialAbort = false;\nfunction highlight(el) {\n  document.querySelectorAll(".highlight").forEach((e) => e.classList.remove("highlight"));\n  if (el) { el.classList.add("highlight"); el.scrollIntoView({ behavior: "smooth", block: "center" }); }\n}\nasync function runTutorial() {\n  tutorialAbort = false;\n  $("tutorial").classList.remove("hidden");\n  const say = async (text, el, wait = 2200) => {\n    if (tutorialAbort) throw "stop";\n    $("tutorialText").textContent = text; highlight(el);\n    await sleep(wait);\n  };\n  try {\n    showTab("search");\n    await say("1. Wpisz to, czego szukasz — np. iPhone 18.", $("query"));\n    $("query").value = "iPhone 18"; updateHeart();\n    await say("2. Dodaj filtry — np. cena max 2500 zł.", $("filtersBtn"));\n    fillFilterForm({ ...filters, max_price: 2500 }); openModal("filtersModal");\n    await say("Filtry otwierają się jako okno, nic się nie przesuwa.", $("filtersModal .modal-box"));\n    filters = readFilterForm(); store.set("filters", filters); closeModals();\n    await say("3. Kliknij Szukaj — jedna fraza, kilka stron naraz.", $("searchBtn"), 1200);\n    await doSearch(1);\n    await say("4. Interesuje Cię? Kliknij serduszko — fraza z filtrami trafia do ulubionych.", $("favHeart"));\n    if (!isFavorite("iPhone 18")) $("favHeart").click();\n    await say("5. W zakładce Ulubione pojawiają się oferty tylko z Twoich fraz i filtrów.", null, 1200);\n    showTab("favorites"); await $("favCheck").onclick();\n    await say("6. Kliknięta oferta trafia do Historii, a serce na ofercie zapisuje ją na górze Historii.", null, 1200);\n    showTab("history");\n    await say("7. Włącz powiadomienia i bądź na bieżąco. Gotowe!", null, 2600);\n  } catch (e) { /* pominięto */ }\n  highlight(null); $("tutorial").classList.add("hidden"); showTab("search");\n}\n$("tutorialBtn").onclick = runTutorial;\n$("tutorialSkip").onclick = () => { tutorialAbort = true; };\n$("tutorialNext").onclick = () => {}; // demo idzie samo; Dalej = poczekaj\n\nrenderRecent(); updateHeart(); renderFavorites();\nif (!store.get("tutorialSeen", false)) {\n  store.set("tutorialSeen", true);\n  // nie startuj demo samo z siebie przy pierwszym wejściu — tylko przycisk ?\n}\n\n</script>\n</body>\n</html>\n'


# ===== serwer =====
HTTP = Http()


def _num(params, name):
    raw = (params.get(name) or [None])[0]
    try:
        return float(raw) if raw not in (None, "") else None
    except ValueError:
        return None


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _json(self, data, status=200):
        body = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        if path == "/api/health":
            return self._json({"ok": True, "app": "vindox"})
        if path == "/api/regions":
            return self._json({"regions": REGIONS})
        if path == "/api/search":
            params = parse_qs(parsed.query)
            query = (params.get("q") or [""])[0].strip()
            if not query:
                return self._json({"error": "Podaj frazę (parametr q)."}, 400)
            sources = (params.get("sources") or [""])[0]
            filters = {
                "sources": [s for s in sources.split(",") if s in SOURCES] or None,
                "min_price": _num(params, "min_price"),
                "max_price": _num(params, "max_price"),
                "city": (params.get("city") or [""])[0].strip() or None,
                "region": (params.get("region") or [""])[0].strip() or None,
                "fresh_days": _num(params, "fresh_days"),
                "min_rating": _num(params, "min_rating"),
                "exclude": (params.get("exclude") or [""])[0],
                "sort": (params.get("sort") or ["rating"])[0],
                "poland_only": (params.get("poland_only") or ["1"])[0] != "0",
            }
            page = max(1, int(_num(params, "page") or 1))
            per_page = min(48, max(6, int(_num(params, "per_page") or 24)))
            try:
                return self._json(search(HTTP, query, filters, page, per_page))
            except Exception as e:  # nie wywalaj serwera na jednej frazie
                return self._json({"error": f"Błąd wyszukiwania: {e}"}, 500)
        # frontend wbudowany w ten plik
        if path in ("/", "", "/index.html"):
            body = INDEX_HTML.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        return self._json({"error": "Nie znaleziono."}, 404)

if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8000"))
    print(f"Vindox działa na porcie {port}")
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()