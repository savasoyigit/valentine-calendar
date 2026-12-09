"""Uçtan uca duman testleri: kurulum sihirbazı → giriş → özellikler → ayarlar.

Uygulama modül düzeyinde durum tuttuğu için testler tek süreçte, sırayla çalışır.
"""
import base64
import importlib
import json
import os
import stat
import struct
import sys
import zlib
from datetime import date, timedelta
from pathlib import Path
from urllib.error import URLError

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
CONFIG_KEYS = (
    "SITE_SECRET", "BASE_URL", "DB_PATH", "RELATIONSHIP_START", "LOGIN_CREDENTIALS", "PEOPLE",
    "VAPID_PUBLIC_KEY", "VAPID_PRIVATE_KEY", "VAPID_SUBJECT", "IMMICH_URL", "IMMICH_API_KEY",
    "IMMICH_ALBUM_NAME", "INSTANT_ALBUM_NAME", "SMTP_HOST", "SMTP_PORT", "SMTP_USER", "SMTP_PASS",
)


def tiny_png():
    raw = b"".join(b"\x00" + b"\xd9\x46\x6f" * 4 for _ in range(4))

    def chunk(kind, data):
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))

    header = struct.pack(">IIBBBBB", 4, 4, 8, 2, 0, 0, 0)
    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")
    return "data:image/png;base64," + base64.b64encode(png).decode()


@pytest.fixture(scope="module")
def env(tmp_path_factory):
    data_dir = tmp_path_factory.mktemp("data")
    saved = {k: os.environ.pop(k, None) for k in CONFIG_KEYS + ("DATA_DIR",)}
    os.environ["DATA_DIR"] = str(data_dir)
    sys.path.insert(0, str(ROOT))
    for name in ("app", "core", "config_store", "setup_wizard", "settings_api"):
        sys.modules.pop(name, None)
    import app as app_module
    client = TestClient(app_module.app)
    yield {"client": client, "data": data_dir, "app": app_module}
    for k, v in saved.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v


def token(env):
    return (env["data"] / ".setup-token").read_text().strip()


def test_setup_page_shown_when_unconfigured(env):
    c = env["client"]
    r = c.get("/")
    assert r.status_code == 200 and "Kurulum kodu" in r.text
    assert c.post("/api/login", json={"username": "a", "password": "b"}).status_code in (404, 405)


def test_wrong_setup_token_rejected(env):
    r = env["client"].post("/api/setup/verify", json={"token": "YANLIS"})
    assert r.status_code == 401


def test_complete_setup(env):
    c = env["client"]
    body = {
        "token": token(env).lower(),
        "base_url": "http://localhost:8000/",
        "relationship_start": "2022-11-22",
        "people": [
            {"name": "Ada", "email": "ada@example.com", "password": "parola-ada", "photo": tiny_png()},
            {"name": "Deniz", "email": "", "password": "parola-deniz"},
        ],
        "immich": {"url": "", "api_key": ""},
        "smtp": {"host": ""},
    }
    bad = dict(body, people=[body["people"][0], dict(body["people"][1], name="ADA")])
    assert c.post("/api/setup/complete", json=bad).status_code == 400

    r = c.post("/api/setup/complete", json=body)
    assert r.status_code == 200, r.text
    assert r.json()["usernames"] == ["ada", "deniz"]

    cfg_path = env["data"] / "config.json"
    assert stat.S_IMODE(cfg_path.stat().st_mode) == 0o600
    cfg = json.loads(cfg_path.read_text())
    assert cfg["BASE_URL"] == "http://localhost:8000"
    assert cfg["VAPID_PUBLIC_KEY"] and cfg["VAPID_PRIVATE_KEY"]
    assert "parola-ada" not in cfg_path.read_text()
    assert (env["data"] / "profile-images" / "ada.png").is_file()


def test_setup_closed_after_install(env):
    c = env["client"]
    assert c.post("/api/setup/verify", json={"token": "x"}).status_code == 404
    assert not (env["data"] / ".setup-token").exists()
    assert "Kurulum kodu" not in c.get("/").text


def test_login_over_plain_http(env):
    c = env["client"]
    assert c.get("/api/me").status_code == 401
    assert c.post("/api/login", json={"username": "ada", "password": "yanlis"}).status_code == 401
    r = c.post("/api/login", json={"username": "ADA", "password": "parola-ada"})
    assert r.status_code == 200
    assert "secure" not in r.headers["set-cookie"].lower()
    me = c.get("/api/me").json()
    assert me == {"ok": True, "name": "Ada", "since": "2022-11-22"}


@pytest.mark.parametrize("post_url,body,get_url", [
    ("/api/events", {"title": "Akşam yemeği", "date": "2030-01-01", "proposed_by": "Ada"}, "/api/events"),
    ("/api/notes", {"date": "2030-01-01", "text": "Merhaba"}, "/api/notes"),
    ("/api/shared-notes", {"title": "Liste", "text": "Not"}, "/api/shared-notes"),
    ("/api/shopping", {"title": "Market"}, "/api/shopping"),
    ("/api/wishlist", {"title": "Kitap"}, "/api/wishlist"),
    ("/api/special-days", {"title": "Yıldönümü", "date": "2022-11-22"}, "/api/special-days"),
    ("/api/watchlist", {"title": "Film"}, "/api/watchlist"),
    ("/api/memories", {"title": "İlk kahve", "date": "2023-01-01"}, "/api/memories"),
])
def test_features_work_on_fresh_database(env, post_url, body, get_url):
    c = env["client"]
    assert c.post(post_url, json=body).status_code == 200
    r = c.get(get_url)
    assert r.status_code == 200 and r.json()


def test_static_assets(env):
    c = env["client"]
    assert c.get("/manifest.json").json()["icons"][0]["src"].startswith("/icons/icon-192.png?v=")
    assert c.get("/icons/icon-192.png").headers["content-type"] == "image/png"
    assert c.get("/icons/../core.py").status_code == 404
    assert c.get("/profile-images/ada.png").status_code == 200
    assert c.get("/api/push/public-key").json()["publicKey"]


def test_settings_never_expose_secrets(env):
    s = env["client"].get("/api/settings").json()
    flat = json.dumps(s)
    cfg = json.loads((env["data"] / "config.json").read_text())
    for key in ("SITE_SECRET", "LOGIN_CREDENTIALS", "VAPID_PRIVATE_KEY"):
        assert cfg[key] not in flat
    assert s["me"] == {"name": "Ada", "has_photo": True}
    assert s["locked"] == []


def test_change_general_settings(env):
    c = env["client"]
    assert c.put("/api/settings/general", json={"base_url": "ftp://x", "relationship_start": ""}).status_code == 400
    r = c.put("/api/settings/general", json={"base_url": "https://takvim.example.com", "relationship_start": "2021-05-01"})
    assert r.status_code == 200
    assert c.get("/api/me").json()["since"] == "2021-05-01"
    assert json.loads((env["data"] / "config.json").read_text())["BASE_URL"] == "https://takvim.example.com"


def test_smtp_and_immich_toggle(env):
    c = env["client"]
    assert c.put("/api/settings/smtp", json={"host": "smtp.example.com", "user": "a@example.com"}).status_code == 400
    assert c.put("/api/settings/smtp", json={"host": "smtp.example.com", "user": "a@example.com", "password": "x"}).status_code == 200
    s = c.get("/api/settings").json()
    assert s["smtp"]["enabled"] and s["smtp"]["has_password"] and "password" not in s["smtp"]
    assert c.put("/api/settings/smtp", json={"host": ""}).status_code == 200
    assert not c.get("/api/settings").json()["smtp"]["enabled"]

    assert c.put("/api/settings/immich", json={"url": "http://immich.local:2283", "api_key": "k"}).status_code == 200
    assert c.get("/api/settings").json()["immich"]["enabled"]
    assert c.put("/api/settings/immich", json={"disable": True}).status_code == 200
    assert not c.get("/api/settings").json()["immich"]["enabled"]


def test_profile_photo(env):
    c = env["client"]
    assert c.delete("/api/settings/photo").json()["removed"] is True
    assert c.get("/profile-images/ada.png").status_code == 404
    assert c.post("/api/settings/photo", json={"photo": "data:image/png;base64,AAAA"}).status_code == 400
    assert c.post("/api/settings/photo", json={"photo": tiny_png()}).status_code == 200
    assert c.get("/profile-images/ada.png").status_code == 200


def test_change_password(env):
    c = env["client"]
    assert c.post("/api/settings/password", json={"current": "yanlis", "new": "yeni-parola-1"}).status_code == 400
    assert c.post("/api/settings/password", json={"current": "parola-ada", "new": "kisa"}).status_code == 400
    assert c.post("/api/settings/password", json={"current": "parola-ada", "new": "yeni-parola-1"}).status_code == 200
    c.post("/api/logout")
    c.cookies.clear()
    assert c.post("/api/login", json={"username": "ada", "password": "parola-ada"}).status_code == 401
    assert c.post("/api/login", json={"username": "ada", "password": "yeni-parola-1"}).status_code == 200
    # Diğer kişinin şifresi etkilenmemeli
    assert c.post("/api/login", json={"username": "deniz", "password": "parola-deniz"}).status_code == 200


def test_places(env):
    c = env["client"]
    c.cookies.clear()
    assert c.post("/api/login", json={"username": "ada", "password": "yeni-parola-1"}).status_code == 200
    assert c.post("/api/places", json={"name": " "}).status_code == 400
    assert c.post("/api/places", json={"name": "X", "rating": 6}).status_code == 400
    assert c.post("/api/places", json={"name": "X", "url": "javascript:alert(1)"}).status_code == 400

    r = c.post("/api/places", json={
        "name": "Moda Kahvecisi", "rating": 4, "address": "Moda, Kadıköy",
        "url": "instagram.com/moda", "note": "Filtre kahvesi efsane", "status": "visited",
    })
    assert r.status_code == 200
    cafe = r.json()["id"]
    wish = c.post("/api/places", json={"name": "Yeni Bistro", "rating": 5, "status": "wishlist"}).json()["id"]

    places = {p["id"]: p for p in c.get("/api/places").json()}
    assert places[cafe]["url"] == "https://instagram.com/moda"
    assert places[cafe]["ratings"] == {"Ada": 4} and places[cafe]["avg"] == 4
    assert places[wish]["ratings"] == {}  # gidilecek mekana puan yazılmaz

    # Diğer kişi puanlar; iki puan ayrı tutulur ve bildirim gider
    c.cookies.clear()
    c.post("/api/login", json={"username": "deniz", "password": "parola-deniz"})
    assert c.put(f"/api/places/{cafe}/rating", json={"rating": 5}).status_code == 200
    p = {x["id"]: x for x in c.get("/api/places").json()}[cafe]
    assert p["ratings"] == {"Ada": 4, "Deniz": 5} and p["avg"] == 4.5
    # Gidilecek mekana puan vermek onu "gittik" yapar
    c.put(f"/api/places/{wish}/rating", json={"rating": 3})
    assert {x["id"]: x for x in c.get("/api/places").json()}[wish]["status"] == "visited"

    c.cookies.clear()
    c.post("/api/login", json={"username": "ada", "password": "yeni-parola-1"})
    notes = c.get("/api/notifications").json()
    assert any(n["target"] == f"place:{cafe}" for n in notes)

    # Düzenleme kendi puanını değiştirir, diğerininkine dokunmaz
    assert c.put(f"/api/places/{cafe}", json={"name": "Moda Kahvecisi ☕", "rating": 2, "status": "visited"}).status_code == 200
    p = {x["id"]: x for x in c.get("/api/places").json()}[cafe]
    assert p["name"] == "Moda Kahvecisi ☕" and p["ratings"] == {"Ada": 2, "Deniz": 5}

    assert c.delete(f"/api/places/{cafe}").status_code == 200
    assert c.delete(f"/api/places/{cafe}").status_code == 404
    assert cafe not in {x["id"] for x in c.get("/api/places").json()}


def test_pending_plans_and_in_app_accept(env):
    c = env["client"]
    c.cookies.clear()
    c.post("/api/login", json={"username": "ada", "password": "yeni-parola-1"})
    eid = c.post("/api/events", json={"title": "Sinema", "date": "2031-02-14", "proposed_by": "Ada"}).json()["id"]
    d = c.get("/api/dashboard").json()
    assert eid in [e["id"] for e in d["pending_out"]] and not any(e["id"] == eid for e in d["pending_in"])
    # Kendi önerine cevap verilemez
    assert c.post(f"/api/events/{eid}/accept").status_code == 403
    assert c.get(f"/api/events/{eid}/respond").status_code == 403

    c.cookies.clear()
    c.post("/api/login", json={"username": "deniz", "password": "parola-deniz"})
    d = c.get("/api/dashboard").json()
    assert eid in [e["id"] for e in d["pending_in"]]
    link = c.get(f"/api/events/{eid}/respond").json()["url"]
    assert link.startswith("/r/") and "Kabul ediyorum" in c.get(link).text
    assert c.post(f"/api/events/{eid}/accept").status_code == 200
    assert c.post(f"/api/events/{eid}/accept").status_code == 404  # ikinci kez olmaz
    assert c.get(link).text.count("geçerli değil") == 1

    c.cookies.clear()
    c.post("/api/login", json={"username": "ada", "password": "yeni-parola-1"})
    notes = c.get("/api/notifications").json()
    assert any(n["type"] == "accepted" and n["target"] == f"calendar:{eid}" for n in notes)
    assert c.get("/api/dashboard").json()["pending_out"] == [] or all(
        e["id"] != eid for e in c.get("/api/dashboard").json()["pending_out"])


def test_ares_icon_served(env):
    r = env["client"].get("/icons/ares.svg")
    assert r.status_code == 200 and "<svg" in r.text


def login_as(c, user, password):
    c.cookies.clear()
    assert c.post("/api/login", json={"username": user, "password": password}).status_code == 200


def test_personal_space_mutes_push(env):
    core = sys.modules["core"]
    c = env["client"]
    pushes = []
    original_webpush = core.webpush
    core.webpush = lambda **kw: pushes.append(kw)
    try:
        with core.db() as db:
            for user, ep in (("Ada", "https://push.example/ada"), ("Deniz", "https://push.example/deniz")):
                db.execute("insert or ignore into push_subscriptions(user,endpoint,p256dh,auth) values(?,?,?,?)",
                           (user, ep, "k", "a"))

        login_as(c, "deniz", "parola-deniz")
        assert c.put("/api/space", json={"away": True, "until": "2000-01-01T00:00:00Z"}).status_code == 400
        assert c.put("/api/space", json={"away": True, "note": "biraz yorgunum"}).status_code == 200
        s = c.get("/api/space").json()
        assert s["me"]["away"] and s["me"]["note"] == "biraz yorgunum"
        # Ada'ya "kendi alanında" bildirimi push olarak gitti
        assert any(p["subscription_info"]["endpoint"].endswith("/ada") for p in pushes)

        login_as(c, "ada", "yeni-parola-1")
        assert c.get("/api/space").json()["partner"]["away"] is True
        pushes.clear()
        c.post("/api/places", json={"name": "Sessiz test", "status": "wishlist"})
        assert not any(p["subscription_info"]["endpoint"].endswith("/deniz") for p in pushes)  # susturuldu

        login_as(c, "deniz", "parola-deniz")
        r = c.put("/api/space", json={"away": False}).json()
        assert r["missed"] >= 1  # uygulama içi bildirim yine kaydedildi
        assert c.get("/api/space").json()["me"]["away"] is False

        pushes.clear()
        login_as(c, "ada", "yeni-parola-1")
        c.post("/api/places", json={"name": "Artık sesli", "status": "wishlist"})
        assert any(p["subscription_info"]["endpoint"].endswith("/deniz") for p in pushes)

        # Süre dolunca kendiliğinden döner
        with core.db() as db:
            db.execute("insert or replace into personal_space(user,since,until,note) values('Ada','2020-01-01T00:00:00Z','2020-01-01T01:00:00Z','')")
        assert c.get("/api/space").json()["me"]["away"] is False
        core.app.state.space_expire_due()
        with core.db() as db:
            assert db.execute("select count(*) n from personal_space").fetchone()["n"] == 0
    finally:
        core.webpush = original_webpush


def test_time_capsule_stays_sealed(env):
    core = sys.modules["core"]
    c = env["client"]
    login_as(c, "ada", "yeni-parola-1")
    assert c.post("/api/capsules", json={"body": "x", "open_at": "2001-01-01T00:00:00Z"}).status_code == 400
    assert c.post("/api/capsules", json={"body": "  ", "open_at": "2099-01-01T00:00:00Z"}).status_code == 400
    i = c.post("/api/capsules", json={"title": "Yıldönümü", "body": "Seni seviyorum", "open_at": "2099-11-22T06:00:00Z"}).json()["id"]
    mine = next(x for x in c.get("/api/capsules").json() if x["id"] == i)
    assert mine["mine"] and mine["body"] == "Seni seviyorum"

    login_as(c, "deniz", "parola-deniz")
    raw = c.get("/api/capsules").text
    assert "Seni seviyorum" not in raw and "Yıldönümü" not in raw
    sealed = next(x for x in c.get("/api/capsules").json() if x["id"] == i)
    assert sealed["unlocked"] is False and "body" not in sealed
    assert c.post(f"/api/capsules/{i}/read").status_code == 403
    assert c.delete(f"/api/capsules/{i}").status_code == 404  # başkasının mektubu

    # Zaman gelir: zamanlayıcı bir kez bildirim gönderir
    with core.db() as db:
        db.execute("update capsules set open_at='2020-01-01T00:00:00Z' where id=?", (i,))
    assert core.app.state.capsules_deliver_due() >= 1
    assert core.app.state.capsules_deliver_due() == 0
    assert any(n["target"] == f"capsule:{i}" and "açıldı" in n["title"] for n in c.get("/api/notifications").json())
    opened = c.post(f"/api/capsules/{i}/read").json()
    assert opened["body"] == "Seni seviyorum"

    login_as(c, "ada", "yeni-parola-1")
    assert any("okudu" in n["title"] for n in c.get("/api/notifications").json())
    assert c.delete(f"/api/capsules/{i}").status_code == 409  # açılmış mektup silinmez


# ---------------------------------------------------------------- güvenlik

def client_from(env, ip):
    return TestClient(env["app"].app, client=(ip, 40000))


def test_security_headers_and_hidden_api_schema(env):
    c = env["client"]
    r = c.get("/")
    assert r.headers["x-frame-options"] == "DENY"
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["referrer-policy"] == "same-origin"
    assert c.get("/openapi.json").status_code == 404
    assert c.get("/docs").status_code == 404
    # Başlığa doğrudan güvenilmez; şemayı uvicorn --proxy-headers çözer
    assert "strict-transport-security" not in c.get("/", headers={"x-forwarded-proto": "https"}).headers
    https = TestClient(env["app"].app, base_url="https://testserver").get("/")
    assert "max-age" in https.headers["strict-transport-security"]


def test_profile_photos_require_login(env):
    anon = client_from(env, "203.0.113.9")
    assert anon.get("/profile-images/ada.png").status_code == 401
    login_as(env["client"], "ada", "yeni-parola-1")
    assert env["client"].get("/profile-images/ada.png").status_code == 200


def test_forged_old_and_expired_cookies_rejected(env):
    core = sys.modules["core"]
    anon = client_from(env, "203.0.113.10")
    for value in ("0.123.deadbeef", "garbage", "", "x" * 43):
        anon.cookies.set("t", value)
        assert anon.get("/api/me").status_code == 401
    # Süresi dolmuş oturum
    with core.db() as db:
        db.execute("insert into sessions(token_hash,user_index,pw_fp,created,last_seen) values(?,?,?,?,?)",
                   (core._hash_token("eski-anahtar"), 0, core.password_fingerprint(0),
                    int(core.time.time()) - core.SESSION_MAX_AGE - 10, 0))
    anon.cookies.set("t", "eski-anahtar")
    assert anon.get("/api/me").status_code == 401


def test_logout_revokes_copied_cookie_but_keeps_other_devices(env):
    phone = client_from(env, "198.51.100.11")
    laptop = client_from(env, "198.51.100.12")
    login_as(phone, "ada", "yeni-parola-1")
    login_as(laptop, "ada", "yeni-parola-1")
    stolen = phone.cookies.get("t")
    assert phone.post("/api/logout").status_code == 200
    thief = client_from(env, "192.0.2.99")
    thief.cookies.set("t", stolen)
    assert thief.get("/api/me").status_code == 401        # kopyalanmış çerez artık işe yaramaz
    assert laptop.get("/api/me").status_code == 200       # diğer cihaz açık


def test_password_change_via_env_ends_sessions(env):
    core = sys.modules["core"]
    c = client_from(env, "198.51.100.13")
    login_as(c, "deniz", "parola-deniz")
    user = core.login_user_for(1)
    saved = user["encoded"]
    try:
        user["encoded"] = "pbkdf2_sha256:310000:00:11"   # .env'de şifre değişip servis yeniden başlamış gibi
        assert c.get("/api/me").status_code == 401
    finally:
        user["encoded"] = saved


def test_logout_others_and_password_change_end_other_sessions(env):
    phone = client_from(env, "198.51.100.1")
    laptop = client_from(env, "198.51.100.2")
    login_as(phone, "ada", "yeni-parola-1")
    login_as(laptop, "ada", "yeni-parola-1")
    assert phone.get("/api/me").status_code == 200 and laptop.get("/api/me").status_code == 200

    assert phone.post("/api/logout-others").status_code == 200
    assert phone.get("/api/me").status_code == 200      # bu cihaz açık kaldı
    assert laptop.get("/api/me").status_code == 401     # diğeri düştü

    login_as(laptop, "ada", "yeni-parola-1")
    assert laptop.post("/api/settings/password", json={"current": "yeni-parola-1", "new": "yeni-parola-2"}).status_code == 200
    assert laptop.get("/api/me").status_code == 200     # şifreyi değiştiren cihaz açık
    assert phone.get("/api/me").status_code == 401      # eski şifreyle açılmış oturum düştü
    # Testlerin geri kalanı için şifreyi geri al
    assert laptop.post("/api/settings/password", json={"current": "yeni-parola-2", "new": "yeni-parola-1"}).status_code == 200


def test_stranger_cannot_lock_out_real_user(env):
    core = sys.modules["core"]
    core.fails.clear()
    attacker = client_from(env, "192.0.2.66")
    for _ in range(3):
        assert attacker.post("/api/login", json={"username": "deniz", "password": "yanlis"}).status_code == 401
    assert attacker.post("/api/login", json={"username": "deniz", "password": "yanlis"}).status_code == 429
    # Deniz kendi cihazından girebiliyor
    login_as(client_from(env, "198.51.100.7"), "deniz", "parola-deniz")

    # Saldırgan IP'si farklı kullanıcı adlarıyla da sınırsız deneyemez
    other = client_from(env, "192.0.2.67")
    for k in range(10):
        other.post("/api/login", json={"username": f"x{k}", "password": "y"})
    assert other.post("/api/login", json={"username": "ada", "password": "y"}).status_code == 429
    assert all(key[0] != "user" or key[1] in ("ada", "deniz") for key in core.fails)  # sözlük şişmez

    # Ada'nın kendi telefonu (daha önce giriş yapmış, tanınan cihaz)
    own_phone = client_from(env, "198.51.100.8")
    login_as(own_phone, "ada", "yeni-parola-1")
    own_phone.post("/api/logout")

    # Çok sayıda IP'den dağıtık saldırıda genel sınır devreye girer...
    core.fails.clear()
    for k in range(core.LOGIN_LIMITS["user"]):
        client_from(env, f"10.0.{k // 250}.{k % 250}").post("/api/login", json={"username": "ada", "password": "y"})
    new_device = client_from(env, "198.51.100.9")
    assert new_device.post("/api/login", json={"username": "ada", "password": "yeni-parola-1"}).status_code == 429
    # ...ama tanınan cihaz kilide takılmaz
    assert own_phone.post("/api/login", json={"username": "ada", "password": "yeni-parola-1"}).status_code == 200
    # Sahte cihaz çerezi işe yaramaz
    forged = client_from(env, "198.51.100.10")
    forged.cookies.set("d", "0.deadbeef")
    assert forged.post("/api/login", json={"username": "ada", "password": "yeni-parola-1"}).status_code == 429
    core.fails.clear()


def test_setup_wizard_also_sends_security_headers(tmp_path):
    sys.path.insert(0, str(ROOT))
    import setup_wizard
    r = TestClient(setup_wizard.app).get("/")
    assert r.headers["x-frame-options"] == "DENY"


ASSET = "6f1c2d3e-4a5b-4c6d-8e7f-0a1b2c3d4e5f"
OTHER_ASSET = "11111111-2222-4333-8444-555555555555"


def test_urls_are_validated_against_stored_xss(env):
    c = env["client"]
    login_as(c, "ada", "yeni-parola-1")
    for bad in ("javascript:alert(1)", " JavaScript:alert(1)", "data:text/html,x", "vbscript:x"):
        r = c.post("/api/wishlist", json={"title": "x", "url": bad})
        assert r.status_code == 422 and "http" in r.json()["detail"]
        assert c.post("/api/watchlist", json={"title": "x", "poster_url": bad}).status_code == 422
    assert c.post("/api/wishlist", json={"title": "Kitap", "url": "example.com/kitap"}).status_code == 200
    assert any(w["url"] == "https://example.com/kitap" for w in c.get("/api/wishlist").json())
    wid = c.get("/api/wishlist").json()[0]["id"]
    assert c.put(f"/api/wishlist/{wid}", json={"title": "x", "url": "javascript:alert(1)"}).status_code == 422


def test_immich_access_limited_to_shared_album(env):
    core = sys.modules["core"]
    c = env["client"]
    login_as(c, "ada", "yeni-parola-1")
    assert c.get("/api/immich/albums").status_code in (404, 405)
    original = core.album_asset_ids
    core.album_asset_ids = lambda: frozenset({ASSET})
    try:
        mid = c.post("/api/memories", json={"title": "Test", "date": "2024-01-01"}).json()["id"]
        assert c.post(f"/api/memories/{mid}/photos", json={"asset_id": "../users/me"}).status_code == 422
        assert c.post(f"/api/memories/{mid}/photos", json={"asset_id": OTHER_ASSET}).status_code == 400
        assert c.post(f"/api/memories/{mid}/photos", json={"asset_id": ASSET}).status_code == 200
        for bad in ("..%2F..%2Fusers%2Fme", "not-a-uuid", OTHER_ASSET):
            assert c.get(f"/api/immich/photos/{bad}/thumbnail").status_code == 404
    finally:
        core.album_asset_ids = original


def test_push_subscription_only_to_known_services(env):
    c = env["client"]
    login_as(c, "ada", "yeni-parola-1")
    keys = {"p256dh": "k", "auth": "a"}
    for bad in ("http://fcm.googleapis.com/x", "https://evil.example/collect", "https://fcm.googleapis.com.evil.example/x",
                "https://127.0.0.1/x"):
        assert c.post("/api/push/subscribe", json={"endpoint": bad, "keys": keys}).status_code == 400
    for good in ("https://fcm.googleapis.com/fcm/send/abc", "https://web.push.apple.com/abc",
                 "https://updates.push.services.mozilla.com/wpush/v2/abc"):
        assert c.post("/api/push/subscribe", json={"endpoint": good, "keys": keys}).status_code == 200


def test_settings_never_send_stored_secrets_to_new_address(env):
    core = sys.modules["core"]
    c = env["client"]
    login_as(c, "ada", "yeni-parola-1")
    assert c.put("/api/settings/immich", json={"url": "http://immich.local:2283", "api_key": "gizli-anahtar"}).status_code == 200
    calls = []
    original = sys.modules["setup_wizard"].immich_check
    sys.modules["setup_wizard"].immich_check = lambda url, key: calls.append((url, key)) or "ok"
    try:
        # Yeni adres + boş anahtar: kayıtlı anahtar gönderilmez
        assert c.post("/api/settings/immich/test", json={"url": "https://evil.example"}).status_code == 400
        assert c.put("/api/settings/immich", json={"url": "https://evil.example"}).status_code == 400
        assert core.IMMICH_URL == "http://immich.local:2283"
        # Kayıtlı adres + boş anahtar: kayıtlı anahtar kullanılabilir
        assert c.post("/api/settings/immich/test", json={"url": "http://immich.local:2283"}).status_code == 200
        assert calls == [("http://immich.local:2283", "gizli-anahtar")]
    finally:
        sys.modules["setup_wizard"].immich_check = original
        c.put("/api/settings/immich", json={"disable": True})

    assert c.put("/api/settings/smtp", json={"host": "smtp.example.com", "user": "a@example.com", "password": "smtp-sifre"}).status_code == 200
    sent = []
    original = sys.modules["setup_wizard"].smtp_check
    sys.modules["setup_wizard"].smtp_check = lambda s, to="": sent.append(s.password)
    try:
        assert c.post("/api/settings/smtp/test", json={"host": "evil.example", "user": "a@example.com"}).status_code == 400
        assert c.post("/api/settings/smtp/test", json={"host": "smtp.example.com", "user": "x@evil.example"}).status_code == 400
        assert c.put("/api/settings/smtp", json={"host": "evil.example", "user": "a@example.com"}).status_code == 400
        assert sent == []
        assert c.post("/api/settings/smtp/test", json={"host": "smtp.example.com", "user": "a@example.com"}).status_code == 200
        assert sent == ["smtp-sifre"]
    finally:
        sys.modules["setup_wizard"].smtp_check = original
        c.put("/api/settings/smtp", json={"host": ""})


def test_decline_link_is_bounded_and_validated(env):
    core = sys.modules["core"]
    c = env["client"]
    login_as(c, "ada", "yeni-parola-1")
    eid = c.post("/api/events", json={"title": "Konser", "date": "2031-03-01", "proposed_by": "Ada"}).json()["id"]
    tok = core.get_ev(eid)["token"]
    anon = client_from(env, "203.0.113.50")
    # Geçersiz bağlantıda gövde hiç okunmaz
    assert "geçerli değil" in anon.post("/r/yok/decline", content=b"x" * 100000).text
    assert anon.post(f"/r/{tok}/decline", content=b"reason=" + b"x" * 20000,
                     headers={"content-type": "application/x-www-form-urlencoded"}).status_code == 413
    past = anon.post(f"/r/{tok}/decline", data={"reason": "olmaz", "date": "2001-01-01"})
    assert "ileri bir tarih" in past.text and core.get_ev(eid)["date"] == "2031-03-01"
    ok = anon.post(f"/r/{tok}/decline", data={"reason": "o gün işim var", "date": "2031-03-08", "time": "25:99"})
    assert "iletildi" in ok.text
    e = core.get_ev(eid)
    assert e["date"] == "2031-03-08" and e["time"] == ""
    # Tarihi geçmiş önerinin bağlantısı çalışmaz
    with core.db() as db:
        db.execute("update events set date='2001-01-01' where id=?", (eid,))
    assert "geçerli değil" in anon.get(f"/r/{e['token']}").text


def test_request_body_size_is_limited(env):
    c = env["client"]
    anon = client_from(env, "203.0.113.60")
    big = b'{"username":"ada","password":"' + b"x" * (25 * 1024 * 1024) + b'"}'
    r = anon.post("/api/login", content=big, headers={"content-type": "application/json"})
    assert r.status_code == 413

    def chunks():  # Content-Length olmadan, parça parça
        yield b'{"username":"ada","password":"'
        for _ in range(64):
            yield b"x" * 16384
        yield b'"}'
    r = anon.post("/api/login", content=chunks(), headers={"content-type": "application/json"})
    assert r.status_code == 413

    login_as(c, "ada", "yeni-parola-1")
    assert c.post("/api/shared-notes", json={"title": "Büyük", "text": "x" * (5 * 1024 * 1024)}).status_code == 413
    assert c.post("/api/shared-notes", json={"title": "Normal", "text": "x" * 20000}).status_code == 200
    assert c.post("/api/capsules", json={"body": "ş" * 20000, "open_at": "2099-01-01T00:00:00Z"}).status_code == 200
    # Büyük gövde bekleyen uçlar daha yüksek sınıra sahip
    assert c.post("/api/settings/photo", json={"photo": tiny_png()}).status_code == 200


def test_special_day_themes_and_icons(env):
    from datetime import date as d
    core = sys.modules["core"]
    saved = core.RELATIONSHIP_START
    try:
        core.RELATIONSHIP_START = "2022-11-22"
        cases = {
            d(2026, 12, 1): "christmas", d(2027, 1, 14): "christmas", d(2027, 1, 15): None,
            d(2026, 10, 23): None, d(2026, 10, 24): "halloween", d(2026, 10, 31): "halloween", d(2026, 11, 1): None,
            d(2027, 2, 6): None, d(2027, 2, 7): "valentine", d(2027, 2, 14): "valentine", d(2027, 2, 15): None,
            d(2026, 11, 22): "anniversary", d(2022, 11, 22): None,
        }
        for day, theme in cases.items():
            assert core.current_theme(day) == theme, (day, theme)
        core.RELATIONSHIP_START = "2023-02-14"          # yıldönümü diğer temalardan önceliklidir
        assert core.current_theme(d(2027, 2, 14)) == "anniversary"
    finally:
        core.RELATIONSHIP_START = saved

    c = env["client"]
    for theme, name in (("christmas", "heart-santa.png"), ("halloween", "witch.svg"), ("halloween", "logo.png"),
                        ("valentine", "hearts.svg"), ("anniversary", "icon-512.png")):
        assert c.get(f"/icons/theme/{theme}/{name}").status_code == 200
    assert c.get("/icons/xmas/heart-santa.png").status_code == 200       # eski adres çalışmaya devam eder
    for bad in ("/icons/theme/../core.py", "/icons/theme/halloween/..%2F..%2Fcore.py", "/icons/theme/yok/icon.svg",
                "/icons/theme/halloween/icon.SVG"):
        assert c.get(bad).status_code == 404

    original = core.current_theme
    try:
        seen = {}
        for theme in ("halloween", "valentine", None):
            core.current_theme = lambda today=None, t=theme: t
            seen[theme] = c.get("/icons/apple-touch-icon.png").content
            assert f"v={theme or '1'}" in c.get("/manifest.json").json()["icons"][0]["src"]
            page = c.get("/").text
            assert (f'data-theme="{theme}"' in page) == bool(theme)
        assert len(set(seen.values())) == 3                               # her temanın ikonu farklı
    finally:
        core.current_theme = original


def test_weather(env, monkeypatch):
    weather = sys.modules["weather_api"]
    c = env["client"]
    c.cookies.clear()
    assert c.get("/api/weather", params={"date": date.today().isoformat()}).status_code == 401
    login_as(c, "ada", "yeni-parola-1")
    today = date.today()
    calls = []

    def fake(url, params):
        calls.append((url, dict(params)))
        if url == weather.GEOCODE_URL:
            return [{"lat": "40.98", "lon": "29.03"}] if "Kadıköy" in params["q"] else []
        days = [(today + timedelta(days=i)).isoformat() for i in range(16)]
        return {"daily": {"time": days, "weather_code": [61] * 16,
                          "temperature_2m_max": [14.6] * 16, "temperature_2m_min": [7.2] * 16,
                          "precipitation_probability_max": [80] * 16}}

    monkeypatch.setattr(weather, "_get_json", fake)
    monkeypatch.setattr(weather.time, "sleep", lambda s: None)
    get = lambda days, place="": c.get("/api/weather", params={
        "date": (today + timedelta(days=days)).isoformat(), "place": place}).json()

    assert c.get("/api/weather", params={"date": "31-12-2026"}).status_code == 400
    assert get(-1) == {**get(-1), "available": False, "reason": "past"}
    far = get(20)
    assert far["available"] is False and far["reason"] == "too_far" and far["opens_in"] == 5

    # Mekan yoksa varsayılan şehir; adres çözümlemeye gerek yok
    w = get(2)
    assert w["available"] and not w["tentative"]
    assert w["location"] == {"label": "İstanbul", "matched": True, "asked": ""}
    assert (w["max"], w["min"], w["precip"], w["icon"], w["text"]) == (14.6, 7.2, 80, "🌧️", "Hafif yağmur")
    assert not [u for u, _ in calls if u == weather.GEOCODE_URL]

    # Mekanlar'daki kayıtlı mekan adresiyle bulunur; 7 günden sonrası kesinleşmemiş sayılır
    c.post("/api/places", json={"name": "Hava Kafe", "address": "Rıhtım, Kadıköy", "status": "wishlist"})
    w = get(10, "hava kafe")
    assert w["available"] and w["tentative"] and w["location"]["label"] == "Hava Kafe"
    assert w["location"]["matched"]
    assert [p["q"] for u, p in calls if u == weather.GEOCODE_URL] == ["Rıhtım, Kadıköy"]

    # Koordinat ve tahmin önbellekte: ikinci istek dışarı çıkmaz
    before = len(calls)
    get(11, "Hava Kafe")
    assert len(calls) == before

    # Bulunamayan mekan: varsayılan şehir gösterilir, bulunamadığı belirtilir
    w = get(3, "Bilinmeyen Yer")
    assert w["available"] and w["location"] == {"label": "İstanbul", "matched": False, "asked": "Bilinmeyen Yer"}

    # Dış servis çökerse hata yerine "yok" döner
    def broken(url, params):
        raise URLError("ağ yok")

    monkeypatch.setattr(weather, "_get_json", broken)
    w = get(4, "Hiç Sorulmamış Yer")
    assert w["available"] is False and w["reason"] == "unavailable"


def test_weather_address_candidates():
    weather = sys.modules["weather_api"]
    assert weather.candidates("Bereketzade, Camekan Sk. No:1/d Beyoğlu/İstanbul") == [
        "Bereketzade, Camekan Sk. No:1/d Beyoğlu/İstanbul",
        "Bereketzade, Camekan Sokağı, Beyoğlu, İstanbul",
        "Camekan Sokağı, Beyoğlu, İstanbul",
        "Beyoğlu, İstanbul",
    ]
    assert weather.candidates("Moda, Kadıköy") == ["Moda, Kadıköy"]
