#!/usr/bin/env bash
# release.sh VERSION — post-merge deploy for swarph-cli (card #1065).
#
# Opens the release PR and stops. Resumes only when a review is APPROVED on
# that PR's head. Restarts importers one unit at a time and reads each
# process's loaded version from its own image.
#
# Opening needs the release card (--card N) and a cell (--cell NAME, else
# SWARPH_SELF): they become the commit's trailers and the PR title (card #2065).
set -euo pipefail

HERE=$(cd "$(dirname "$0")" && pwd)
LIB="$HERE/scripts/release_check.py"
REPO="${RELEASE_REPO:-BrainSurfing-tech/swarph-cli}"
REMOTE="${RELEASE_REMOTE:-https://github.com/BrainSurfing-tech/swarph-cli.git}"
EXPECTED_HEAD=""
CARD=""
CELL="${SWARPH_SELF:-}"

DRY=0
RESUME=0
RESTART_ONLY=0
VERSION=""

usage() {
  echo "usage: release.sh [--dry-run] --card N [--cell NAME] X.Y.Z" >&2
  echo "       release.sh [--dry-run] [--resume] [--restart-only] [--expected-head SHA] X.Y.Z" >&2
  exit 2
}

# LC_ALL=C: in other locales a range such as 0-9 also matches non-ASCII digits.
check_card() {
  local LC_ALL=C
  if [[ "$1" =~ ^[1-9][0-9]*$ ]]; then return; fi
  echo "release: opening a release needs --card N, a positive whole number" >&2
  exit 2
}

# The same names tools/check_card_trailers.py reads.
check_cell() {
  local LC_ALL=C
  if [[ "$1" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]]; then return; fi
  echo "release: opening a release needs a cell name, from --cell NAME or SWARPH_SELF" >&2
  exit 2
}

while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) DRY=1 ;;
    --resume) RESUME=1 ;;
    --expected-head)
      [ $# -ge 2 ] && [[ "$2" =~ ^[0-9a-f]{40}$ ]] || usage
      EXPECTED_HEAD="$2"; shift ;;
    --card) check_card "${2:-}"; CARD="$2"; shift ;;
    --cell) check_cell "${2:-}"; CELL="$2"; shift ;;
    --restart-only) RESTART_ONLY=1 ;;
    -h|--help) usage ;;
    *)
      if [ -n "$VERSION" ]; then usage; fi
      VERSION="$1"
      ;;
  esac
  shift
done

if [ -n "$EXPECTED_HEAD" ] && { [ "$RESUME" -ne 1 ] || [ "$DRY" -eq 1 ] || [ "$RESTART_ONLY" -eq 1 ]; }; then
  usage
fi

if ! printf '%s' "$VERSION" | grep -Eq '^[0-9]+\.[0-9]+\.[0-9]+$'; then
  echo "release: version must look like X.Y.Z, got '${VERSION}'" >&2
  usage
fi

plan() {
  cat <<EOF
release ${VERSION} would:
1. scratch-clone ${REMOTE}
2. bump version to ${VERSION} in pyproject.toml, src/swarph_cli/__init__.py, plugins/swarph/.*-plugin/plugin.json
3. commit and push branch release/${VERSION}, with the trailers "Swarph-Card: #${CARD:-N}" and "Swarph-Cell: ${CELL:-NAME}"
4. open the release PR and stop; its title is "card #${CARD:-N}: release swarph-cli ${VERSION}"
5. resume only when a review is APPROVED at that PR head; otherwise refuse to merge
6. merge as orchestrators-hue if open; otherwise verify the already-merged PR
7. tag v${VERSION} as an annotated tag on the merge commit and push the tag
8. wait for PyPI to serve ${VERSION}, retrying
9. pip install --no-cache-dir --user --break-system-packages swarph-cli==${VERSION}, retrying until it succeeds
10. discover swarph units whose running process imports swarph_cli
11. restart those units one at a time
12. verify each process started after the install and its loaded version is ${VERSION}, read from the process image, retrying while that read is empty
EOF
}

if [ "$DRY" -eq 1 ]; then
  plan
  exit 0
fi

if [ "$RESUME" -eq 0 ] && [ "$RESTART_ONLY" -eq 0 ]; then
  check_card "$CARD"
  check_cell "$CELL"
fi

refuse_without_approval() {
  local number head reviews merged merge_oid=""
  number=$(gh pr list --repo "$REPO" --head "release/${VERSION}" --state open --json number --jq '.[0].number') || return
  if [ -z "$number" ] || [ "$number" = "null" ]; then
    merged=$(gh pr list --repo "$REPO" --head "release/${VERSION}" --base main --state all \
      --json number,state,headRefOid,mergeCommit,isCrossRepository |
      python3 -c '
import json, sys

prs = [pr for pr in json.load(sys.stdin) if pr["isCrossRepository"] is False]
merged = [pr for pr in prs if pr["state"] == "MERGED"]
if any(pr["state"] == "OPEN" for pr in prs):
    print("opened")
elif len(merged) > 1:
    print("ambiguous")
elif merged:
    pr = merged[0]
    print(pr["number"], pr["headRefOid"], (pr["mergeCommit"] or {}).get("oid"))
else:
    print("closed" if any(pr["state"] == "CLOSED" for pr in prs) else "missing")
') || return
    read -r number head merge_oid <<< "$merged"
    case "$number" in
      closed) echo "refusing release ${VERSION}: release PR was closed without merging" >&2; exit 2 ;;
      ambiguous) echo "refusing release ${VERSION}: multiple merged release PRs" >&2; exit 2 ;;
      opened) echo "refusing release ${VERSION}: release PR is now open; rerun --resume" >&2; exit 2 ;;
      missing) echo "refusing to merge ${VERSION}: no open or merged release PR for release/${VERSION}" >&2; exit 2 ;;
    esac
    if ! [[ "$number" =~ ^[0-9]+$ && "$head" =~ ^[0-9a-f]{40}$ && "$merge_oid" =~ ^[0-9a-f]{40}$ ]]; then
      echo "refusing release ${VERSION}: merged PR has incomplete commit metadata" >&2
      exit 2
    fi
  else
    head=$(gh pr view "$number" --repo "$REPO" --json headRefOid --jq .headRefOid) || return
  fi
  if [ -n "$EXPECTED_HEAD" ] && [ "$head" != "$EXPECTED_HEAD" ]; then
    echo "refusing to merge ${VERSION}: PR head differs from --expected-head" >&2
    exit 2
  fi
  if [ -n "$merge_oid" ]; then
    reviews=$(gh api --paginate --slurp "repos/${REPO}/pulls/${number}/reviews" |
      python3 -c 'import json, sys; json.dump([r for page in json.load(sys.stdin) for r in page], sys.stdout)') || return
  else
    reviews=$(gh api "repos/${REPO}/pulls/${number}/reviews") || return
  fi
  if ! printf '%s' "$reviews" | python3 "$LIB" approval-at-head --head "$head"; then
    echo "refusing to merge ${VERSION}: no APPROVED review at head ${head}" >&2
    exit 2
  fi
  if [ -n "$merge_oid" ]; then
    GIT_NO_REPLACE_OBJECTS=1 verify_merged_release "$head" "$merge_oid" >&2 || return
  fi
  echo "$number $head${merge_oid:+ $merge_oid}"
}

release_version_at() {
  git show "$1:pyproject.toml" | sed -n 's/^version = "\([^"]*\)".*/\1/p'
}

verify_merged_release() {
  local head="$1" merge_oid="$2"
  local head_tree merge_tree release_base previous parent_version head_version
  if ! git fetch --no-tags origin "$head" "$merge_oid" ||
     ! head_tree=$(git rev-parse --verify "${head}^{commit}^{tree}") ||
     ! merge_tree=$(git rev-parse --verify "${merge_oid}^{commit}^{tree}"); then
    echo "refusing release ${VERSION}: could not read the approved head and merge trees" >&2
    return 2
  fi
  # Compare against the base of the approved change, not HEAD or a version guessed from the tag.
  if ! release_base=$(git merge-base --all "$head" "${merge_oid}^1") ||
     ! [[ "$release_base" =~ ^[0-9a-f]{40}$ ]] ||
     ! previous=$(release_version_at "$release_base") ||
     ! parent_version=$(release_version_at "${merge_oid}^1") ||
     ! head_version=$(release_version_at "$head") ||
     ! [[ "$previous" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ &&
          "$previous" != "$VERSION" && "$parent_version" == "$previous" && "$head_version" == "$VERSION" ]]; then
    echo "refusing release ${VERSION}: merge first parent does not hold the previous version of the approved release" >&2
    return 2
  fi
  if [ "$head_tree" != "$merge_tree" ]; then
    if ! python3 -I "$HERE/scripts/release_artifacts.py" "$head" "$merge_oid"; then
      echo "refusing release ${VERSION}: merged tree differs from the approved head; update the release branch to main and request re-review" >&2
      return 2
    fi
  fi
}

merge_as_orchestrators_hue() {
  local number="$1"
  local head="$2"
  local token
  token=$(gh auth token --user orchestrators-hue)
  GH_TOKEN="$token" gh pr merge "$number" --repo "$REPO" --merge --match-head-commit "$head"
}

check_old_version() {
  local directory="$1" old_version="$2" grep_status=0
  shift 2
  if [ -z "$old_version" ]; then
    echo "release: cannot read old version from pyproject.toml" >&2
    exit 1
  fi
  git -C "$directory" grep -n -F -e "$old_version" "$@" -- . ':(exclude)CHANGELOG*' || grep_status=$?
  case "$grep_status" in
    0) echo "release: old version ${old_version} remains outside CHANGELOG; refusing release" >&2; exit 1 ;;
    1) ;;  # git grep found no stale version.
    *) echo "release: could not check for old version ${old_version} (git grep failed)" >&2; exit "$grep_status" ;;
  esac
}

# A squash or merge commit is a new object. Tag that, never the PR head.
tag_merged_release() {
  local number="$1"
  local merge_oid existing old_version
  merge_oid=${2:-}
  if [ -z "$merge_oid" ]; then
    merge_oid=$(gh pr view "$number" --repo "$REPO" --json mergeCommit --jq .mergeCommit.oid)
  fi
  if [ -z "$merge_oid" ] || [ "$merge_oid" = "null" ]; then
    echo "release: PR ${number} has no merge commit to tag" >&2
    exit 1
  fi
  if [ "$#" -eq 1 ]; then
    git fetch origin "$merge_oid"
  fi
  old_version=$(git show "${merge_oid}^1:pyproject.toml" | sed -n 's/^version = "\([^"]*\)".*/\1/p')
  check_old_version . "$old_version" "$merge_oid"
  # Check the stored merge tree, not a repaired or unrelated working tree.
  python3 - "$merge_oid" "$VERSION" <<'PY'
import json
import re
import subprocess
import sys

commit, version = sys.argv[1:]
paths = subprocess.check_output(["git", "ls-tree", "-rz", "--name-only", commit, "--", "plugins/swarph/"]).split(b"\0")
manifests = [path.decode("utf-8") for path in paths
             if re.fullmatch(rb"plugins/swarph/\.[^/]*-plugin/plugin\.json", path)]
if not manifests:
    raise SystemExit("release: no swarph plugin manifests in merge commit")
for path in manifests:
    content = subprocess.check_output(["git", "show", f"{commit}:{path}"])
    if json.loads(content).get("version") != version:
        raise SystemExit(f"release: {path} version does not equal {version}; refusing tag")
PY
  git fetch origin "refs/tags/v${VERSION}:refs/tags/v${VERSION}" || true
  if existing=$(git rev-parse --verify --quiet "refs/tags/v${VERSION}^{commit}"); then
    if [ "$existing" = "$merge_oid" ]; then
      echo "tag v${VERSION} already points at merge commit ${merge_oid}; continuing"
      return 0
    fi
    echo "release: tag v${VERSION} points at ${existing}, not merge commit ${merge_oid}" >&2
    exit 1
  fi
  git -c user.email="${RELEASE_GIT_EMAIL:-release.sh@local}" \
      -c user.name="${RELEASE_GIT_NAME:-release.sh}" \
      tag -a "v${VERSION}" "$merge_oid" -m "swarph-cli ${VERSION}"
  git push origin "refs/tags/v${VERSION}"
}

wait_for_pypi() {
  local i
  for i in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20 21 22 23 24 25 26 27 28 29 30; do
    if curl -fsS "https://pypi.org/pypi/swarph-cli/json" | python3 -c 'import json,sys; raise SystemExit(0 if "'"$VERSION"'" in json.load(sys.stdin).get("releases", {}) else 1)'; then
      echo "PyPI is serving ${VERSION}"
      return 0
    fi
    echo "PyPI does not have ${VERSION} yet (try ${i}); retrying" >&2
    sleep "${RELEASE_PYPI_SLEEP:-20}"
  done
  echo "release: PyPI never served ${VERSION}" >&2
  exit 1
}

install_release() {
  local i pip_args
  # Lab Python is externally managed (PEP 668). RELEASE_PIP_ARGS replaces this default.
  if [ -n "${RELEASE_PIP_ARGS+x}" ]; then
    pip_args=$RELEASE_PIP_ARGS
  else
    pip_args="--no-cache-dir --user --break-system-packages"
  fi
  for i in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20 21 22 23 24 25 26 27 28 29 30; do
    # shellcheck disable=SC2086
    if pip install $pip_args "swarph-cli==${VERSION}"; then
      echo "installed swarph-cli==${VERSION}"
      return 0
    fi
    echo "pip install swarph-cli==${VERSION} failed (try ${i}); retrying" >&2
    sleep "${RELEASE_PIP_SLEEP:-20}"
  done
  echo "release: pip install swarph-cli==${VERSION} never succeeded" >&2
  exit 1
}

restart_importers() {
  local install_epoch="$1"
  local unit pid
  local helper="${RELEASE_HELPER:-/usr/local/sbin/swarph-release}"
  if [[ "$helper" != /* ]]; then
    echo "release: RELEASE_HELPER must be an absolute path" >&2
    return 2
  fi
  local units=()
  # bash 3.2 (macOS) has no mapfile. One name per line, one restart per name.
  if [ -n "${RELEASE_UNITS_FILE:-}" ]; then
    while IFS= read -r unit || [ -n "$unit" ]; do
      [ -n "$unit" ] || continue
      units+=("$unit")
    done < "$RELEASE_UNITS_FILE"
  else
    while IFS= read -r unit || [ -n "$unit" ]; do
      [ -n "$unit" ] || continue
      units+=("$unit")
    done < <(python3 "$LIB" discover)
  fi
  if [ "${#units[@]}" -eq 0 ]; then
    echo "release: no running swarph unit imports swarph_cli" >&2
    exit 1
  fi
  for unit in "${units[@]}"; do
    [ -n "$unit" ] || continue
    echo "restarting one unit: ${unit}"
    if [ -e "$helper" ] || [ -L "$helper" ]; then
      sudo -n "$helper" restart "$unit"
      sudo -n "$helper" verify "$unit" "$VERSION" "$install_epoch"
      continue
    fi
    sudo -n systemctl restart "$unit"
    pid=$(systemctl show -p MainPID --value "$unit")
    if [ -n "${RELEASE_VERIFY_CMD:-}" ]; then
      # shellcheck disable=SC2086
      $RELEASE_VERIFY_CMD "$unit"
    else
      sudo -n python3 "$LIB" verify --pid "$pid" --expected "$VERSION" --install-epoch "$install_epoch"
    fi
  done
}

open_release_pr() {
  local scratch plugin old_version
  scratch=$(mktemp -d)
  _RELEASE_SCRATCH="$scratch"
  trap 'rm -rf -- "${_RELEASE_SCRATCH:-}"' EXIT
  git clone --depth 1 "$REMOTE" "$scratch"
  old_version=$(sed -n 's/^version = "\([^"]*\)".*/\1/p' "$scratch/pyproject.toml")
  if [ -z "$old_version" ]; then
    echo "release: cannot read old version from pyproject.toml" >&2
    exit 1
  fi
  python3 "$LIB" bump --kind pyproject --version "$VERSION" "$scratch/pyproject.toml"
  python3 "$LIB" bump --kind init --version "$VERSION" "$scratch/src/swarph_cli/__init__.py"
  git -C "$scratch" -c user.email="${RELEASE_GIT_EMAIL:-release.sh@local}" -c user.name="${RELEASE_GIT_NAME:-release.sh}" checkout -b "release/${VERSION}"
  for plugin in "$scratch"/plugins/swarph/.*-plugin/plugin.json; do
    [ -f "$plugin" ] || continue
    python3 "$LIB" bump --kind plugin --version "$VERSION" "$plugin"
    git -C "$scratch" add -- "$plugin"
  done
  git -C "$scratch" add pyproject.toml src/swarph_cli/__init__.py
  check_old_version "$scratch" "$old_version"
  git -C "$scratch" -c user.email="${RELEASE_GIT_EMAIL:-release.sh@local}" -c user.name="${RELEASE_GIT_NAME:-release.sh}" commit -m "release: swarph-cli ${VERSION}" -m "Swarph-Card: #${CARD}
Swarph-Cell: ${CELL}"
  git -C "$scratch" push -u origin "release/${VERSION}"
  gh pr create --repo "$REPO" --base main --head "release/${VERSION}" \
    --title "card #${CARD}: release swarph-cli ${VERSION}" \
    --body "Release ${VERSION}. Opened by release.sh. Merge stays with release.sh --resume after a review is APPROVED at this head."
  echo "stopped after opening the release PR for ${VERSION}. Resume with: release.sh --resume ${VERSION}"
}

if [ "$RESTART_ONLY" -eq 1 ]; then
  install_epoch="${RELEASE_INSTALL_EPOCH:-$(python3 "$LIB" record-mtime --version "$VERSION")}"
  restart_importers "$install_epoch"
  exit 0
fi

if [ "$RESUME" -eq 1 ]; then
  meta=$(refuse_without_approval)
  read -r number head merge_oid <<< "$meta"
  if [ -n "$merge_oid" ]; then
    echo "approval present at head ${head}; resuming from verified merge ${merge_oid}"
    GIT_NO_REPLACE_OBJECTS=1 tag_merged_release "$number" "$merge_oid"
  else
    echo "approval present at head ${head}; merging as orchestrators-hue"
    merge_as_orchestrators_hue "$number" "$head"
    tag_merged_release "$number"
  fi
  wait_for_pypi
  install_release
  install_epoch="${RELEASE_INSTALL_EPOCH:-$(python3 "$LIB" record-mtime --version "$VERSION")}"
  restart_importers "$install_epoch"
  exit 0
fi

open_release_pr
