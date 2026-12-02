# StockMonitor

## Render setup

Set these environment variables on the Render web service:

- `RESULTS_BASE_URL`: base URL to the folder containing the six scanner JSON files.
  - Public repository example:
    `https://raw.githubusercontent.com/OWNER/REPOSITORY/main/day-trader-skill/trader`
- `GITHUB_TOKEN`: optional GitHub fine-grained personal access token with read-only
  Contents access for a private repository. Do not add this token to frontend code or Git.
- `SCANNER_CACHE_SECONDS`: optional cache lifetime, default `60`.

The API reads the latest JSON from `RESULTS_BASE_URL` on each cache miss and falls back
to the local file copy if GitHub or the network is unavailable. The six scanner JSON
files are listed in `render.yaml` under `buildFilter.ignoredPaths`, so updates to those
data files do not trigger a Render redeploy. Code changes continue to deploy normally.

GitHub API base URLs are also accepted, for example:
`https://api.github.com/repos/OWNER/REPOSITORY/contents/day-trader-skill/trader?ref=main`
