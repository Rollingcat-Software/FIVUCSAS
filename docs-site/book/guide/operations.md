# Operations

## Where things run

- **One host:** Hetzner CX43 — 8 vCPU / 16 GB / 150 GB / Ubuntu 24.04, Docker + Compose.
- **Edge:** Traefik v3.6 (TLS via Let's Encrypt, routing, rate-limit, admin-IP allowlist).
- **Static sites:** landing (`fivucsas.com`), bys-demo and links run as nginx containers on
  the Hetzner box deployed by GitHub Actions (the apex A record moves to the box at DNS
  cutover); the dashboard and amispoof stay on Hostinger. The **API, hosted login and these
  docs** also run in Docker behind Traefik.
- **CPU-only:** `ALLOW_HEAVY_ML=false` hard-blocks GPU-class models at boot — the whole face
  pipeline is commodity-CPU.

## Deploys (high level)

| Surface | How |
| --- | --- |
| Identity Core API | `docker compose -f docker-compose.prod.yml --env-file .env.prod build --no-cache && up -d` |
| Web dashboard | `npm run build` → `scp` to Hostinger |
| Landing, links, bys-demo | GitHub Actions `deploy-*-hetzner.yml` → shared `deploy-site-hetzner.yml` + `scripts/deploy-site-release.sh` |
| Hosted login (verify) | build → rsync into `verify-widget/html` → Docker rebuild |
| Docs (this book) | VitePress build → nginx image rebuild (`fivucsas-docs` container) |

> **Always** pass `--env-file .env.prod` for prod compose, and use a bare `git push`.

## Static site releases (landing, links, demo)

The Hetzner folders `/opt/projects/fivucsas/{landing-website,links-website,bys-demo}` are
plain copies, not git clones. Pushing to `master` (including merging a PR) or running the
workflow by hand uploads only the files the image needs into a fresh
`releases/<run-id>-<attempt>/` folder and its own copy of `scripts/deploy-site-release.sh`
under `.deploy/<release-id>/`. The script takes a per-site lock, checks the upload, writes a
release marker into the index page, builds and starts the container with the fixed compose
project name, applies the server-local `docker-compose.prod.migrated.yml` in addition when
it exists, and health-checks the public URL through `127.0.0.1` for HTTP 200 and that
marker. `CURRENT` is moved to the new release only after the health check passes; a failed
start or health check rebuilds, restarts and health-checks the previous release, and signals
leave the previous release cleanly in place. The three newest releases are kept and older
ones under `releases/` are pruned. To roll back by hand, point `CURRENT` at an older
`releases/<id>` and rebuild/start from that release.

## Rolling back

Container deploys are reversible: tag the live image before a rebuild
(`docker tag <img> <img>:rollback-…`) and, if a deploy misbehaves, re-tag back and
`up -d` — instant, no rebuild. Source changes ship as PRs, so a `git revert` + redeploy is
always available.

## Observability

- **Uptime / health:** `status.fivucsas.com`.
- **Audit:** every security-relevant action → partitioned `audit_logs`.
- **CI/CD:** unit tests on `ubuntu-latest`; integration (Testcontainers) on the self-hosted
  `hetzner-cx43` runner; the shared site-deploy workflow's script tests, actionlint and
  shellcheck run in `deployer-tests.yml`.

## Capacity

Heavy rebuilds are disk-aware (multi-layer defences: docker log caps, journald cap, hourly
disk-guard, daily sweep, weekly prune). Check free space before a `--no-cache` rebuild.
