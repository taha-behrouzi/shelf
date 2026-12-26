# Shelf — MVP starter project

Persian-first catalog and inquiry app based on the Shelf PRD/MVP documents. This repository is a **first implementation candidate**, not a security-certified or launch-approved production release.

## Included in this build
- FastAPI + Jinja2 server-rendered Persian RTL UI.
- Design system refinement: central design tokens (spacing scale, font sizes, radii, shadow scales) in `app/static/style.css`, RTL-safe logical CSS properties (`inset-inline-*`, `padding-inline-start`, `border-inline-end`, `text-align: start`), removal of dead/duplicate CSS rules and orphan template classes, meaningful image `alt` text, `scope="col"` table headers and ARIA values on progress meters, and removal of decorative animations (ticker marquee, wave emoji).
- PostgreSQL via SQLAlchemy and Alembic, with unique SKU and active-subscription partial indexes and check constraints.
- Seller signup/login, one store per seller, onboarding, dashboard, store logo/cover management, inquiry inbox with status/private note, and product management (create, edit, delete).
- Onboarding enforcement: every seller dashboard/feature route (GET and POST) depends on `require_onboarded_seller`, which redirects unonboarded sellers to `/seller/onboarding` before any route body or mutation runs. Non-sellers and sellers without a store receive 404; guests are redirected to login. Only `/seller/onboarding` remains reachable until onboarding completes, and re-submitting onboarding afterwards returns 409.
- Persian localization: visible numbers, counts, prices (تومان with thousands separators), pagination, ordinals and dates use Persian digits and Jalali/Tehran (`Asia/Tehran`) dates across public, seller and admin pages (including audit timestamps and subscription dates). Machine-readable values—form/query/hidden inputs, IDs, URLs, emails, tokens and ISO datetime values—remain ASCII/parseable; numeric form fields accept Persian and Arabic-Indic digits (and separators where appropriate), with invalid localized input rejected safely.
- Product image management: add 1–5 images and replace, remove or reorder existing product images. Replacing keeps the image position, removing reindexes the remaining images (minimum one required), and reordering moves an image up/down with the first image shown as the main product image. All operations enforce tenant ownership, CSRF/Origin validation, upload validation, old-file deletion only after commit, and cleanup of failed uploads.
- Product lifecycle: products have explicit `draft`, `published`, `unpublished` and `archived` states. New products can be saved as drafts or published immediately; published products can be unpublished and republished; any non-deleted state can be archived and later restored as a draft. Only published, active products belonging to publicly visible stores appear in the public catalog/store/product pages, inquiry flow and public media; archived products are excluded from seller active lists, free-plan quota and admin active counts. Archive restoration enforces the free-plan limit, and existing products are safely backfilled by migration.
- Seller store settings: edit store name, short description and primary category (slug remains immutable after onboarding), manage store contact details (phone, email, Instagram, Telegram, website) with normalization/validation and escaped public display on storefront/product pages.
- Seller-controlled publishing: publish/unpublish the store independently from admin visibility. Public catalog/store/product/inquiry routes and media require both seller publish and admin visibility, completed onboarding, and an active owner; onboarding auto-publishes. Sellers get an authenticated private preview of their store and products (with inquiry forms disabled), and admins see seller publish state alongside effective public visibility.
- Subscription management: seller `/seller/subscription` shows the effective plan (Free or Pro, including expired-Pro fallback), status, start/end dates, remaining days, active-product usage versus the Free limit, available plans and request history. Sellers can request a Free→Pro upgrade or a Pro renewal (one pending request per store, with duplicate and race protection) and cancel a pending request; sellers cannot activate Pro, extend expiration or change subscription status directly. Admins review requests at `/admin/subscriptions` and `/admin/subscriptions/requests/{id}`, filter/search them, see sellers/stores and expired-Pro stores, add internal notes, and approve or reject only after a server-rendered confirmation page. Approval activates or extends Pro from the current end date (or from approval time if expired); rejection leaves the subscription untouched. Admins can also manually assign Free/Pro, set a manual end date or extend for 1–3650 days, never shortening an active Pro period. Expired Pro falls back to Free restrictions server-side without deleting products or data. All changes are atomic under locks and audit-logged; manual payment coordination happens outside the app (no payment gateway, card handling or billing/invoice features).
- Seller account settings: update name, unique login Instagram handle and optional unique email with case-insensitive duplicate checks, or change password after verifying the current one (minimum 8 characters, must differ) which revokes other sessions while retaining the current session and writes an audit log entry.
- Product editing: update title, description, price, category, SKU (case-insensitive per-store uniqueness excluding itself) and availability; add images and remove existing ones while enforcing 1–5 total images, cleaning up newly uploaded files on failure and deleting removed image files only after a successful commit.
- Product/store image validation: uploads accept JPEG, PNG, and WebP only, are re-encoded to WebP, capped at 2 MiB source, and checked for pixel/decompression-bomb limits; all request bodies are capped at 12 MB (declared and streamed).
- Public catalog with search, category/availability/price filters, sorting (newest/price ascending/descending), filter reset and pagination; public store pages with primary-category and product-category display, contact details/chips, in-store search/category/availability/price filters, sorting, pagination and filter reset; product pages with breadcrumbs, category/store links, contact panel and related products. Product cards show category, store and availability status where relevant.
- Public product inquiries: server-side validation requires a 2–120 character name, 1–2000 character message, and at least one valid contact method (Instagram handle, Iranian/international phone with 7–15 digits normalizing Persian/Arabic-Indic digits to ASCII, or email); invalid submissions re-render the product page with a specific Persian inline error, preserved escaped values and HTTP 400 instead of a raw error response. Successful submissions use POST-redirect-GET to a product-page success notice (`?sent=1` only, never preview or arbitrary values), and seller inquiry updates redirect to the inbox with a saved notice.
- SEO: dynamic per-page titles/descriptions, absolute canonical URLs derived from `PUBLIC_BASE_URL` (never request Host), Open Graph/Twitter card metadata with a default social image plus dynamic store cover/logo and product images, `noindex, nofollow` on private/auth pages and previews plus `noindex, follow` on filtered/search/sorted catalog and store pages, dynamic `/sitemap.xml` containing only publicly visible stores and published products with lastmod timestamps, and `/robots.txt` blocking private routes and pointing to the sitemap.
- Admin panel (`/admin`, `/admin/stores`, `/admin/stores/{id}`, `/admin/subscriptions`, `/admin/users`, `/admin/audit`, `/admin/account`): subscription-request review, manual plan changes/extension, store visibility, seller activation/deactivation with session revocation, and admin password changes, all audit-logged; one-time admin provisioning CLI and orphan-media cleanup CLI.
- Opaque DB-backed sessions with expiry/revocation and rotation, Argon2id, signed anonymous CSRF cookies, authenticated CSRF tokens, canonical `PUBLIC_BASE_URL` Origin/Referer validation, honeypots, and PostgreSQL-backed fixed-window rate limiting.
- CSP/security headers (no inline scripts/styles; no external assets), HSTS when secure cookies are enabled, no-store caching for private HTML, and structured JSON request logs with redacted event fields.
- Docker Compose with PostgreSQL (explicit environment allowlist; database port not published and web bound to `127.0.0.1`); uvicorn trusts forwarded headers only from configured CIDRs and hides its Server header; optional Caddy production profile with a matching 12 MB body cap.
- Backup/restore scripts for PostgreSQL and media (restrictive permissions, non-empty checks, DB readiness wait), plus integration/security tests.

## Implemented safeguards
- Rate limits are stored in PostgreSQL (`rate_limit_buckets`), so they work across multiple web workers/instances. They apply to signup, login (IP + identifier), inquiry submission, media/product uploads, product lifecycle transitions and image operations, seller store settings/contact/publishing, seller profile updates and password changes, and admin password changes.
- CSRF: anonymous forms use a signed double-submit cookie (`shelf_anon_csrf`) plus hidden token; authenticated forms use an HMAC token bound to the session. All state-changing requests also require an Origin/Referer whose origin equals the configured canonical `PUBLIC_BASE_URL`; Host/X-Forwarded-Host values cannot change the accepted origin or rendered store links.
- Sessions use Argon2id password hashes and opaque DB-backed tokens (stored only as hashes). Login rotates the session ID; invalid/expired/revoked cookies are cleared, and changing a stale cookie during login does not delete the new session. Admin password changes require the current password, enforce at least 14 characters, revoke other admin sessions, keep the current session, and log an audit event. Seller password changes require the current password, enforce at least 8 characters and a different new password, revoke other seller sessions, keep the current session, and log an audit event. Deactivating a seller revokes all their sessions and hides their store; reactivating does not republish it.
- Subscriptions and product quotas are transitioned/checked under a store row lock; expired Professional subscriptions transition to Free once and the partial unique index prevents multiple active subscriptions. Seller subscription requests use a store lock plus a partial unique pending-request index, and approval/rejection, manual plan/extension changes and seller cancellation are locked and atomic; only admins can activate or extend Pro via approval or manual control. Product creation/restoration enforces the effective plan server-side and expired-Pro stores are treated as Free while preserving all products. Admin plan, subscription-request approval/rejection/note, visibility, user-activation and password actions, plus seller subscription request/cancel and password changes, write to the append-only audit log (including `subscription.changed`). Seller-facing pages never expose admin notes or review details.
- Media replacement/deletion removes old files; `python -m app.cli cleanup-media --dry-run` detects orphans and without `--dry-run` removes them. `GET /media/{key}` enforces access: public media is served only for active products with lifecycle status `published` belonging to active, onboarded stores that are both admin-visible and seller-published with active owners; owners can still view their own files (including in private preview); admins get `no-store`; hidden/disabled/unpublished/draft/archived content returns 404; public media uses private caching and owner media is `no-store`.
- Inputs are bounded and validated (IDs, prices, searches, dates, pagination, passwords, slugs with 3–63 character collision-safe generation, uploads). Numeric parsing normalizes Persian/Arabic-Indic digits for localized inputs (product/catalog/store-filter prices, subscription duration and manual end dates, contact/inquiry phones) while stored values remain ASCII; product/title/message/edit mutations are blocked by the onboarding guard before validation or writes. Invalid production configuration is rejected at startup (placeholder/short `APP_SECRET_KEY`, placeholder/weak production DB password, non-HTTPS `PUBLIC_BASE_URL`, `COOKIE_SECURE=false`, invalid `APP_ENV`). `compose.yaml` passes only an explicit environment allowlist rather than injecting all of `.env`.
- `scripts/backup.sh` uses `umask 077`, creates collision-safe private backup directories, fails on empty dumps/archives, and validates the complete database dump and media archive before keeping a backup. `scripts/restore.sh` validates required non-empty, uncorrupted, safe archive inputs before stopping the app; restores the database into a fresh temporary database and verifies it is a Shelf database before replacing the live database; replaces media through a staged swap so stale files are removed; and rolls back the database if media restoration fails before waiting for `/healthz`.
- `app/static/style.css` is self-contained (no external font/CDN requests).
- Request logs contain only method, path, status, request ID, duration and normalized client IP; inquiry bodies, contact details, passwords and tokens are not logged.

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
   Set `APP_SECRET_KEY` to that output and set `POSTGRES_PASSWORD` to a new strong random URL-safe password (it is embedded in `DATABASE_URL`). Run `chmod 600 .env` to keep secrets private. For local testing, keep `COOKIE_SECURE=false` and `PUBLIC_BASE_URL=http://localhost:8000`.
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
The chain is safe for fresh and existing databases: `0002` normalizes legacy short store slugs, duplicate SKUs and duplicate active subscriptions before adding constraints/indexes, `0004`/`0005` backfill publish and product-lifecycle state, and `0007` aligns server defaults and removes the legacy duplicate product-price check.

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
Store backups encrypted off-server and test restores regularly. `restore.sh` validates the backup before stopping `web`, replaces the database only after a verified temporary restore, replaces the media directory rather than merging over stale files, rolls back on restore failure, then brings `web` back up and waits for `/healthz`.

## Production deployment (not approved yet)
Do not deploy this build publicly as a live commercial service until the remaining gates above are closed. Before production: complete independent security/legal review, use a domain you control, set `APP_ENV=production`, `COOKIE_SECURE=true`, `PUBLIC_BASE_URL=https://your-domain`, set `DOMAIN` and a strong non-placeholder `POSTGRES_PASSWORD`, set `FORWARDED_ALLOW_IPS` if your reverse proxy is outside the default loopback/private Docker ranges, keep `.env` at mode 600, test Caddy TLS, run the full tests, configure encrypted off-server DB+media backups and successfully restore them, and publish accurate Persian privacy/terms. Production startup rejects placeholder/short secrets, non-HTTPS `PUBLIC_BASE_URL`, `COOKIE_SECURE=false`, and placeholder/weak database passwords. Only then run:
```bash
docker compose --profile production up --build -d
```
The app and Caddy both enforce a 12 MB request body limit. `compose.yaml` injects only allowlisted environment variables into the web container (not the whole `.env`), and uvicorn trusts `X-Forwarded-*` only from `FORWARDED_ALLOW_IPS` (default loopback and private Docker networks) while suppressing its Server header.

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
The suite covers health/routes, security headers, design-system tokens/RTL logical CSS properties/no inline scripts or styles/image alt text/table header scope/progress ARIA values, canonical Origin/Host-header poisoning, CSRF/Origin/honeypot, client IP normalization, rate limiting, config validation in production, request body caps (declared and streamed), onboarding guard coverage across all seller GET/POST routes (redirect before mutation, non-seller/storeless 404, guest login redirect, post-onboarding 409), Jalali conversion boundaries and Tehran timezone conversion, Persian digit/Toman formatting and localized input parsing across public/seller/admin pages and forms (including machine-value ASCII preservation and RTL/CSP/escaping), SEO metadata/canonical URLs/social previews/noindex rules/default-product-store logo-cover social image fallbacks/meta description truncation/sitemap visibility and robots.txt host-header safety, storefront category/contact display (including cleared-contact omission and private preview behavior), store browsing search/category/availability/price/sort/pagination/reset and hidden-product exclusion, catalog sorting/availability and related-product visibility/ordering, seller signup → onboarding → store media → product/image upload → inquiry → admin plan/visibility/user-management/password flows, inquiry contact validation/missing fields/length and control-character boundaries/email-phone-Instagram normalization/error preservation and escaping/unicode digit normalization/CSRF-Origin-honeypot/rate limits/success and seller update notices/ownership and filter guards/seller note escaping-clearing, store settings/contact validation and public escaping, seller publish/unpublish with admin visibility interplay and private preview access/media blocking, seller profile uniqueness/password-change session revocation/audit logging, product editing including image add/remove bounds and file cleanup, product image replace/remove/reorder/order persistence and cleanup, product lifecycle draft/publish/unpublish/archive/restore with public visibility, inquiry, media and quota enforcement, subscription requests/cancellation/duplicates/CSRF/IDOR/rate limits, admin request filtering/detail/confirmation/approval/rejection/notes/audit logs, Pro renewal from the active end date, rejection leaving subscriptions unchanged, manual plan/extension/never-shorten rules, expired-Pro Free fallback and quotas, no admin-note leakage to sellers, cross-tenant/IDOR and upload spoofing, image format allowlist and invalid-image handling, XSS/SQL-injection search, media access control and cleanup, store media replacement, session rejection/rotation/stale-cookie handling, non-ASCII CSRF safety, redirect/date/audit bounds, and admin CLI one-time provisioning. Migration regression tests in `tests/test_migrations.py` create and drop isolated temporary databases using the configured `DATABASE_URL` role (which needs `CREATEDB`; the Compose `shelf` role has it) and cover a clean `head` upgrade with `alembic check` schema parity, a full `downgrade base` → `upgrade head` cycle, upgrading a historical `0001_initial` schema with short slugs/duplicate SKUs/duplicate active subscriptions while preserving data and backfilling publish/lifecycle state, upgrading an existing `0006` database to restore defaults and remove the legacy price check without data loss, constraint/index/partial-index enforcement, and `0007` downgrade/re-upgrade. Live smoke tests were also run against migrated clean and historical databases and temporary media roots. The suite is not a substitute for independent security testing or browser E2E coverage.
