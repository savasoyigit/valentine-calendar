"""Hava durumu: takvimde seçilen günün tahmini.

Tahmin Open-Meteo'dan gelir (anahtarsız, bugünden itibaren 16 gün). Konum
buluşmanın mekanıdır: Mekanlar'da aynı adla kayıtlı bir yer varsa onun adresi,
yoksa yazılan metin OpenStreetMap Nominatim ile koordinata çevrilir. Bulunamazsa
varsayılan şehir (İstanbul) gösterilir.

Dış servislere az istek gitsin diye adres koordinatları veritabanında kalıcı,
tahminler bellekte bir saat saklanır. Servis cevap vermezse uç nokta hata
yerine "available: false" döner; arayüz o zaman satırı gizler.
"""
import json
import os
import re
import threading
import time
from datetime import date as Day, timedelta
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request as UrlRequest, urlopen

from fastapi import HTTPException, Request

FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
GEOCODE_URL = "https://nominatim.openstreetmap.org/search"
USER_AGENT = "askimiz-calendar/1.0 (self-hosted couple calendar)"
FORECAST_DAYS = 16
CERTAIN_DAYS = 7          # bundan sonrası "kesinleşmedi" diye işaretlenir
FORECAST_TTL = 3600

DEFAULT_LABEL = os.environ.get("WEATHER_DEFAULT_LABEL", "İstanbul")
DEFAULT_LAT = float(os.environ.get("WEATHER_DEFAULT_LAT", "41.0082"))
DEFAULT_LON = float(os.environ.get("WEATHER_DEFAULT_LON", "28.9784"))

# WMO hava kodu → (simge, açıklama)
WMO = {
    0: ("☀️", "Açık"), 1: ("🌤️", "Az bulutlu"), 2: ("⛅", "Parçalı bulutlu"), 3: ("☁️", "Kapalı"),
    45: ("🌫️", "Sisli"), 48: ("🌫️", "Kırağılı sis"),
    51: ("🌦️", "Hafif çisenti"), 53: ("🌦️", "Çisenti"), 55: ("🌦️", "Yoğun çisenti"),
    56: ("🌧️", "Donan çisenti"), 57: ("🌧️", "Donan çisenti"),
    61: ("🌧️", "Hafif yağmur"), 63: ("🌧️", "Yağmur"), 65: ("🌧️", "Kuvvetli yağmur"),
    66: ("🌧️", "Donan yağmur"), 67: ("🌧️", "Donan yağmur"),
    71: ("🌨️", "Hafif kar"), 73: ("🌨️", "Kar"), 75: ("❄️", "Yoğun kar"), 77: ("🌨️", "Kar taneleri"),
    80: ("🌦️", "Sağanak"), 81: ("🌧️", "Kuvvetli sağanak"), 82: ("⛈️", "Şiddetli sağanak"),
    85: ("🌨️", "Kar sağanağı"), 86: ("❄️", "Yoğun kar sağanağı"),
    95: ("⛈️", "Gök gürültülü fırtına"), 96: ("⛈️", "Dolulu fırtına"), 99: ("⛈️", "Dolulu fırtına"),
}


def _get_json(url, params):
    """Testler bu fonksiyonu değiştirir; ağ erişimi yalnız buradan geçer."""
    req = UrlRequest(f"{url}?{urlencode(params)}", headers={"User-Agent": USER_AGENT})
    with urlopen(req, timeout=10) as response:
        return json.loads(response.read().decode("utf-8"))


def parse_day(value):
    try:
        return Day.fromisoformat(value)
    except (TypeError, ValueError):
        raise HTTPException(400, "Tarih YYYY-AA-GG biçiminde olmalı.")


# OSM'deki adlar kısaltmasız: "Camekan Sk." → "Camekan Sokağı"
ABBREVIATIONS = (
    (r"\b(sk|sok)\.?(?=\s|,|/|$)", "Sokağı"), (r"\b(cd|cad)\.?(?=\s|,|/|$)", "Caddesi"),
    (r"\b(mah|mh)\.?(?=\s|,|/|$)", "Mahallesi"), (r"\b(blv|bulv)\.?(?=\s|,|/|$)", "Bulvarı"),
)


def candidates(query, limit=4):
    """Adresin bulunması kolaylaşan sadeleştirmeleri: önce tamamı, sonra
    "No:1/d" gibi kapı numaraları atılıp "Beyoğlu/İstanbul" virgüle çevrilmiş
    hali, ardından baştan birer parça düşürülerek semt ve şehre kadar."""
    out = [query.strip()]
    cleaned = re.sub(r"\b(no|daire|d|kat|k)\s*[:.]\s*[\w/-]+", ",", query, flags=re.I)
    for short, full in ABBREVIATIONS:
        cleaned = re.sub(short, full, cleaned, flags=re.I)
    parts = [p.strip(" .") for p in re.split(r"[,/]", cleaned) if p.strip(" .")]
    for i in range(len(parts) - 1):
        out.append(", ".join(parts[i:]))
    seen, result = set(), []
    for q in out:
        if q and q.lower() not in seen:
            seen.add(q.lower())
            result.append(q)
    return result[:limit]


def register(app, core):
    with core.db() as c:
        c.execute("""
            create table if not exists weather_geocache(
                query text primary key,
                lat real,
                lon real,
                created text default current_timestamp
            )
        """)

    forecasts = {}            # (lat, lon) → (zaman, günlük veri)
    geocode_lock = threading.Lock()
    last_geocode = [0.0]      # Nominatim: saniyede en fazla bir istek

    def nominatim(query):
        with geocode_lock:
            wait = 1.0 - (time.monotonic() - last_geocode[0])
            if wait > 0:
                time.sleep(wait)
            try:
                rows = _get_json(GEOCODE_URL, {
                    "q": query, "format": "jsonv2", "limit": 1, "accept-language": "tr",
                    # varsayılan şehrin çevresini öne çıkar, dışını dışlama
                    "viewbox": f"{DEFAULT_LON - 0.6},{DEFAULT_LAT + 0.4},{DEFAULT_LON + 0.6},{DEFAULT_LAT - 0.4}",
                })
            finally:
                last_geocode[0] = time.monotonic()
        if rows:
            return float(rows[0]["lat"]), float(rows[0]["lon"])
        return None

    def geocode(query):
        """Koordinat ya da None. Bulunamayan adres de saklanır, tekrar sorulmaz."""
        key = " ".join(query.lower().split())
        with core.db() as c:
            row = c.execute("select lat, lon from weather_geocache where query=?", (key,)).fetchone()
        if row:
            return (row["lat"], row["lon"]) if row["lat"] is not None else None
        found = None
        for candidate in candidates(query):
            found = nominatim(candidate)
            if found:
                break
        with core.db() as c:
            c.execute("insert or replace into weather_geocache(query, lat, lon) values(?,?,?)",
                      (key, *(found or (None, None))))
        return found

    def resolve(place):
        """Mekan metnini (etiket, lat, lon, bulundu mu) olarak çözer."""
        place = place.strip()[:300]
        if not place:
            return DEFAULT_LABEL, DEFAULT_LAT, DEFAULT_LON, True
        with core.db() as c:
            row = c.execute("select name, address from places where lower(trim(name))=lower(?) "
                            "and trim(address)<>'' order by id desc limit 1", (place,)).fetchone()
        query = row["address"] if row else place
        found = geocode(query)
        if not found and row:
            found = geocode(row["name"])
        if not found:
            return DEFAULT_LABEL, DEFAULT_LAT, DEFAULT_LON, False
        return (row["name"] if row else place), found[0], found[1], True

    def daily(lat, lon):
        key = (round(lat, 2), round(lon, 2))
        hit = forecasts.get(key)
        if hit and time.monotonic() - hit[0] < FORECAST_TTL:
            return hit[1]
        data = _get_json(FORECAST_URL, {
            "latitude": key[0], "longitude": key[1], "timezone": "auto",
            "forecast_days": FORECAST_DAYS,
            "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max",
        })["daily"]
        forecasts[key] = (time.monotonic(), data)
        return data

    @app.get("/api/weather")
    def weather(r: Request, date: str, place: str = ""):
        core.auth(r)
        day = parse_day(date)
        today = Day.today()
        ahead = (day - today).days
        result = {"date": day.isoformat(), "days_ahead": ahead, "available": False}
        if ahead < 0:
            return {**result, "reason": "past"}
        if ahead >= FORECAST_DAYS:
            opens = day - timedelta(days=FORECAST_DAYS - 1)
            return {**result, "reason": "too_far", "opens_on": opens.isoformat(),
                    "opens_in": (opens - today).days}
        try:
            label, lat, lon, matched = resolve(place)
            data = daily(lat, lon)
        except (HTTPError, URLError, TimeoutError, OSError, ValueError, KeyError) as e:
            print(f"[WEATHER] alınamadı: {type(e).__name__}: {e}", flush=True)
            return {**result, "reason": "unavailable"}
        try:
            i = data["time"].index(day.isoformat())
        except ValueError:
            return {**result, "reason": "unavailable"}
        code = data["weather_code"][i]
        icon, text = WMO.get(code, ("🌡️", "Bilinmiyor"))
        return {
            **result,
            "available": True,
            "tentative": ahead > CERTAIN_DAYS,
            "location": {"label": label, "matched": matched, "asked": place.strip()[:300]},
            "max": data["temperature_2m_max"][i],
            "min": data["temperature_2m_min"][i],
            "precip": data["precipitation_probability_max"][i],
            "code": code,
            "icon": icon,
            "text": text,
        }
