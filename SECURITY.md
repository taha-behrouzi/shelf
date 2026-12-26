# Security Policy

## Project status

Shelf is an active-development project and is not approved for public commercial deployment. Security controls in the codebase are not a substitute for an independent security assessment.

## Reporting a vulnerability

Please do not disclose suspected vulnerabilities in public issues, discussions, pull requests, or social media.

Use GitHub's private vulnerability reporting feature for this repository if it is enabled. If private reporting is unavailable, contact the repository maintainer through the contact method listed on their GitHub profile and request a private channel. Include only the information needed to understand and reproduce the issue; do not attach real user data, credentials, production secrets, or unredacted database dumps.

Please include, where possible:

- A concise description of the affected component and potential impact.
- The affected commit, branch, or version.
- Minimal, non-destructive reproduction steps.
- Any relevant logs or screenshots with secrets and personal data removed.
- A suggested mitigation, if known.

Do not attempt to access, modify, delete, or exfiltrate data belonging to other users. Do not perform destructive testing against systems you do not own or have explicit permission to test.

## Scope areas

Security reports are especially relevant to:

- Authentication, password handling, sessions, and session revocation.
- Authorization, seller tenant isolation, and administrator privileges.
- CSRF, Origin/Referer validation, host/proxy handling, and redirects.
- Product/store publishing, subscription transitions, quotas, and race conditions.
- File uploads, image processing, media access, and cleanup.
- SQL injection, XSS, request parsing, rate limiting, and denial-of-service risks.
- Secrets, configuration, Docker deployment, backups, and restore procedures.
- Sensitive information exposure through responses, logs, caches, or generated metadata.

## Coordinated disclosure

Please allow the maintainer a reasonable opportunity to investigate and prepare a fix before any public disclosure. Do not publish exploit details while a report is being reviewed or before affected users can be protected.

## No security guarantee

The existence of this policy, security-related tests, or implemented safeguards does not mean Shelf is secure, audited, compliant, or production-ready. Do not rely on Shelf to process real customer data in a public deployment until the outstanding release gates have been completed.
