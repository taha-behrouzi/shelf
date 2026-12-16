# Shelf — MVP starter project

Persian-first catalog and inquiry app based on the Shelf PRD/MVP documents. This repository is a **first implementation candidate**, not a security-certified or launch-approved production release.

## Included in this build
- FastAPI + Jinja2 server-rendered Persian RTL UI.
- PostgreSQL via SQLAlchemy and Alembic.
- Seller signup/login, one store per seller, onboarding, dashboard.
- Product creation with Pillow image decoding/re-encoding to WebP, max 2 MiB source and 1–5 images.
- Public catalog/store/product pages and inquiry capture.
- Seller inquiry inbox/status/private note.
- Basic manual admin plan change.
- Opaque DB-backed sessions, Argon2id, CSRF token check for authenticated forms, CSP/security headers.
- Docker Compose with PostgreSQL; optional Caddy production profile.

## Important known gaps before public deployment
This package is not honestly described as complete or problem-free. In particular, implement and test PostgreSQL-backed login/inquiry rate limiting; anonymous inquiry CSRF token issuance and rate limiting; upload replacement/deletion cleanup and full store logo/cover flows; pagination controls and category/price filter UI; subscription expiry concurrency/idempotency and audit detail; unique SKU enforcement; migration review against the complete database specification; admin bootstrap command; privacy/terms legal review; backup/restore; structured redacted logging; automated tenant-isolation/security tests; Playwright end-to-end tests. Signup/login forms also need anti-automation controls. The app should be treated as staging-only until these are closed.

Signup/login abuse controls and a robust PostgreSQL-backed rate limiter are not yet complete. The legal pages are placeholders and must not be published as final legal text. The initial category taxonomy and Free plan quota are assumptions from the product documents, not market-validated decisions.

## Requirements
- Docker Engine + Docker Compose plugin.
- For local non-Docker development: Python 3.12+, PostgreSQL 15+.

## Run locally with Docker (recommended)
1. Copy the environment template:
   ```bash
   cp .env.example .env
   ```
2. Generate secrets and edit `.env`:
   ```bash
   python3 -c 'import secrets; print(secrets.token_urlsafe(48))'
   ```
   Set `APP_SECRET_KEY` to that output and set `POSTGRES_PASSWORD` to a new strong random password. For local testing, keep `COOKIE_SECURE=false`.
3. Start the database and app:
   ```bash
   docker compose up --build
   ```
4. Open http://localhost:8000. The web container is bound to 127.0.0.1 on the host for local access. Health check: http://localhost:8000/healthz
5. Stop with `Ctrl+C`, or `docker compose down`. Data remains in named volumes. `docker compose down -v` deletes database/media volumes—do not run unless you intend to erase them.

## Create the first admin
After the app and database are running, open a second terminal and run:
```bash
docker compose exec web python -m app.cli create-admin
```
Use a unique password of at least 14 characters. Public signup cannot create admin users. The command refuses to create a second administrator.

## Production deployment (not approved yet)
Do not deploy this build publicly tomorrow as a live commercial service. Before production: close every known gap above, use a domain you control, set `APP_ENV=production`, `COOKIE_SECURE=true`, `PUBLIC_BASE_URL=https://your-domain`, set `DOMAIN` and `POSTGRES_PASSWORD`, test Caddy TLS, run the full tests, configure encrypted off-server DB+media backups and successfully restore them, publish accurate Persian privacy/terms, and complete security/legal/account ownership review with an authorised adult where required. Only then run:
```bash
docker compose --profile production up --build -d
```

## Tests
```bash
pip install -e '.[test]'
pytest
```
The included tests are only smoke-level; they do not prove production security.
