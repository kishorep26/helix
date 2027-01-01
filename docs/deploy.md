# Deploying Helix on the web

One Vercel project with two services, described in `vercel.json`: `web` (`frontend/`, Next.js) and
`api` (`backend/`, FastAPI, entry point `helix.api.asgi:app`). Requests to `/api/*` go to `api`.

The checking engine is in `watcher/`, next to `backend/`. `backend/helix/engine.py` is the only file
that knows this. It takes an installed `helix_watcher` or a copy at `backend/helix_watcher` first,
and the sibling folder otherwise.

A check can take 25 seconds, and 120 for a sleeping site on Render. The time limit of the function
must be at least 180 seconds.

## Settings of the API

Environment variables, read once at the start. With a wrong or missing value the service does not
start, and its error names the variable without repeating the value.

| Variable | Production | Meaning |
|---|---|---|
| `HELIX_CONTACT` | required | Full `https://` address of the page about the checks. Every checked site sees it in the User-Agent. |
| `HELIX_SALT` | required, secret | At least 32 random characters. Visitors and sites are counted by hashes made with it. A new one starts all counts again. |
| `HELIX_STORE` | `turso` | `turso`, `sqlite` or `memory`. Locally `sqlite` is the default. |
| `TURSO_DATABASE_URL` | required for `turso` | `libsql://…` or `https://…` |
| `TURSO_AUTH_TOKEN` | required for `turso`, secret | A token that may read and write. |
| `HELIX_ALLOW_STOPGAP_STORE` | `false` | `true` accepts `memory` or `sqlite` in production. Each server then counts for itself, so the limits can be passed several times over, and opt-outs can be forgotten. |
| `HELIX_OWN_HOSTS` | optional | More host names that lead to Helix, separated by commas. Helix refuses to check them. Vercel's names for the deployment are added by themselves, if *Enable access to System Environment Variables* is ticked in the project's settings. The region in `/api/about` needs that too. |
| `HELIX_PAUSED` | `false` | The off switch: `true` answers every check with "Helix is paused" and does no work. A change needs a redeploy on Vercel. |
| `HELIX_ENV` | `production` | `local` asks for the local rules, with a default for everything. Ignored on Vercel. |
| `HELIX_SQLITE_PATH` | | File for `sqlite`. Locally a file in the temporary folder. |

Behind another platform than Vercel, first check `backend/helix/api/visitor.py`: it believes the
`X-Forwarded-For` header, which is only right when the platform replaces what visitors send.

## Working on the API

```bash
cd backend
python3.12 -m venv .venv && .venv/bin/pip install -e ".[dev]"
.venv/bin/ruff check . && .venv/bin/ruff format --check . && .venv/bin/mypy && .venv/bin/pytest -q
```
