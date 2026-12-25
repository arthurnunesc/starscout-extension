# Implementation plans

## Current plans

| Plan | Priority | Dependencies | Status |
| --- | --- | --- | --- |
| [001: Rust API migration](001-rust-api-migration.md) | P1 | None; execute its phases in order | Deployed 2026-12-21; [results](rust-api-results.md) |
| [002: Aggregate API usage stats](002-aggregate-api-usage-stats.md) | P2 | None; updated for the Rust API | Implemented and tested locally; not deployed or enabled. [Operator checklist](../docs/deployment.md#checklist-before-you-enable-metrics) pending |

The Rust plan was drafted against `893adda` and reviewed against `0fe2e95`. It includes compatibility tests, a bounded runtime, performance gates, and an API-only rollout with rollback. Live VPS facts still need confirmation.

## Earlier plans

- [Extension implementation](starscout-extension-implementation.md): original product and implementation plan. Use the live code/tests for current behavior; some deployment/distribution notes are historical.

## Scope decisions

- Keep Postgres and the Python importer: neither needs a rewrite to reduce serving-process overhead.
- Benchmark before rollout: a Rust port cannot remove GitHub network latency or database costs.
- Use one Rust process initially: per-process pools, limiters, and refresh coordination stay simple on the current VPS.
