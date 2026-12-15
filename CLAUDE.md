# Claude için proje notları

## Commit ve PR kuralları
- Commit mesajlarına `Co-Authored-By: Claude ...` ya da `Claude-Session: ...` satırları **ekleme**.
- PR açıklamalarına "Generated with Claude Code" satırı ya da oturum bağlantısı **ekleme**.
- `main`'e doğrudan push yapma; değişiklikleri branch'te yapıp PR aç.

## Proje
- Uygulama: `app.py` → `core.py` (FastAPI); arayüz tek dosya `index.html`.
- Testler: `pip install -r requirements-dev.txt && pytest -q`
