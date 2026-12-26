# Contributing to Shelf

Thank you for taking the time to improve Shelf.

Shelf is an active-development, Persian-first storefront and inquiry platform. Contributions should preserve its security boundaries, tenant isolation, Persian/RTL experience, and data integrity.

## Before you start

1. Read the project overview and setup instructions in [README.md](README.md).
2. Review [SECURITY.md](SECURITY.md) before reporting security issues.
3. For substantial changes, open an issue or discussion first so the intended behavior and scope can be agreed upon.
4. Do not include secrets, real customer information, production database dumps, or private media in commits, issues, or pull requests.

## Development environment

Use Python 3.12+ and PostgreSQL 15+, or the provided Docker Compose environment.

For a local Docker setup:

```bash
cp .env.example .env
# Set a unique APP_SECRET_KEY and POSTGRES_PASSWORD.
chmod 600 .env
docker compose up --build
```

For test dependencies:

```bash
pip install -e '.[test]'
```

## Change guidelines

- Keep authorization checks on the server. Never rely on hidden controls or client-side checks for access control.
- Preserve tenant ownership checks for every seller-owned resource and media operation.
- Keep database changes in Alembic migrations. Test both a clean upgrade and upgrades from supported existing schemas.
- Keep multi-step subscription, quota, publishing, and lifecycle transitions atomic and safe under concurrent requests.
- Validate and bound all untrusted input, including uploads, IDs, pagination, search, and request bodies.
- Preserve CSRF and canonical-Origin protections on state-changing requests.
- Keep secrets out of source control and logs.
- Do not log passwords, tokens, inquiry messages, or customer contact details.
- Preserve Persian digit handling, Jalali/Tehran date behavior, RTL-safe logical CSS, escaping, accessible labels, and semantic HTML.
- Avoid introducing external runtime assets or inline scripts/styles without a documented security and architectural reason.
- Update documentation when setup, behavior, configuration, or operational procedures change.

## Tests and verification

Run the test suite against a **dedicated disposable PostgreSQL test database**:

```bash
DATABASE_URL='postgresql+psycopg://shelf:<password>@localhost:5432/shelf_test' pytest
```

The test suite can recreate tables and migration tests create/drop temporary databases. Never use your development or production database as the test target. The configured database role needs the privileges required by the migration tests.

For changes involving migrations, verify:

- Upgrade from an empty database to the latest revision.
- Upgrade from the relevant supported previous schema.
- Data preservation and backfills.
- Constraint and index behavior.
- Downgrade/re-upgrade behavior where supported.

For changes involving authentication, authorization, seller data, media, subscriptions, or admin actions, add regression tests for unauthorized access, cross-tenant access, invalid state transitions, and concurrent requests where relevant.

Before submitting, inspect the diff and ensure no generated files, secrets, local databases, media uploads, or unrelated formatting churn are included.

## Pull requests

A good pull request should include:

- A concise explanation of the problem and why the change is needed.
- A summary of the implementation and any design decisions.
- Tests added or updated, plus the exact verification commands and results.
- Migration and operational impact, if applicable.
- UI screenshots for meaningful visual changes, with private data removed.
- Known limitations or follow-up work.

Keep pull requests focused. Do not claim a test, audit, or deployment check passed unless it was actually run.

## Scope and quality

Correctness, security, maintainability, and clear behavior take priority over clever abstractions or unnecessary dependencies. Prefer small, reviewable changes with explicit tests over broad rewrites.
