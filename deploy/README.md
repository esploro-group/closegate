# Deployment files

This directory holds production-shape deployment artifacts. The maintainer
**does not** currently operate any of these — they ship as starting points
for adopters who want to host closegate themselves.

| File | Purpose |
|---|---|
| `Dockerfile` | Multi-stage build that produces four images (`engine` / `agent` / `web` / `demo`). The single-image `SERVICE` env branch is preserved for backward compat. |
| `entrypoint.sh` | Container entrypoint installed at `/usr/local/bin/closegate-entrypoint`. Owns the per-service launch + auto-seed logic for the Python images. |
| `nginx/` | nginx config for the `web` image: serves the built UI and proxies `/api/*` to the agent. |
| `fly.toml` | fly.io deployment config for the consolidated `demo` mode (one container, three processes). Edit `app = "closegate-demo-CHANGEME"` before deploying. |

The primary deployment path is `docker compose` at the repo root.

## Published images

`.github/workflows/docker-publish.yml` publishes four multi-arch images
(`linux/amd64` + `linux/arm64`) to GHCR (primary) and Docker Hub (mirror)
on every `v*` git tag:

| Image | Tags | Use case |
|---|---|---|
| `ghcr.io/esploro-group/closegate-engine` | `0.1.0`, `0.1`, `latest` | MCP server. The canonical artifact referenced in `mcp/server.json`. Drop into Claude Desktop / Cursor / OpenAI Apps SDK via `docker run`. |
| `ghcr.io/esploro-group/closegate-agent`  | `0.1.0`, `0.1`, `latest` | FastAPI agent loop + HITL approval API + OIDC SSO. |
| `ghcr.io/esploro-group/closegate-web`    | `0.1.0`, `0.1`, `latest` | Built Vue workspace, served by unprivileged nginx. Proxies `/api/*` to the agent container. |
| `ghcr.io/esploro-group/closegate-demo`   | `0.1.0`, `0.1`, `latest` | All three in one container — fly.io / Render / Railway one-click. |

> **Not published yet.** No release tag has run this workflow, so none of these
> images exist yet. Build locally (below) or use `docker compose up`. Earlier
> docs named `ghcr.io/neul-labs/closegate-*`, from before the repository moved to
> `esploro-group`. Nothing was ever pushed there, and the workflow publishes
> under the repository owner, `ghcr.io/esploro-group/`.

Docker Hub mirrors (after the Docker-Sponsored Open Source application
is accepted): `docker.io/closegate/closegate-engine`, etc.

### Build a single image locally

```sh
docker build -t closegate-engine -f deploy/Dockerfile --target engine .
docker build -t closegate-demo   -f deploy/Dockerfile --target demo   .
```

### Pull a published image (after the first tagged release)

```sh
docker pull ghcr.io/esploro-group/closegate-engine:0.1.0
docker pull ghcr.io/esploro-group/closegate-demo:0.1.0
```

## Quickstart: docker compose (recommended)

```sh
cp .env.example .env             # edit if you want a different pack / LLM key
docker compose up                # build + start; first run takes ~3 min
open http://localhost:5173       # the workspace
```

Three containers come up: `closegate-engine`, `closegate-agent`,
`closegate-web`. The engine auto-seeds the SaaS pack on first start;
override via `CLOSEGATE_SEED_PACK=acme|holdco|fintech|none`.

To stop:

```sh
docker compose down              # stop, keep the SQLite volume
docker compose down -v           # stop + wipe data
```

To switch to live LLM calls (instead of the canned-response demo):

```sh
# In .env:
CLOSEGATE_LIVE_LLM=1
ANTHROPIC_API_KEY=sk-ant-...
```

## Running hardened

The `engine`, `agent` and `web` images are built to run under a restricted
security context, and `docker compose up` applies it to every service.

| Setting | Value |
|---|---|
| User | `closegate`, UID `10001`, GID `10001` (set by `USER` in each image) |
| Root filesystem | read-only |
| Writable paths | `/data` (engine + agent: the SQLite databases) and `/tmp` (all three: a tmpfs) |
| Capabilities | all dropped |
| Privilege escalation | off (`no-new-privileges`) |
| Ports | 8001 (engine), 8000 (agent), 5173 (web), all above 1024 so no bind capability is needed |

Base images (`python`, `node`, `nginx-unprivileged`) and the uv binary are
pinned by tag and digest in `deploy/Dockerfile`, and the oauth2-proxy image in
`docker-compose.proxy.yml` is pinned the same way. To move to a newer base,
look up the digest with `docker buildx imagetools inspect <image>:<tag>` and
update the tag and digest together.

With plain `docker run`:

```sh
docker build -t closegate-engine -f deploy/Dockerfile --target engine .
docker run --rm --read-only --tmpfs /tmp --cap-drop ALL \
  --security-opt no-new-privileges:true \
  -v closegate-data:/data -p 127.0.0.1:8001:8001 closegate-engine
```

On Kubernetes, the matching container security context is:

```yaml
securityContext:
  runAsNonRoot: true
  runAsUser: 10001
  runAsGroup: 10001
  readOnlyRootFilesystem: true
  allowPrivilegeEscalation: false
  capabilities:
    drop: ["ALL"]
# plus, at pod level, fsGroup: 10001 so the /data volume is writable,
# and an emptyDir mounted at /tmp.
```

The `web` image renders its nginx config into `/tmp` at start, so `/tmp` must
be writable there too. It reads `VITE_AGENT_HOST` and `VITE_AGENT_PORT` to
find the agent and answers `/healthz` itself.

**Upgrading an existing volume.** Images before this change ran as root, so a
`closegate-data` volume they created is owned by root and the non-root engine
cannot write to it. Hand it to UID 10001 once (this one command runs as root
on purpose):

```sh
docker run --rm --user 0 -v closegate-data:/data --entrypoint chown \
  closegate-engine:local -R 10001:10001 /data
```

The `demo` image is the exception: it still runs as root with a writable
`/app`, because `make demo` writes into the checkout and runs the Vite dev
server. Use it only for throwaway demos.

## Quickstart: single-image (fly.io / Render / Railway)

For platforms that prefer one-container deploys, the same Dockerfile runs
all three processes inside one container via `make demo`:

```sh
docker build -t closegate -f deploy/Dockerfile .
docker run --rm -p 8000:8000 -p 8001:8001 -p 5173:5173 closegate
# → http://127.0.0.1:5173
```

The `SERVICE=demo` default selects the consolidated entrypoint that
launches engine + agent + web in one container. Auto-seed still applies.

### fly.io

```sh
# Once
fly launch --copy-config --no-deploy
fly secrets set ANTHROPIC_API_KEY=sk-ant-...   # if you want live LLM mode

# Then
fly deploy
```

The hosted demo URL ends up at `https://<your-app>.fly.dev`. Wire it to a
custom domain via `fly certs add`.

### Render / Railway

Both platforms understand `Dockerfile` directly. Point them at this repo
and set the Dockerfile path to `deploy/Dockerfile`. Environment variables
are the same as `.env.example`.

## SSO / enterprise auth

closegate ships two auth modes via the `CLOSEGATE_AUTH_BACKEND` env var:

- `header-trust` *(default)* — trusts a reverse proxy upstream that
  authenticates the user and sets the `X-Actor-Id` header. Best fit when
  you already use Cloudflare Access, oauth2-proxy, Pomerium, or an AWS
  ALB with IAM auth.
- `oidc` — validate IdP tokens directly at the closegate edge. Works
  with Microsoft Entra ID (Azure AD), Okta, Auth0, Google Workspace,
  Microsoft 365, and any OIDC-compliant provider.

See:

- [`documentation/integrations/sso-entra-id.md`](../documentation/integrations/sso-entra-id.md)
- [`documentation/integrations/sso-okta.md`](../documentation/integrations/sso-okta.md)
- [`documentation/integrations/sso-google-workspace.md`](../documentation/integrations/sso-google-workspace.md)
- [`documentation/integrations/sso-saml-via-oauth2-proxy.md`](../documentation/integrations/sso-saml-via-oauth2-proxy.md)
- [`documentation/integrations/sso-cloudflare-access.md`](../documentation/integrations/sso-cloudflare-access.md)

## Dev-mode banner

The web UI renders a thin amber bar at the top of every page when
`CLOSEGATE_ENV != prod`. Set `CLOSEGATE_ENV=prod` in `.env` and rebuild
the web image (`docker compose build web`) to hide it.

## Self-host warning

Do **not** point closegate at real financial data without:

1. Replacing the SaaS / acme / holdco / fintech seed pack with your real
   data via the M3 ingestion adapters
2. Provisioning real per-user actors via your IdP (kill `human:demo-user`
   by setting `CLOSEGATE_AUTH_BACKEND=oidc` + OIDC env vars, or by
   running behind a reverse proxy that sets `X-Actor-Id` per user)
3. Pinning `CLOSEGATE_AGENT_MODEL`
4. Setting up backups for `closegate-data` volume contents to immutable
   cold storage
5. Putting the engine MCP server behind a VPN / service mesh (the compose
   file exposes :8001 to localhost-only for debugging; remove that line
   in production)
6. Setting `CLOSEGATE_ENV=prod` to hide the dev banner

See [SECURITY.md](../SECURITY.md) — "Running closegate against real data".
