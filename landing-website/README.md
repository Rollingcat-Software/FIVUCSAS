# FIVUCSAS — Face and Identity Verification Using Cloud-based SaaS — Landing Website

Official landing page for **FIVUCSAS** (Face and Identity Verification Using Cloud-based SaaS), a multi-tenant biometric authentication platform.

**Live**: [fivucsas.com](https://fivucsas.com)

## Tech Stack

- React 18 + TypeScript
- Tailwind CSS 3
- Framer Motion (animations)
- Vite 6

## Development

```bash
npm install
npm run dev
```

## Build & Deploy

```bash
npm ci
npm run build
```

Output is written to `dist/`. `fivucsas.com` runs as an nginx container on the Hetzner
box behind Traefik. Pushing to `master` runs `.github/workflows/deploy-landing-hetzner.yml`,
which builds `dist/` on the GitHub runner and calls the shared
`.github/workflows/deploy-site-hetzner.yml` workflow. The server folder
`/opt/projects/fivucsas/landing-website` is a plain copy, not a git clone: the workflow
ships only the files the image needs (`dist/`, `Dockerfile`, `nginx.conf`, `.dockerignore`,
`docker-compose.prod.yml`) into a fresh `releases/<run-id>-<attempt>/` folder, so a release
never inherits old hashed assets from a previous `dist/`. Each site/.deploy release gets its
own copy of `scripts/deploy-site-release.sh`; it takes a per-site lock, checks the upload,
writes a release marker into the index page, builds and starts the container with
`docker compose -p <fixed project>` (the server-local `docker-compose.prod.migrated.yml` is
applied in addition when it exists), and health-checks `https://fivucsas.com/` through
`127.0.0.1` for HTTP 200 and that marker. `CURRENT` points at the new release only after the
health check passes; a failed build leaves it untouched, and a failed start or health check
rebuilds, restarts and health-checks the previous release. Signals roll back cleanly. The
three newest releases are kept and older ones under `releases/` are pruned. Workflow
concurrency never cancels a running deploy.

The same shared workflow and script deploy `links-website` (`links.fivucsas.com`) and
`bys-demo` (`demo.fivucsas.com`). The public site stays on its old server until the apex A
record points at the Hetzner box; until then these deploys only prepare the new container.

## SEO

This is a Vite + React SPA, so the production HTML payload at `dist/index.html` does not contain any React-rendered content. Crawlers that don't execute JavaScript (Bingbot, social-card scrapers, some legacy bots) only see what's literally in `index.html`. To stay crawlable we keep three things directly in `index.html`:

1. **A static `<h1>`** in `<body>` outside `#root`, visually hidden via the `sr-only` pattern (inline `clip: rect(0,0,0,0)` etc.). Screen readers still announce it; sighted users see the animated React hero instead.
2. **Three JSON-LD blocks** — `Organization`, `WebSite`, and `SoftwareApplication` — with `alternateName: "Face and Identity Verification Using Cloud-based SaaS"` so search engines associate the brand token with its expansion.
3. **Trimmed meta description** (≤160 chars) leading with `FIVUCSAS — Face and Identity Verification Using Cloud-based SaaS`. Don't let descriptions creep beyond ~160 chars — Bing truncates and flags them.

Sitemap + robots live in `public/` and get copied to `dist/` by Vite. When adding a new public surface (subdomain, marketing page), add a `<url>` entry to `public/sitemap.xml` and rebuild.

## License

MIT — See parent [FIVUCSAS](https://github.com/Rollingcat-Software/FIVUCSAS) repo.
