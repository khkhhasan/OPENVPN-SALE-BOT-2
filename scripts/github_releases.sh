#!/usr/bin/env bash
# Create formal GitHub Releases for version tags.
#
# A pushed git tag alone only appears on the repository "Tags" page. A
# GitHub Release is a separate object shown on the "Releases" page, with
# title/notes. This helper creates those release objects from existing
# vX.Y.Z tags, using the matching CHANGELOG.md section as release notes.
#
# Usage:
#   scripts/github_releases.sh one v1.3.34   # one tag (empty = latest tag)
#   scripts/github_releases.sh all           # every vX.Y.Z tag, oldest first
#   scripts/github_releases.sh extract v1.3.34
#
# Authentication: GH_TOKEN env var (GitHub Actions provides it automatically
# as ${{ github.token }} with contents:write permission).
set -euo pipefail

REPO="${GITHUB_REPOSITORY:-}"

resolve_repo() {
    if [ -n "$REPO" ]; then
        return 0
    fi
    local url
    url="$(git remote get-url origin 2>/dev/null || true)"
    REPO="$(printf '%s' "$url" \
        | sed -E 's#^(git@github\.com:|https://github\.com/|ssh://git@github\.com/)##; s#\.git$##')"
    if [ -z "$REPO" ] || [ "$REPO" = "$url" ]; then
        REPO=""
    fi
}

extract_notes() {
    local tag="${1:-}" version tmp notes
    if [ -z "$tag" ]; then
        echo "usage: $0 extract <tag>" >&2
        return 2
    fi
    version="${tag#v}"
    tmp="$(mktemp)"
    notes="$(mktemp)"
    # Read CHANGELOG.md as it was at that tag (so backfilled old releases get
    # their own era's notes, not today's changelog).
    if ! git show "${tag}:CHANGELOG.md" >"$tmp" 2>/dev/null; then
        : >"$tmp"
    fi
    awk -v ver="$version" '
        $0 == "## " ver { in_section = 1; next }
        in_section && /^## / { exit }
        in_section { print }
    ' "$tmp" >"$notes"
    if ! grep -q '[^[:space:]]' "$notes"; then
        # Fallback: commit message of the tagged commit.
        {
            printf '# %s\n\n' "$tag"
            git log -1 --format=%B "$tag" 2>/dev/null || true
        } >"$notes.tmp"
        mv "$notes.tmp" "$notes"
    fi
    cat "$notes"
    rm -f "$tmp" "$notes"
}

release_exists() {
    gh release view "$1" --repo "$REPO" >/dev/null 2>&1
}

create_one() {
    local tag="${1:-}" notes
    resolve_repo
    if [ -z "$REPO" ]; then
        echo "error: cannot determine GitHub repository (set GITHUB_REPOSITORY)" >&2
        return 1
    fi
    if [ -z "$tag" ]; then
        tag="$(git tag --list 'v*' --sort=-v:refname | head -n 1)"
    fi
    if [ -z "$tag" ]; then
        echo "error: no version tag found" >&2
        return 1
    fi
    if ! git rev-parse --verify "${tag}^{commit}" >/dev/null 2>&1; then
        echo "error: tag not found locally: $tag" >&2
        return 1
    fi
    if release_exists "$tag"; then
        echo "Release $tag already exists in $REPO; skipping."
        return 0
    fi
    notes="$(mktemp)"
    extract_notes "$tag" >"$notes"
    if gh release create "$tag" --repo "$REPO" --title "$tag" \
            --verify-tag --notes-file "$notes"; then
        echo "Created release $tag."
    elif release_exists "$tag"; then
        # Created concurrently by another run.
        echo "Release $tag now exists (created concurrently); continuing."
    else
        echo "error: failed to create release $tag" >&2
        rm -f "$notes"
        return 1
    fi
    rm -f "$notes"
}

create_all() {
    resolve_repo
    if git remote get-url origin >/dev/null 2>&1; then
        git fetch --force --tags origin >/dev/null 2>&1 || true
    fi
    local tag status=0 count=0
    while IFS= read -r tag; do
        [ -n "$tag" ] || continue
        count=$((count + 1))
        create_one "$tag" || status=1
    done < <(git tag --list 'v*' --sort=v:refname \
        | grep -E '^v[0-9]+\.[0-9]+\.[0-9]+$' || true)
    echo "Processed $count version tag(s)."
    return "$status"
}

case "${1:-}" in
    one)     create_one "${2:-}" ;;
    all)     create_all ;;
    extract) extract_notes "${2:-}" ;;
    *)
        echo "usage: $0 {one <tag>|all|extract <tag>}" >&2
        exit 2
        ;;
esac
