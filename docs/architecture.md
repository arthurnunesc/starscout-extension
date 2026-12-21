# Architecture

## V1 Shape

The product is a browser extension backed by a hosted HTTP API. The Rust
candidate preserves the existing Python wire contract; the serving rollout is
separate from implementation.

The extension detects public `github.com/{owner}/{repo}` pages, sends only the public repo identity to the backend, and displays a compact neutral badge with a suspected non-legit star percentage.

The backend is responsible for data correctness. It imports StarScout's Zenodo MongoDB dump, dedupes suspicious stars by `repo + actor + starred_at`, stores aggregate repo-level metrics in Postgres, fetches current GitHub star counts, and returns aggregate-only responses.

## Boundaries

- The extension is UI-only and does not compute StarScout detection methods.
- The API exposes aggregates only and never exposes suspected actor identities.
- Postgres is the serving database.
- The restored MongoDB dump is an import source, not the public serving database.
- GitHub's current `stargazers_count` is the denominator for displayed percentages.

## Serving and import

- One Rust process uses a bounded Postgres pool and a shared GitHub HTTP client.
  It returns early when an aggregate is absent and does not hold a database
  connection while it waits on GitHub.
- The API coalesces overlapping metadata refreshes per aggregate key. It bounds
  admission, upstream use and per-client limiter state.
- The Python importer creates and populates the schema. MongoDB is needed only
  during import. The API does not change the schema.

## Next steps

1. Get the computational resources to run the StarScout detector to refresh the data.
