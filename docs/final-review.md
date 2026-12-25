# Portfolio project review notes

This document records current portfolio-facing scope. It does not describe assessment submission, Git branch, commit, remote, or push history.

## Project identity

AegisCore is maintained here as an independent portfolio project. Its goal is to demonstrate request approval workflows, authorization, transactional state changes, database integrity, and a React interface. The project is not represented as deployed or certified for production.

## Current boundaries

- User provisioning and activation/deactivation are not exposed by the API.
- Administrative role changes are written to a dedicated append-only audit table.
- Request audit events remain separate and preserve the existing request history behavior.
- Browser sessions use a secure HttpOnly cookie and Origin/CSRF checks; non-browser API clients can use bearer authentication.
- Multi-instance rate limiting, production operations, and live deployment remain deployment-specific work.

## Verification

Use [PORTFOLIO-IMPROVEMENTS.md](PORTFOLIO-IMPROVEMENTS.md) for the changes and exact checks completed for this improvement pass. Database-backed tests must use the isolated disposable test database configured in CI or the documented local test setup.
