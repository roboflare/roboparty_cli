#!/usr/bin/env bash
# Sync the latest (or a specific) release of GitHub roboflare/roboparty_cli to
# the Gitee roboflare/roboparty_cli Releases ("发行版") page, including all assets.
#
# Expected GitHub release assets (per tag vV), from
# roboparty_cli/.github/workflows/release.yml:
#   roboparty-cli_V-1_all.deb           Debian package (Architecture: all)
#   roboparty_cli-V-py3-none-any.whl    Python wheel
#   roboparty_cli-V.tar.gz              Python source distribution
# (The script mirrors every GitHub asset verbatim, so this list is informational.)
#
# roboparty_cli has no self-updater manifest, so every asset is copied as-is
# and no checksum file is rewritten.
#
# Usage:
#   scripts/sync-release.sh --dry-run
#   scripts/sync-release.sh --check
#   scripts/sync-release.sh --tag v0.1.0
#   scripts/sync-release.sh --tag v0.1.0 --force --check
#   scripts/sync-release.sh --env-file .env
#
# Prerequisites:
#   - curl and jq (Linux: sudo apt-get update && sudo apt-get install -y curl jq)
#   - GITEE_ACCESS_TOKEN: Gitee private token with `projects` scope
#     (https://gitee.com/profile/personal_access_tokens)
#   - GITHUB_TOKEN (optional): GitHub token to avoid API rate limits
#     (https://github.com/settings/tokens)
#
# Notes:
#   - The new Gitee tag is created from GITEE_TARGET_COMMITISH (default: main).
#   - Gitee has no update-release API: an existing release is skipped unless
#     --force is given, which deletes the old release and its attachments
#     before recreating it.
#   - Assets are downloaded to a temp dir (--assets-dir reuses a cache) then
#     uploaded as Gitee release attachments (per-file limit applies; roboparty_cli
#     assets are far below it).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="${ENV_FILE:-}"
TAG=""
FORCE=0
DRY_RUN=0
CHECK=0
KEEP=0
ASSETS_DIR=""
RELEASE_URL=""

usage() {
  # Print the whole header comment, not a fixed line range: the asset list
  # above changes whenever release.yml grows a new artefact.
  awk 'NR > 1 && /^#/ { print; next } NR > 1 { exit }' "$0"
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --github-owner) GITHUB_OWNER="${2:-}"; shift 2 ;;
    --github-owner=*) GITHUB_OWNER="${1#*=}"; shift ;;
    --github-repo) GITHUB_REPO="${2:-}"; shift 2 ;;
    --github-repo=*) GITHUB_REPO="${1#*=}"; shift ;;
    --gitee-owner) GITEE_OWNER="${2:-}"; shift 2 ;;
    --gitee-owner=*) GITEE_OWNER="${1#*=}"; shift ;;
    --gitee-repo) GITEE_REPO="${2:-}"; shift 2 ;;
    --gitee-repo=*) GITEE_REPO="${1#*=}"; shift ;;
    --tag) TAG="${2:-}"; shift 2 ;;
    --tag=*) TAG="${1#*=}"; shift ;;
    --assets-dir) ASSETS_DIR="${2:-}"; shift 2 ;;
    --assets-dir=*) ASSETS_DIR="${1#*=}"; shift ;;
    --env-file) ENV_FILE="${2:-}"; shift 2 ;;
    --env-file=*) ENV_FILE="${1#*=}"; shift ;;
    --force) FORCE=1; shift ;;
    --dry-run) DRY_RUN=1; shift ;;
    --check) CHECK=1; shift ;;
    --keep) KEEP=1; shift ;;
    -h|--help)
      usage
      exit 0
      ;;
    -*)
      echo "unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
    *)
      echo "unexpected argument: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

if [[ -n "$ENV_FILE" ]]; then
  if [[ ! -f "$ENV_FILE" ]]; then
    echo "error: env file not found: $ENV_FILE" >&2
    exit 1
  fi
  echo "Loading env from $ENV_FILE"
  set -a
  # shellcheck disable=SC1090
  source <(grep -E '^[A-Za-z_][A-Za-z0-9_]*=' "$ENV_FILE" | sed 's/\r$//')
  set +a
elif [[ -f "$ROOT/.env" ]]; then
  echo "Loading env from $ROOT/.env"
  set -a
  # shellcheck disable=SC1090
  source <(grep -E '^[A-Za-z_][A-Za-z0-9_]*=' "$ROOT/.env" | sed 's/\r$//')
  set +a
fi

GITHUB_OWNER="${GITHUB_OWNER:-roboflare}"
GITHUB_REPO="${GITHUB_REPO:-roboparty_cli}"
GITEE_OWNER="${GITEE_OWNER:-roboflare}"
GITEE_REPO="${GITEE_REPO:-roboparty_cli}"
GITEE_ACCESS_TOKEN="${GITEE_ACCESS_TOKEN:-}"
GITHUB_TOKEN="${GITHUB_TOKEN:-}"
GITEE_TARGET_COMMITISH="${GITEE_TARGET_COMMITISH:-main}"

if [[ -z "$GITEE_ACCESS_TOKEN" && "$DRY_RUN" -eq 0 ]]; then
  echo "error: GITEE_ACCESS_TOKEN is required (Gitee private token with 'projects' scope)" >&2
  exit 2
fi

require_cmd() {
  if ! command -v "$1" >/dev/null 2>&1; then
    echo "error: required command not found: $1" >&2
    case "$1" in
      jq)
        cat >&2 <<'EOF'
Install jq, then retry:

  sudo apt-get update && sudo apt-get install -y jq
EOF
        ;;
    esac
    exit 1
  fi
}
require_cmd curl
require_cmd jq

GH_API="https://api.github.com/repos/${GITHUB_OWNER}/${GITHUB_REPO}"
GITEE_API="https://gitee.com/api/v5/repos/${GITEE_OWNER}/${GITEE_REPO}"

# GET a GitHub API path; echoes the JSON body on success.
gh_get() {
  local path="$1" tmp code
  tmp="$(mktemp)"
  local -a args=(-sS -o "$tmp" -w '%{http_code}')
  if [[ -n "$GITHUB_TOKEN" ]]; then
    args+=(-H "Authorization: Bearer $GITHUB_TOKEN")
  fi
  args+=("${GH_API}${path}")
  code="$(curl "${args[@]}")" || {
    rm -f "$tmp"
    echo "error: curl failed for ${GH_API}${path}" >&2
    return 1
  }
  if [[ "$code" != "200" ]]; then
    echo "error: GitHub GET ${path} -> HTTP ${code}" >&2
    sed -n '1,5p' "$tmp" >&2 || true
    if [[ "$code" == "404" && -z "$GITHUB_TOKEN" ]]; then
      echo "hint: unauthenticated GitHub requests are rate-limited and may 404;" >&2
      echo "hint: set GITHUB_TOKEN to avoid the limit." >&2
    fi
    rm -f "$tmp"
    return 1
  fi
  cat "$tmp"
  rm -f "$tmp"
}

# GET a Gitee API path; echoes the JSON body on success. Gitee masks 401/403 for
# private repos as HTTP 404 ("Not Found Project"), so access_token is always sent
# via -G --data-urlencode.
gitee_get() {
  local path="$1" tmp code
  tmp="$(mktemp)"
  code="$(curl -sS -G -o "$tmp" -w '%{http_code}' \
    --data-urlencode "access_token=${GITEE_ACCESS_TOKEN}" \
    "${GITEE_API}${path}")" || {
    rm -f "$tmp"
    echo "error: curl failed for ${GITEE_API}${path}" >&2
    return 1
  }
  if [[ "$code" != "200" ]]; then
    echo "error: Gitee GET ${path} -> HTTP ${code}" >&2
    sed -n '1,5p' "$tmp" >&2 || true
    rm -f "$tmp"
    return 1
  fi
  cat "$tmp"
  rm -f "$tmp"
}

# POST a Gitee API path with --data-urlencode key=value args; echoes the body.
gitee_post() {
  local path="$1"
  shift
  local tmp code kv
  tmp="$(mktemp)"
  local -a args=(-sS -o "$tmp" -w '%{http_code}' -X POST)
  args+=(--data-urlencode "access_token=${GITEE_ACCESS_TOKEN}")
  for kv in "$@"; do
    args+=(--data-urlencode "$kv")
  done
  args+=("${GITEE_API}${path}")
  code="$(curl "${args[@]}")" || {
    rm -f "$tmp"
    echo "error: curl failed for ${GITEE_API}${path}" >&2
    return 1
  }
  if [[ "$code" != "2"* ]]; then
    echo "error: Gitee POST ${path} -> HTTP ${code}" >&2
    sed -n '1,5p' "$tmp" >&2 || true
    rm -f "$tmp"
    return 1
  fi
  cat "$tmp"
  rm -f "$tmp"
}

# DELETE a Gitee API path (used by --force).
gitee_delete() {
  local path="$1" tmp code
  tmp="$(mktemp)"
  code="$(curl -sS -o "$tmp" -w '%{http_code}' -X DELETE \
    --data-urlencode "access_token=${GITEE_ACCESS_TOKEN}" \
    "${GITEE_API}${path}")" || {
    rm -f "$tmp"
    echo "error: curl failed for ${GITEE_API}${path}" >&2
    return 1
  }
  if [[ "$code" != "2"* ]]; then
    echo "error: Gitee DELETE ${path} -> HTTP ${code}" >&2
    sed -n '1,5p' "$tmp" >&2 || true
    rm -f "$tmp"
    return 1
  fi
  rm -f "$tmp"
}

# Find the Gitee release id for a tag, or print nothing if absent.
find_gitee_release() {
  local tag="$1" page=1 json count id
  while :; do
    json="$(gitee_get "/releases?per_page=100&page=${page}")"
    count="$(jq 'length' <<<"$json")"
    if [[ "$count" -eq 0 ]]; then
      break
    fi
    id="$(jq -r --arg t "$tag" '.[] | select(.tag_name == $t) | .id' <<<"$json" | head -n1)"
    if [[ -n "$id" ]]; then
      printf '%s\n' "$id"
      return 0
    fi
    if [[ "$count" -lt 100 ]]; then
      break
    fi
    page=$((page + 1))
  done
}

# Create the Gitee release; echoes ONLY its id to stdout (or "dry-run").
# Log output goes to stderr so the id stays clean under $(...).
# On success also sets RELEASE_URL from the response.
create_gitee_release() {
  local tag="$1" name="$2" body="$3" prerelease="$4" resp id
  echo "Creating Gitee release ${tag} ..." >&2
  if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "  [dry-run] POST ${GITEE_API}/releases (tag_name=${tag} name=${name} prerelease=${prerelease} target_commitish=${GITEE_TARGET_COMMITISH})" >&2
    printf '%s\n' "dry-run"
    return 0
  fi
  resp="$(gitee_post "/releases" \
    "tag_name=${tag}" \
    "name=${name}" \
    "body=${body}" \
    "prerelease=${prerelease}" \
    "target_commitish=${GITEE_TARGET_COMMITISH}")"
  id="$(jq -r '.id // empty' <<<"$resp")"
  if [[ -z "$id" ]]; then
    echo "error: Gitee create release returned no id" >&2
    printf '%s\n' "$resp" >&2
    exit 1
  fi
  RELEASE_URL="$(jq -r '.html_url // empty' <<<"$resp")"
  printf '%s\n' "$id"
}

# Upload a single asset file to a Gitee release.
upload_asset() {
  local release_id="$1" file="$2" name="$3" tmp code
  if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "  [dry-run] upload ${name} to Gitee release (would POST attach_files)" >&2
    return 0
  fi
  echo "  uploading ${name} ..."
  tmp="$(mktemp)"
  code="$(curl -sS -o "$tmp" -w '%{http_code}' -X POST \
    -F "access_token=${GITEE_ACCESS_TOKEN}" \
    -F "file=@${file}" \
    -F "filename=${name}" \
    "${GITEE_API}/releases/${release_id}/attach_files")" || {
    rm -f "$tmp"
    echo "error: attach upload failed for ${name}" >&2
    return 1
  }
  if [[ "$code" != "2"* ]]; then
    echo "error: Gitee attach_files ${name} -> HTTP ${code}" >&2
    sed -n '1,5p' "$tmp" >&2 || true
    rm -f "$tmp"
    return 1
  fi
  rm -f "$tmp"
  echo "  uploaded ${name}"
}

# Verify the Gitee release has exactly the expected asset names.
verify_release() {
  local release_id="$1"
  shift
  local json actual expected count
  json="$(gitee_get "/releases/${release_id}")"
  count="$(jq '.attach_files | length' <<<"$json")"
  actual="$(jq -r '.attach_files[]?.name // empty' <<<"$json" | sort)"
  expected="$(printf '%s\n' "$@" | sort)"
  echo "Verified: ${count} attachment(s) on Gitee release ${release_id}"
  if [[ "$actual" != "$expected" ]]; then
    echo "error: attachment name mismatch" >&2
    diff <(printf '%s\n' "$expected") <(printf '%s\n' "$actual") >&2 || true
    exit 1
  fi
}

echo "GitHub: ${GITHUB_OWNER}/${GITHUB_REPO}  Gitee: ${GITEE_OWNER}/${GITEE_REPO}"
if [[ -n "$TAG" ]]; then
  echo "Fetching GitHub release ${TAG} ..."
  GH_PATH="/releases/tags/${TAG}"
else
  echo "Fetching GitHub latest release ..."
  GH_PATH="/releases/latest"
fi
gh_json="$(gh_get "${GH_PATH}")"
tag_name="$(jq -r '.tag_name' <<<"$gh_json")"
name="$(jq -r '(.name // .tag_name)' <<<"$gh_json")"
body="$(jq -r '(.body // "")' <<<"$gh_json")"
prerelease="$(jq -r '(.prerelease // false)' <<<"$gh_json")"

ASSET_NAMES=()
ASSET_URLS=()      # API asset url (used for download; needs token + octet-stream)
ASSET_WEB_URLS=()  # browser_download_url (fallback / reference only)
while IFS=$'\t' read -r aname aurl aweb; do
  [[ -n "$aname" ]] || continue
  ASSET_NAMES+=("$aname")
  ASSET_URLS+=("$aurl")
  ASSET_WEB_URLS+=("$aweb")
done < <(jq -r '.assets[]? | "\(.name)\t\(.url)\t\(.browser_download_url)"' <<<"$gh_json")

echo "Release ${tag_name} (prerelease=${prerelease}), ${#ASSET_NAMES[@]} asset(s)."

# Idempotency: skip if the tag already has a Gitee release (unless --force).
existing_id="$(find_gitee_release "${tag_name}")"
if [[ -n "$existing_id" ]]; then
  if [[ "$FORCE" -eq 0 ]]; then
    echo "Gitee already has release ${tag_name} (id=${existing_id}); skipping (use --force to rebuild)."
    exit 0
  fi
  echo "WARN: deleting existing Gitee release ${tag_name} (id=${existing_id}) and its attachments (--force)." >&2
  if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "  [dry-run] DELETE ${GITEE_API}/releases/${existing_id}"
  else
    gitee_delete "/releases/${existing_id}"
  fi
  existing_id=""
fi

# Assets staging dir: --assets-dir is a persistent cache, otherwise a temp
# dir that is removed on exit (kept with --keep).
if [[ -n "$ASSETS_DIR" ]]; then
  TMP_ASSETS="$ASSETS_DIR"
  mkdir -p "$TMP_ASSETS"
else
  TMP_ASSETS="$(mktemp -d)"
  if [[ "$KEEP" -eq 0 ]]; then
    trap 'rm -rf "$TMP_ASSETS"' EXIT
  fi
fi

release_id="$(create_gitee_release "${tag_name}" "${name}" "${body}" "${prerelease}")"

for i in "${!ASSET_NAMES[@]}"; do
  aname="${ASSET_NAMES[$i]}"
  aurl="${ASSET_URLS[$i]}"
  afile="${TMP_ASSETS}/${aname}"
  if [[ -f "$afile" ]]; then
    echo "Asset ${aname}: cached at ${afile}"
  elif [[ "$DRY_RUN" -eq 1 ]]; then
    echo "Asset ${aname}: [dry-run] would download ${aurl}"
  else
    echo "Asset ${aname}: downloading ..."
    # Download via the GitHub API asset url (needs auth + octet-stream accept).
    # browser_download_url can 404 for private repos; fall back to it if the API
    # url fails.
    dl_args=(-fsSL --retry 3 -H "Accept: application/octet-stream" -o "$afile")
    if [[ -n "$GITHUB_TOKEN" ]]; then
      dl_args+=(-H "Authorization: Bearer ${GITHUB_TOKEN}")
    fi
    if ! curl "${dl_args[@]}" "$aurl"; then
      echo "  API download failed; retrying browser_download_url ..." >&2
      aweb="${ASSET_WEB_URLS[$i]:-}"
      curl -fsSL --retry 3 -o "$afile" "$aweb"
    fi
  fi
  upload_asset "$release_id" "$afile" "$aname"
done

if [[ "$CHECK" -eq 1 ]]; then
  if [[ "$release_id" == "dry-run" ]]; then
    echo "[dry-run] skip verification"
  else
    verify_release "$release_id" "${ASSET_NAMES[@]}"
  fi
fi

if [[ -z "$RELEASE_URL" ]]; then
  RELEASE_URL="https://gitee.com/${GITEE_OWNER}/${GITEE_REPO}/releases/${tag_name}"
fi
echo
echo "Done: synced ${tag_name} (${#ASSET_NAMES[@]} asset(s)) to Gitee."
echo "  ${RELEASE_URL}"
