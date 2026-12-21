# Shelf — MVP starter project

Persian-first catalog and inquiry app based on the Shelf PRD/MVP documents. This repository is a **first implementation candidate**, not a security-certified or launch-approved production release.

## Included in this build
- FastAPI + Jinja2 server-rendered Persian RTL UI.
- PostgreSQL via SQLAlchemy and Alembic, with unique SKU and active-subscription partial indexes and check constraints.
- Seller signup/login, one store per seller, onboarding, dashboard, store logo/cover management.
- Product creation with Pillow image decoding/re-encoding to WebP, max 2 MiB source, pixel/decompression-bomb limits, and 1–5 images.
- Public catalog with search, category/availability/price filters and pagination; public store/product pages and inquiry capture.
- Seller inquiry inbox/status/private note.
- Manual admin plan change with audit logging; one-time admin provisioning CLI and orphan-media cleanup CLI.
- Opaque DB-backed sessions with expiry/revocation and rotation, Argon2id, signed anonymous CSRF cookies, authenticated CSRF tokens, strict Origin/Referer validation, honeypots, and PostgreSQL-backed fixed-window rate limiting.
- CSP/security headers (no inline scripts/styles; no external assets) and structured JSON request logs with redacted event fields.
- Docker Compose with PostgreSQL; optional Caddy production profile.
- Backup/restore scripts for PostgreSQL and media, plus integration/security tests.

## Implemented safeguards
- Rate limits are stored in PostgreSQL (`rate_limit_buckets`), so they work across multiple web workers/instances. They apply to signup, login (IP + identifier), inquiry submission, and media/product uploads.
- CSRF: anonymous forms use a signed double-submit cookie (`shelf_anon_csrf`) plus hidden token; authenticated forms use an HMAC token bound to the session. All state-changing requests also require a matching Origin/Referer.
- Subscriptions and product quotas are transitioned/checked under a store row lock; expired Professional subscriptions transition to Free once and the partial unique index prevents multiple active subscriptions.
- Media replacement/deletion removes old files; `python -m app.cli cleanup-media --dry-run` detects orphans and without `--dry-run` removes them.
- `app/static/style.css` is self-contained (no external font/CDN requests).
- Request logs contain only method, path, status, request ID, duration and client IP; inquiry bodies, contact details, passwords and tokens are not logged.

## Remaining gates before public deployment
- Independent security review/penetration test and a full legal/business review of the Persian privacy/terms pages (current text is substantive but still requires qualified review and real contact/retention details).
- Configure encrypted off-server backups with a retention policy and run restore drills using `scripts/backup.sh` and `scripts/restore.sh`; the scripts themselves are provided and have been restore-tested locally.
- Verify TLS/Caddy in the target environment (`docker compose --profile production up --build -d`) with a real domain; the production profile was not runnable here because the container registry returned HTTP 403 for the Caddy image.
- Add browser-level Playwright end-to-end tests if required for release sign-off; server-side integration/security tests are included.
- The initial category taxonomy and Free plan quota are assumptions from the product documents, not market-validated decisions.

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
4. Open http://localhost:8000. The web container is bound to 127.0.0.1 on the host for local access. Health checks: http://localhost:8000/healthz and http://localhost:8000/health
5. Stop with `Ctrl+C`, or `docker compose down`. Data remains in named volumes. `docker compose down -v` deletes database/media volumes—do not run unless you intend to erase them.

Migrations run automatically from the web entrypoint (`alembic upgrade head`). To run them manually:
```bash
docker compose exec web alembic upgrade head
docker compose exec web alembic current
```

## Create the first admin
After the app and database are running, open a second terminal and run:
```bash
docker compose exec web python -m app.cli create-admin
```
Use a unique password of at least 14 characters. Public signup cannot create admin users. The command refuses to create a second administrator.

## Maintenance
Find orphaned media files:
```bash
docker compose exec web python -m app.cli cleanup-media --dry-run
docker compose exec web python -m app.cli cleanup-media
```

Backup and restore PostgreSQL + media:
```bash
scripts/backup.sh backups
scripts/restore.sh backups/<timestamp>
```
Store backups encrypted off-server and test restores regularly. `restore.sh` stops the web service while restoring the database and media, then brings it back up.

## Production deployment (not approved yet)
Do not deploy this build publicly as a live commercial service until the remaining gates above are closed. Before production: complete independent security/legal review, use a domain you control, set `APP_ENV=production`, `COOKIE_SECURE=true`, `PUBLIC_BASE_URL=https://your-domain`, set `DOMAIN` and `POSTGRES_PASSWORD`, test Caddy TLS, run the full tests, configure encrypted off-server DB+media backups and successfully restore them, and publish accurate Persian privacy/terms. Only then run:
```bash
docker compose --profile production up --build -d
```

## Tests
Run the integration/security suite against a dedicated PostgreSQL database (do not target the main `shelf` database because the tests drop and recreate tables):

```bash
# On the host:
pip install -e '.[test]'
DATABASE_URL=postgresql+psycopg://shelf:<password>@localhost:5432/shelf_test pytest

# Or inside the running Compose stack:
docker compose exec db createdb -U shelf shelf_test
docker compose exec web pip install -e '.[test]'
docker compose cp Dockerfile compose.yaml README.md alembic.ini pyproject.toml .env.example docker web:/app/
docker compose cp tests web:/app/tests
docker compose exec -e DATABASE_URL=postgresql+psycopg://shelf:<password>@db:5432/shelf_test web pytest
```
The suite covers health/routes, security headers, CSRF/Origin/honeypot, rate limiting, seller signup → onboarding → product/image upload → inquiry → admin plan flow, cross-tenant/IDOR and upload spoofing, XSS/SQL-injection search, media cleanup, store media replacement, session rejection, and admin CLI one-time provisioning. It is not a substitute for independent security testing or browser E2E coverage.
