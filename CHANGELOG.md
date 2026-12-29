# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [1.1.0] - 2026-12-07

### Security

- `create_observation`: declare explicit external write side effects (`POST /Observation`, `readOnlyHint=False`, `idempotentHint=False`, `openWorldHint=True`) across tool docstrings and server cards, replacing inaccurate read-only boilerplate.
- `create_observation`: enforce host confirmation elicitation (`ctx.elicit`) when supported by the MCP client, and refuse the write (`DECLINED`) over MCP when the client cannot elicit, even with `confirm_write=True`, so an agent cannot approve its own write. `confirm_write=True` applies only to direct in-process calls with no MCP context; without it those fail closed (`CONFIRMATION_REQUIRED`).
- `create_observation`: emit structured audit records (`WRITTEN`, `DECLINED`, `CONFIRMATION_REQUIRED`, `REJECTED_SAFETY`, `ERROR`) with SHA-256 hashed `Patient/<id>` and requester identifiers (`FHIR_AUDIT_LOG_PATH` optional append log) so raw patient identifiers are never written to audit logs.

### Credit

- Reported through responsible disclosure by Karthik Karunanithi, independent researcher, who also re-tested the fix.

## [1.0.0] - 2026-05-07

### Added

- Initial public release
- Full MCP server implementation with stdio transport
- HMAC-SHA256 signed attestation support
- Comprehensive tool documentation
- PyPI package distribution
- MIT License

### Security

- Server-side API key validation
- Rate limiting per tier
- Input sanitization on all parameters
