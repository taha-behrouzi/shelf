# Mandatory security review before public launch

This MVP candidate is not production approved. The checklist below records what has been implemented and tested in this repository and what still requires independent verification before public exposure.

## Implemented and covered by automated tests / local verification
- [x] PostgreSQL-backed rate limiting for login, signup, inquiry submission, product creation and store media upload endpoints (`rate_limit_buckets`).
- [x] Signed anonymous double-submit CSRF token (`shelf_anon_csrf`), strict Origin/Referer validation, honeypot, and request throttling for anonymous inquiry submissions.
- [x] CSRF and origin protections for unauthenticated signup/login forms.
- [x] Authenticated CSRF token bound to the session via HMAC; session token stored only as a hash; logout/relogin revocation and session rotation; expired/invalid cookies are cleared.
- [x] Safe admin provisioning CLI; no default admin credentials or public admin registration. CLI refuses a second administrator.
- [x] Concurrency-safe product quota enforcement and Professional expiry transition under a store row lock with idempotent transition.
- [x] Database-level constraints/partial indexes: unique SKU per store, unique active subscription per store, check constraints for roles/plans/statuses/price/slug, and operational rate-limit buckets (migration `0002`, plus store media columns in `0003`).
- [x] Complete media lifecycle: render-time WebP re-encoding, size/pixel/decompression-bomb limits, product and store logo/cover replacement/removal cleanup, owner-only product deletion, orphan cleanup CLI, non-guessable keys, path traversal rejection.
- [x] Automated tests for cross-tenant access, IDOR, CSRF/Origin, XSS, SQL injection search, upload spoofing, session rejection, SKU duplicates, rate limiting, media lifecycle, and signup→onboarding→product→inquiry→admin flow.
- [x] Structured JSON request logs containing only method/path/status/request ID/duration/client IP; inquiry bodies, contact details, passwords, session/CSRF tokens are not logged.
- [x] Backup/restore scripts for PostgreSQL and media (`scripts/backup.sh`, `scripts/restore.sh`), including a local restore test into a scratch database.

## Still required before public launch
- [ ] Independent security review/penetration test and legal/business review of the final Persian privacy policy, terms, retention/deletion policy, and account ownership requirements (authorised adult where required).
- [ ] Configure **encrypted off-server** backups with a retention schedule and run a documented restore drill in the production environment.
- [ ] Verify Caddy/TLS with a real domain in the target environment. The production profile could not be tested in the current environment because the Caddy image registry returned HTTP 403.
- [ ] Add browser-level Playwright end-to-end tests if required by launch policy (server-side integration tests exist).

Do not infer production readiness from successful startup, a green health endpoint, or the presence of tests.
