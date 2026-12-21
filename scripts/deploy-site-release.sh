#!/usr/bin/env bash
# Deploy one release of a static site (nginx container behind Traefik) on the
# Hetzner box without relying on a git checkout on the server.
#
# Layout under --site-dir (for example /opt/projects/fivucsas/landing-website):
#   releases/<release-id>/   the files the image needs (shipped by the workflow)
#   CURRENT                  relative path of the live release (releases/<id>)
#   docker-compose.prod.migrated.yml   optional server-local overlay, applied
#                                      in addition when it exists
#
# The workflow uploads into a brand-new releases/<release-id>/ directory, so a
# release never inherits files (for example old hashed assets in dist/) from a
# previous deploy. This script checks the uploaded files, swaps CURRENT to the
# new release, builds and starts it, then health-checks it through Traefik. On
# a failed build/start/health check CURRENT goes back to the previous release
# (which is kept on disk); on a failed start or health check the previous
# release is also rebuilt and restarted.
set -euo pipefail

usage() {
  cat <<'EOF'
Usage: deploy-site-release.sh --site-dir DIR --release ID --domain HOST [options]

Options:
  --site-dir DIR        Site directory holding releases/ and CURRENT
  --release ID          Release id shipped into releases/ID (must be new)
  --domain HOST         Public host name used for the health check
  --require PATHS       Extra comma-separated files required inside the release
  --health-retries N    Health check attempts (default: 8)
  --health-interval S   Seconds between health checks (default: 5)
  -h, --help            Show this help
EOF
}

die() {
  echo "deploy: $*" >&2
  exit 1
}

need_arg() {
  if [ "$#" -lt 2 ] || [ -z "$2" ]; then
    die "$1 needs a value"
  fi
}

site_dir=""
release_id=""
domain=""
require_list=""
health_retries=8
health_interval=5

while [ "$#" -gt 0 ]; do
  case "$1" in
    --site-dir)
      need_arg "$@"
      site_dir=$2
      shift 2
      ;;
    --release)
      need_arg "$@"
      release_id=$2
      shift 2
      ;;
    --domain)
      need_arg "$@"
      domain=$2
      shift 2
      ;;
    --require)
      [ "$#" -ge 2 ] || die "--require needs a value"
      require_list=$2
      shift 2
      ;;
    --health-retries)
      need_arg "$@"
      health_retries=$2
      shift 2
      ;;
    --health-interval)
      need_arg "$@"
      health_interval=$2
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "deploy: unknown argument: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

[ -n "$site_dir" ] || die "--site-dir is required"
[ -n "$release_id" ] || die "--release is required"
[ -n "$domain" ] || die "--domain is required"
[ -d "$site_dir" ] || die "site directory does not exist: $site_dir"

case "$release_id" in
  .|..|*[!A-Za-z0-9._-]*) die "invalid release id: $release_id" ;;
esac
case "$health_retries" in
  ''|*[!0-9]*|0) die "invalid --health-retries: $health_retries" ;;
esac
case "$health_interval" in
  ''|*[!0-9]*) die "invalid --health-interval: $health_interval" ;;
esac

release_rel="releases/$release_id"
release_dir="$site_dir/$release_rel"
current_file="$site_dir/CURRENT"

[ -d "$release_dir" ] || die "release folder not found: $release_dir"

for required in Dockerfile nginx.conf .dockerignore docker-compose.prod.yml; do
  [ -f "$release_dir/$required" ] || die "release $release_id is missing $required"
done
if [ -n "$require_list" ]; then
  IFS=',' read -r -a extra_requires <<< "$require_list"
  for extra in "${extra_requires[@]}"; do
    [ -n "$extra" ] || continue
    [ -f "$release_dir/$extra" ] || die "release $release_id is missing $extra"
  done
fi

previous_rel=""
if [ -f "$current_file" ]; then
  previous_rel=$(head -n 1 "$current_file" | tr -d '[:space:]')
fi
if [ "$previous_rel" = "$release_rel" ]; then
  die "release $release_id is already current"
fi
if [ -n "$previous_rel" ] && [ ! -d "$site_dir/$previous_rel" ]; then
  die "CURRENT points at a missing release: $previous_rel"
fi

# First deploy after the server folder became a plain copy (no CURRENT yet):
# snapshot the existing root layout as the previous release so a failed first
# release can still be rolled back to what was serving before.
if [ -z "$previous_rel" ] && [ -f "$site_dir/docker-compose.prod.yml" ] && [ -f "$site_dir/Dockerfile" ]; then
  legacy_rel="releases/legacy-$(date -u +%Y%m%dT%H%M%SZ)-$$"
  legacy_dir="$site_dir/$legacy_rel"
  mkdir -p "$legacy_dir"
  for entry in "$site_dir"/* "$site_dir"/.[!.]* "$site_dir"/..?*; do
    [ -e "$entry" ] || [ -L "$entry" ] || continue
    name=$(basename "$entry")
    case "$name" in
      releases|CURRENT|CURRENT.tmp|.deploy|docker-compose.prod.migrated.yml) continue ;;
    esac
    cp -a "$entry" "$legacy_dir/"
  done
  previous_rel=$legacy_rel
  echo "deploy: captured the existing layout as $previous_rel"
fi

write_current() {
  local rel="$1"
  if [ -n "$rel" ]; then
    printf '%s\n' "$rel" > "$current_file.tmp"
    mv -f "$current_file.tmp" "$current_file"
  else
    rm -f "$current_file.tmp" "$current_file"
  fi
}

project=$(basename "$site_dir")
compose_cmd=()
set_compose() {
  local dir="$1"
  compose_cmd=(-p "$project" -f "$dir/docker-compose.prod.yml")
  if [ -f "$site_dir/docker-compose.prod.migrated.yml" ]; then
    compose_cmd+=(-f "$site_dir/docker-compose.prod.migrated.yml")
  fi
}

rollback() {
  write_current "$previous_rel"
  if [ -z "$previous_rel" ]; then
    echo "deploy: no previous release to restore" >&2
    return 0
  fi
  echo "deploy: restoring previous release $previous_rel" >&2
  set_compose "$site_dir/$previous_rel"
  if docker compose "${compose_cmd[@]}" build \
    && docker compose "${compose_cmd[@]}" up -d --no-build --force-recreate; then
    echo "deploy: previous release $previous_rel restored" >&2
  else
    echo "deploy: WARNING: previous release $previous_rel could not be rebuilt and restarted" >&2
  fi
}

wait_healthy() {
  local attempt=1
  while [ "$attempt" -le "$health_retries" ]; do
    if curl -skf -o /dev/null --resolve "$domain:443:127.0.0.1" "https://$domain/"; then
      echo "deploy: $domain is healthy"
      return 0
    fi
    echo "deploy: health check retry $attempt/$health_retries..." >&2
    attempt=$((attempt + 1))
    if [ "$attempt" -le "$health_retries" ] && [ "$health_interval" -gt 0 ]; then
      sleep "$health_interval"
    fi
  done
  return 1
}

echo "deploy: activating release $release_id in $site_dir"
write_current "$release_rel"
set_compose "$release_dir"

if ! docker compose "${compose_cmd[@]}" build; then
  echo "deploy: build failed for release $release_id" >&2
  write_current "$previous_rel"
  exit 1
fi

if ! docker compose "${compose_cmd[@]}" up -d --no-build --force-recreate; then
  echo "deploy: start failed for release $release_id" >&2
  rollback
  exit 1
fi

if ! wait_healthy; then
  echo "deploy: health check failed for release $release_id" >&2
  rollback
  exit 1
fi

echo "deploy: release $release_id is live"
