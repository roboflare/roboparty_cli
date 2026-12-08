#!/usr/bin/env bash
# Keep the release tag and the three version sources in sync.
#
# The release workflow (.github/workflows/release.yml) refuses to build when
# the tag, __init__.py, pyproject.toml and debian/changelog disagree. This
# script is the single place that reads and writes those values, and CI
# (.github/workflows/ci.yml) runs `--check` on every push so drift is caught
# before a release is published.
#
# Usage:
#   scripts/bump_version.sh --check                # verify the three sources
#   scripts/bump_version.sh --check --tag v0.3.0   # also compare the tag
#   scripts/bump_version.sh 0.4.0                  # bump all three sources
#
# --check resolves the tag from --tag, from GITHUB_REF (refs/tags/vX) in CI, or
# from a v* tag pointing at HEAD locally. With no tag it only compares the
# three files.
#
# Bumping rewrites the files in place and prepends a debian/changelog entry; it
# does not commit or tag. Review the diff, then:
#   git commit -am "chore(release): bump version to 0.4.0"
#   git tag v0.4.0
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
INIT_FILE="${ROOT}/src/roboparty_cli/__init__.py"
PYPROJECT_FILE="${ROOT}/pyproject.toml"
CHANGELOG_FILE="${ROOT}/debian/changelog"
DEB_PACKAGE="roboparty-cli"
DEB_REVISION="1"

CHECK=0
TAG=""
VERSION=""

usage() {
  # Print the whole header comment: it documents both modes and their flags.
  awk 'NR > 1 && /^#/ { print; next } NR > 1 { exit }' "$0"
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --check) CHECK=1; shift ;;
    --tag) TAG="${2:-}"; shift 2 ;;
    --tag=*) TAG="${1#*=}"; shift ;;
    -h | --help)
      usage
      exit 0
      ;;
    -*)
      echo "unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
    *)
      if [[ -n "$VERSION" ]]; then
        echo "unexpected argument: $1" >&2
        usage >&2
        exit 2
      fi
      VERSION="$1"
      shift
      ;;
  esac
done

read_init_version() {
  grep -oP '__version__\s*=\s*"\K[^"]+' "$INIT_FILE"
}

read_pyproject_version() {
  grep -m1 -oP '^version\s*=\s*"\K[^"]+' "$PYPROJECT_FILE"
}

read_changelog_version() {
  head -n1 "$CHANGELOG_FILE" | grep -oP '\((.*?)\)' | tr -d '()' | cut -d'-' -f1
}

# Print the tag to compare against, without a leading "v"; empty when unknown.
resolve_tag() {
  local tag="$TAG"
  if [[ -z "$tag" && "${GITHUB_REF:-}" == refs/tags/* ]]; then
    tag="${GITHUB_REF#refs/tags/}"
  fi
  if [[ -z "$tag" ]]; then
    tag="$(git -C "$ROOT" tag --points-at HEAD --list 'v*' 2>/dev/null | head -n1 || true)"
  fi
  printf '%s' "${tag#v}"
}

# Fail unless __init__.py, pyproject.toml and debian/changelog agree.
assert_sources_agree() {
  local init pyproject changelog
  init="$(read_init_version)"
  pyproject="$(read_pyproject_version)"
  changelog="$(read_changelog_version)"
  echo "init=$init pyproject=$pyproject changelog=$changelog"
  if [[ -z "$init" || -z "$pyproject" || -z "$changelog" ]]; then
    echo "::error::Could not read every version source"
    exit 1
  fi
  if [[ "$init" != "$pyproject" ]] || [[ "$init" != "$changelog" ]]; then
    echo "::error::Version mismatch"
    exit 1
  fi
}

check_versions() {
  local tag
  assert_sources_agree
  tag="$(resolve_tag)"
  if [[ -n "$tag" && "$tag" != "$(read_init_version)" ]]; then
    echo "::error::Tag $tag does not match $(read_init_version)"
    exit 1
  fi
  if [[ -n "$tag" ]]; then
    echo "Versions agree with tag v$tag"
  else
    echo "Version sources agree"
  fi
}

# Print "Name <email>" for the changelog trailer: DEB* env vars, then git
# config, then the signature of the previous entry (CI checkouts have none).
maintainer_ident() {
  local name="" email=""
  if [[ -z "$name" ]]; then
    name="${DEBFULLNAME:-}"
  fi
  if [[ -z "$email" ]]; then
    email="${DEBEMAIL:-}"
  fi
  if [[ -z "$name" ]]; then
    name="$(git -C "$ROOT" config user.name 2>/dev/null || true)"
  fi
  if [[ -z "$email" ]]; then
    email="$(git -C "$ROOT" config user.email 2>/dev/null || true)"
  fi
  if [[ -z "$name" ]]; then
    name="$(sed -n 's/^ -- \(.*\) <[^>]*>  .*/\1/p' "$CHANGELOG_FILE" | head -n1 || true)"
  fi
  if [[ -z "$email" ]]; then
    email="$(sed -n 's/^ -- .* <\([^>]*\)>  .*/\1/p' "$CHANGELOG_FILE" | head -n1 || true)"
  fi
  if [[ -z "$name" || -z "$email" ]]; then
    echo "error: set DEBFULLNAME/DEBEMAIL or git user.name/user.email" >&2
    exit 1
  fi
  printf '%s <%s>' "$name" "$email"
}

bump_version() {
  local version="$1" previous author stamp tmp
  if [[ ! "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
    echo "error: version must look like 1.2.3 (got: '$version')" >&2
    exit 2
  fi
  assert_sources_agree
  previous="$(read_init_version)"
  if [[ "$previous" == "$version" ]]; then
    echo "Already at $version; nothing to do."
    return 0
  fi

  author="$(maintainer_ident)"
  stamp="$(date -R)"

  # Only the first top-level version key in pyproject.toml is [project].version;
  # the 0,/re/ range keeps later keys (e.g. a dependency's) untouched.
  sed -i -E "s/^__version__[[:space:]]*=[[:space:]]*\".*\"/__version__ = \"${version}\"/" "$INIT_FILE"
  sed -i -E "0,/^version[[:space:]]*=/{s/^version[[:space:]]*=[[:space:]]*\".*\"/version = \"${version}\"/}" "$PYPROJECT_FILE"

  tmp="$(mktemp "${CHANGELOG_FILE}.XXXXXX")"
  {
    printf '%s (%s-%s) unstable; urgency=medium\n\n' "$DEB_PACKAGE" "$version" "$DEB_REVISION"
    printf '  * Bump version to %s across __init__.py, pyproject.toml and this\n' "$version"
    printf '    changelog.\n\n'
    printf ' -- %s  %s\n\n' "$author" "$stamp"
    cat "$CHANGELOG_FILE"
  } >"$tmp"
  mv "$tmp" "$CHANGELOG_FILE"
  chmod 644 "$CHANGELOG_FILE"

  assert_sources_agree
  echo
  echo "Bumped ${previous} -> ${version}. Next:"
  echo "  git commit -am \"chore(release): bump version to ${version}\""
  echo "  git tag v${version}"
}

if [[ "$CHECK" -eq 1 ]]; then
  if [[ -n "$VERSION" ]]; then
    echo "error: --check takes no version argument" >&2
    exit 2
  fi
  check_versions
else
  if [[ -z "$VERSION" ]]; then
    usage >&2
    exit 2
  fi
  bump_version "$VERSION"
fi
