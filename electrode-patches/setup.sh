#!/bin/bash
# Apply the conext patches to the Electrode submodule.
#
# Usage:
#   ./setup.sh
#
# The patches live here, in the main repository, rather than as commits on the
# Electrode fork: the submodule stays pinned where it is, and this puts the
# changes on a local `conext` branch inside it. They are only guaranteed to
# apply on the pinned commit.
set -euo pipefail

ELECTRODE_SHA=fc06f9397a4b8c3e5619f2cf9d395bf86cf6b206

HERE=$(cd "$(dirname "$0")" && pwd)
REPO=$(dirname "$HERE")
SRC=$REPO/electrode

if [ ! -e "$SRC/.git" ]; then
	echo ">> Initialising the electrode submodule"
	git -C "$REPO" submodule update --init electrode
fi

cd "$SRC"

got=$(git rev-parse HEAD)
if [ "$got" != "$ELECTRODE_SHA" ]; then
	echo "!! $SRC is at $got, expected $ELECTRODE_SHA" >&2
	echo "!! The patches are only guaranteed to apply on that commit." >&2
	echo "!! (git -C $SRC switch --detach $ELECTRODE_SHA to start over)" >&2
	exit 1
fi
if [ -n "$(git status --porcelain --untracked-files=no)" ]; then
	echo "!! $SRC has uncommitted changes; refusing to apply on top of them" >&2
	exit 1
fi

# The submodule is checked out detached; work on a branch instead.
if git show-ref --verify --quiet refs/heads/conext; then
	echo "!! $SRC already has a conext branch; delete it to apply again" >&2
	exit 1
fi
git switch -c conext

echo ">> Applying $(ls "$HERE"/patches/*.patch | wc -l) patch(es)"
git am "$HERE"/patches/*.patch

echo
echo ">> Done. Electrode is on branch conext; see electrode/XDP_CLONE.md,"
echo "   'Status of the numbers below' and 'Running it'."
