# Mandatory security review before public launch

This MVP candidate is not production approved. The following must be implemented and independently tested before public exposure:

- PostgreSQL-backed rate limiting for login, signup, inquiry submission, and upload endpoints. Process-local throttling is not sufficient.
- Signed anonymous double-submit CSRF token, strict Origin validation, honeypot, and request throttling for inquiry submissions.
- CSRF and origin protections for unauthenticated signup/login forms.
- Safe admin provisioning CLI; no default admin credentials or public admin registration.
- Full session expiry/revocation edge-case tests and session rotation.
- Concurrency-safe product quota enforcement and Professional expiry transition under a store row lock, idempotently.
- Database-level constraints/partial indexes from DATABASE_DESIGN.md, including SKU uniqueness, subscription active-row uniqueness, checks, and operational rate-limit buckets.
- Complete media lifecycle (logo/cover, replace/delete, orphan cleanup, storage permissions) and image pixel/decompression-bomb tests.
- Security tests for cross-tenant access, IDOR, CSRF, XSS, SQL injection, upload spoofing, path traversal, brute force, and rate-limit bypass.
- Structured redacted logs; never log inquiry bodies, contact details, passwords, session/CSRF tokens.
- Restore-tested encrypted off-server backup for both PostgreSQL and media.
- Final privacy policy, terms, retention/deletion policy, and legal/business review.

Do not infer production readiness from successful startup, a green health endpoint, or the presence of tests.
