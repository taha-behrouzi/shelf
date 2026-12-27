# Shelf

**A Persian-first storefront and product catalog platform for independent sellers.**

Shelf helps sellers create and manage a branded online storefront, publish products, and receive customer inquiries—without requiring a full e-commerce checkout or payment gateway.

> **Project status:** Active development / pre-production. The repository contains a substantial, tested MVP, but it is **not approved for public commercial deployment**. See [Production readiness](#production-readiness).

## What Shelf does

- **Public storefronts:** Individual store pages, product details, category browsing, search, filters, sorting, and pagination.
- **Seller workspace:** Store onboarding, dashboard, product management, image management, publishing controls, contact details, and inquiry inbox.
- **Product lifecycle:** Draft, publish, unpublish, archive, and restore workflows.
- **Customer inquiries:** Product-specific inquiry forms with validated contact methods and seller-side status/private notes.
- **Subscriptions:** Free/Pro plan state, product limits, upgrade and renewal requests, and admin review. Payment collection is handled outside Shelf.
- **Administration:** Store visibility, seller activation, subscription decisions, account controls, and audit history.
- **Persian-first experience:** RTL layouts, Persian localization, Persian-digit input support, Toman formatting, and Jalali dates in the Tehran timezone.

Shelf is an inquiry-led catalog—not a cart, checkout, payment-processing, shipping, or invoicing platform.

## Product capabilities

| Area | Included capabilities |
|---|---|
| Public experience | Catalog, store and product pages; search; category, availability and price filters; sorting; pagination; SEO metadata; sitemap and robots.txt |
| Seller experience | Signup, login, onboarding, dashboard, store profile and contacts, product CRUD, product images, publishing controls, inquiry management, account settings |
| Product management | 1–5 images per product, image replacement/removal/reordering, SKU uniqueness per store, draft/published/unpublished/archived states |
| Subscriptions | Free/Pro plans, effective-plan handling, upgrade/renewal requests, admin approval/rejection, product quotas |
| Administration | Store visibility, seller activation/deactivation, subscription management, audit log, account security |
| Operations | Docker Compose, PostgreSQL, Alembic migrations, health endpoints, media cleanup, database/media backup and restore scripts |

## Technology

- **Backend:** Python 3.12+, FastAPI, Uvicorn
- **Rendering:** Jinja2 server-rendered HTML
- **Database:** PostgreSQL, SQLAlchemy 2, Alembic
- **Security:** Argon2id password hashing, opaque database-backed sessions, CSRF and Origin checks, PostgreSQL-backed rate limiting, security headers
- **Frontend:** HTML, CSS, server-rendered templates; self-contained styling
- **Operations:** Docker, Docker Compose, optional Caddy production profile
- **Tests:** pytest, HTTPX, PostgreSQL-backed integration and migration tests

## Architecture at a glance

```text
Browser
  │
  ▼
FastAPI application
  ├── Public catalog and storefront routes
  ├── Seller workspace and inquiry workflows
  ├── Admin and subscription workflows
  ├── Authentication, authorization and request protection
  ├── Jinja2 templates + static CSS
  │
  ├──────────────► PostgreSQL
  │                  ├── users, stores, products and images
  │                  ├── inquiries and subscriptions
  │                  ├── sessions, audit logs and rate limits
  │                  └── Alembic-managed schema
  │
  └──────────────► Media volume
                     └── validated, re-encoded WebP files
```

The application is intentionally server-rendered. PostgreSQL is the source of truth for application data, sessions, and distributed rate-limit buckets; uploaded media is stored separately from relational records.

## Quick start

### Prerequisites

- Docker Engine
- Docker Compose plugin

For development without Docker, use Python 3.12+ and PostgreSQL 15+.

### 1. Configure the environment

```bash
cp .env.example .env
python3 -c 'import secrets; print(secrets.token_urlsafe(48))'
```

Put the generated value in `APP_SECRET_KEY`. Set `POSTGRES_PASSWORD` to a new, strong URL-safe password and make sure `DATABASE_URL` contains the matching password.

For local development, use:

```dotenv
APP_ENV=development
PUBLIC_BASE_URL=http://localhost:8000
COOKIE_SECURE=false
```

Protect the environment file:

```bash
chmod 600 .env
```

Never commit `.env`, real credentials, production secrets, or customer data.

### 2. Start Shelf

```bash
docker compose up --build
```

Open [http://localhost:8000](http://localhost:8000).

Health endpoints:

- [http://localhost:8000/healthz](http://localhost:8000/healthz)
- [http://localhost:8000/health](http://localhost:8000/health)

The web service is bound to `127.0.0.1` on the host. Docker Compose starts PostgreSQL and the application; database migrations are applied by the web entrypoint.

### 3. Create the first administrator

In a second terminal:

```bash
docker compose exec web python -m app.cli create-admin
```

Use a unique password of at least 14 characters. Public signup cannot create administrator accounts, and the command refuses to create a second administrator.

### 4. Stop the application

Use `Ctrl+C` or:

```bash
docker compose down
```

Named volumes retain database and media data. **Do not run `docker compose down -v` unless you intend to delete those volumes.**

## Database migrations

Migrations run automatically when the web container starts. To inspect or apply them manually:

```bash
docker compose exec web alembic current
docker compose exec web alembic upgrade head
```

The migration history includes normalization and backfills for existing store slugs, SKU constraints, subscription uniqueness, store publishing, and product lifecycle state, plus indexes for public storefront listing, filtering, and sorting.

## Tests

The integration and migration suite requires PostgreSQL. **Use a dedicated test database:** migration tests create, modify, and drop temporary databases, and application tests recreate tables. Never point the test suite at a database containing data you need.

Install the test dependencies:

```bash
pip install -e '.[test]'
```

Run the suite against a dedicated database:

```bash
DATABASE_URL='postgresql+psycopg://shelf:<password>@localhost:5432/shelf_test' pytest
```

The configured database role must have the privileges needed to create and drop test databases for migration tests. See [CONTRIBUTING.md](CONTRIBUTING.md) for contribution and verification guidance.

## Operations

### Media maintenance

Preview orphaned media cleanup:

```bash
docker compose exec web python -m app.cli cleanup-media --dry-run
```

Run cleanup after reviewing the preview:

```bash
docker compose exec web python -m app.cli cleanup-media
```

### Backups and restores

```bash
scripts/backup.sh backups
scripts/restore.sh backups/<timestamp>
```

The scripts cover PostgreSQL and media. Store backups encrypted off-server, define a retention policy, and perform documented restore drills. A backup is not a recovery plan until restoration has been tested.

## Security

Shelf includes multiple application-level safeguards, including password hashing, session rotation/revocation, CSRF and canonical-Origin validation, request-size limits, input validation, upload validation, access-controlled media, security headers, and structured logs designed to avoid recording credentials or inquiry contents.

These controls do **not** constitute an independent security audit or penetration test. Please read [SECURITY.md](SECURITY.md) before reporting a vulnerability. The repository also contains [SECURITY_REVIEW_REQUIRED.md](SECURITY_REVIEW_REQUIRED.md), which tracks outstanding review and deployment work.

## Production readiness

**Do not treat a successful local startup, passing tests, or a healthy endpoint as production approval.**

The current project documentation identifies these outstanding release gates:

- Independent security review and penetration testing.
- Qualified legal/business review of the Persian privacy policy, terms, data-retention and deletion practices, and account-ownership requirements.
- Encrypted off-server backups, a retention policy, and a documented production restore drill.
- Verification of Caddy/TLS with the real production domain and deployment topology.
- Verification that trusted proxy CIDRs match the actual infrastructure.
- Dependency vulnerability scanning and a production secret/key-rotation procedure.
- Browser-level end-to-end testing if required by the release policy.
- Validation of product assumptions such as category taxonomy and Free-plan quotas.

The production Compose profile and HTTPS configuration must be tested in the actual target environment before launch. Production configuration validation is implemented, but it cannot replace infrastructure verification or independent review.

## Repository guide

| Path | Purpose |
|---|---|
| `app/main.py` | FastAPI routes and application workflows |
| `app/models.py` | SQLAlchemy data models and database constraints |
| `app/security.py` | Authentication and request security helpers |
| `app/localization.py` | Persian localization and date/number formatting |
| `app/templates/` | Public, seller, admin, and authentication templates |
| `app/static/` | Self-contained frontend styles and static assets |
| `alembic/` | Database migration history |
| `tests/` | Integration, security, smoke, and migration tests |
| `scripts/` | Backup, restore, and maintenance utilities |
| `docker/` | Container entrypoint and Caddy configuration |
| `compose.yaml`, `Dockerfile` | Local and production-oriented container setup |

## Project documents

- [Contributing guide](CONTRIBUTING.md)
- [Security policy](SECURITY.md)
- [Security review and release checklist](SECURITY_REVIEW_REQUIRED.md)

## License

No license has been added to this repository. Until a license is provided, do not assume that the code is available for reuse, redistribution, or modification under an open-source license.
