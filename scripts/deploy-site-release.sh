#!/usr/bin/env bash
# Deploy one release of a static site (nginx container behind Traefik) on the
# Hetzner box without relying on a git checkout on the server.
#
# Layout under --site-dir (for example /opt/projects/fivucsas/landing-website):
#   releases/<release-id>/   the files the image needs (shipped by the workflow)
#   CURRENT                  relative path of the live release (releases/<id>)
#   .deploy/<release-id>/    this script, one path per site and release
#   docker-compose.prod.migrated.yml   optional server-local overlay, applied
#                              in addition when it exists
#
# The workflow uploads into a brand-new releases/<release-id>/ directory, so a
# release never inherits files (for example old hashed assets in dist/) from a
# previous deploy. This script locks the site, checks the uploaded files, writes
# a unique release marker into the release's index page, builds and starts the
# release, health-checks that the public URL answers 200 with this release's
# marker through Traefik, and only then points CURRENT at the new release. The
# previous release is kept; on a failed start or health check it is rebuilt,
# restarted and health-checked before the script fails. The three newest
# releases are kept and older ones below releases/ are pruned.
set -euo pipefail

usage() {
  cat <<'EOF'
Usage: deploy-site-release.sh --site-dir DIR --release ID --domain HOST --project NAME --index PATH [options]

Options:
  --site-dir DIR        Site directory holding releases/ and CURRENT
  --release ID          Release id shipped into releases/ID (must be new)
  --domain HOST         Public host name used for the health check
  --project NAME        Fixed docker compose project name
  --index PATH          Served index page inside the release (marker is written there)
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
project=""
index_rel=""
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
    --project)
      need_arg "$@"
      project=$2
      shift 2
      ;;
    --index)
      need_arg "$@"
      index_rel=$2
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
[ -n "$project" ] || die "--project is required"
[ -n "$index_rel" ] || die "--index is required"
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
releases_root="$site_dir/releases"
index_tmp=""
lock_mode=""
lock_dir=""
committed=0
up_attempted=0

cleanup() {
  rm -f -- "$current_file.tmp" 2>/dev/null || true
  if [ -n "$index_tmp" ]; then
    rm -f -- "$index_tmp" 2>/dev/null || true
  fi
  if [ "$lock_mode" = "mkdir" ] && [ -n "$lock_dir" ]; then
    rm -rf -- "$lock_dir" 2>/dev/null || true
  fi
}

acquire_lock() {
  local lock_file="$site_dir/.deploy.lock"
  if command -v flock >/dev/null 2>&1; then
    exec 9>"$lock_file"
    flock -n 9 || die "another deploy is already running for $site_dir"
    lock_mode="flock"
  else
    lock_dir="$site_dir/.deploy.lock.d"
    mkdir -- "$lock_dir" 2>/dev/null || die "another deploy is already running for $site_dir"
    lock_mode="mkdir"
  fi
}

trap cleanup EXIT
acquire_lock

[ -d "$release_dir" ] || die "release folder not found: $release_dir"

for required in Dockerfile nginx.conf .dockerignore docker-compose.prod.yml; do
  [ -f "$release_dir/$required" ] || die "release $release_id is missing $required"
done
[ -f "$release_dir/$index_rel" ] || die "release $release_id is missing $index_rel"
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

marker_for() {
  printf 'fivucsas-release:%s:%s' "$domain" "$1"
}

inject_marker() {
  local dir="$1"
  local id="$2"
  local index_file="$dir/$index_rel"
  local marker
  marker=$(marker_for "$id")
  if [ ! -f "$index_file" ]; then
    echo "deploy: WARNING: no index page $index_rel in $id; marker not written" >&2
    return 0
  fi
  if grep -qF "$marker" "$index_file"; then
    return 0
  fi
  index_tmp="$index_file.tmp.$$"
  if grep -qi '</head>' "$index_file"; then
    awk -v marker="<!-- $marker -->" '
      {
        line = $0
        pos = index(tolower(line), "</head>")
        if (!done && pos > 0) {
          line = substr(line, 1, pos - 1) marker substr(line, pos)
          done = 1
        }
        print line
      }
    ' "$index_file" > "$index_tmp"
  else
    { cat "$index_file"; printf '\n<!-- %s -->\n' "$marker"; } > "$index_tmp"
  fi
  mv -f -- "$index_tmp" "$index_file"
  index_tmp=""
}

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
      releases|CURRENT|CURRENT.tmp|.deploy*|docker-compose.prod.migrated.yml) continue ;;
    esac
    cp -a -- "$entry" "$legacy_dir/"
  done
  previous_rel=$legacy_rel
  echo "deploy: captured the existing layout as $previous_rel"
fi

project_fixed=$project
compose_cmd=()
set_compose() {
  local dir="$1"
  compose_cmd=(-p "$project_fixed" -f "$dir/docker-compose.prod.yml")
  if [ -f "$site_dir/docker-compose.prod.migrated.yml" ]; then
    compose_cmd+=(-f "$site_dir/docker-compose.prod.migrated.yml")
  fi
}

wait_healthy() {
  local expected_marker="$1"
  local attempt=1 response status body
  while [ "$attempt" -le "$health_retries" ]; do
    if response=$(curl -sk --resolve "$domain:443:127.0.0.1" -w '\n%{http_code}' "https://$domain/" 2>/dev/null); then
      status=${response##*$'\n'}
      body=${response%$'\n'*}
      if [ "$status" = "200" ]; then
        if [ -z "$expected_marker" ]; then
          echo "deploy: $domain is healthy (HTTP 200)"
          return 0
        fi
        case "$body" in
          *"$expected_marker"*)
            echo "deploy: $domain is healthy (release marker matched)"
            return 0
            ;;
        esac
      fi
    fi
    echo "deploy: health check retry $attempt/$health_retries..." >&2
    attempt=$((attempt + 1))
    if [ "$attempt" -le "$health_retries" ] && [ "$health_interval" -gt 0 ]; then
      sleep "$health_interval"
    fi
  done
  return 1
}

rollback() {
  write_current "$previous_rel"
  if [ -z "$previous_rel" ]; then
    echo "deploy: no previous release to restore" >&2
    return 1
  fi
  local previous_id="${previous_rel#releases/}"
  echo "deploy: restoring previous release $previous_rel" >&2
  inject_marker "$site_dir/$previous_rel" "$previous_id"
  set_compose "$site_dir/$previous_rel"
  if ! docker compose "${compose_cmd[@]}" build; then
    echo "deploy: WARNING: previous release $previous_rel build failed" >&2
    return 1
  fi
  if ! docker compose "${compose_cmd[@]}" up -d --no-build --force-recreate; then
    echo "deploy: WARNING: previous release $previous_rel could not be started" >&2
    return 1
  fi
  if ! wait_healthy "$(marker_for "$previous_id")"; then
    echo "deploy: WARNING: previous release $previous_rel did not pass its health check" >&2
    return 1
  fi
  echo "deploy: previous release $previous_rel restored and healthy" >&2
  return 0
}

on_signal() {
  trap - INT TERM HUP
  echo "deploy: interrupted; leaving the previous release in place" >&2
  if [ "$committed" = "0" ] && [ "$up_attempted" = "1" ]; then
    rollback || true
  fi
  exit 130
}

trap on_signal INT TERM HUP

write_current() {
  local rel="$1"
  if [ -n "$rel" ]; then
    printf '%s\n' "$rel" > "$current_file.tmp"
    mv -f -- "$current_file.tmp" "$current_file"
  else
    rm -f -- "$current_file.tmp" "$current_file"
  fi
}

prune_releases() {
  [ -d "$releases_root" ] || return 0
  local keep_names=() dir name current_name idx keep k resolved releases_real
  if [ -f "$current_file" ]; then
    current_name=$(head -n 1 "$current_file" | tr -d '[:space:]')
    current_name=${current_name#releases/}
    [ -n "$current_name" ] && keep_names+=("$current_name")
  fi
  if [ -n "$previous_rel" ]; then
    keep_names+=("${previous_rel#releases/}")
  fi
  idx=0
  while IFS= read -r dir; do
    dir=${dir%/}
    name=$(basename "$dir")
    [ -n "$name" ] || continue
    case "$name" in .|..|*/*) continue ;; esac
    case "$name" in *[!A-Za-z0-9._-]*) continue ;; esac
    keep_names+=("$name")
    idx=$((idx + 1))
    [ "$idx" -ge 3 ] && break
  done < <(ls -1dt "$releases_root"/*/ 2>/dev/null || true)

  releases_real=$(cd "$releases_root" && pwd -P) || return 0
  for dir in "$releases_root"/*/; do
    [ -d "$dir" ] || continue
    dir=${dir%/}
    name=$(basename "$dir")
    case "$name" in .|..|*/*) continue ;; esac
    case "$name" in *[!A-Za-z0-9._-]*) continue ;; esac
    keep=0
    for k in "${keep_names[@]}"; do
      if [ "$k" = "$name" ]; then
        keep=1
        break
      fi
    done
    [ "$keep" = "1" ] && continue
    [ -L "$dir" ] && continue
    resolved=$(cd "$dir" 2>/dev/null && pwd -P) || continue
    if [ "$resolved" != "$releases_real/$name" ]; then
      echo "deploy: skipping unexpected path $dir" >&2
      continue
    fi
    case "$resolved" in
      "$releases_real"/*) ;;
      *)
        echo "deploy: skipping path outside releases: $dir" >&2
        continue
        ;;
    esac
    echo "deploy: pruning old release $name"
    rm -rf -- "$resolved"
  done
}

echo "deploy: deploying release $release_id in $site_dir"
inject_marker "$release_dir" "$release_id"
set_compose "$release_dir"

if ! docker compose "${compose_cmd[@]}" build; then
  echo "deploy: build failed for release $release_id" >&2
  exit 1
fi

up_attempted=1
if ! docker compose "${compose_cmd[@]}" up -d --no-build --force-recreate; then
  echo "deploy: start failed for release $release_id" >&2
  rollback || true
  exit 1
fi

if ! wait_healthy "$(marker_for "$release_id")"; then
  echo "deploy: health check failed for release $release_id" >&2
  rollback || true
  exit 1
fi

write_current "$release_rel"
committed=1
prune_releases
echo "deploy: release $release_id is live"
