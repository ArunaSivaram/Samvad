#!/usr/bin/env bash
#
# scripts/deploy_hf.sh
#
# Push the current state of main as a single-commit orphan branch to the
# Hugging Face Space. HF rejects binary files anywhere in history, so we
# deliberately never share history between main (which has the full dev
# trail) and hf/main (which is always a clean one-commit snapshot of
# whatever's deployable right now).
#
# Usage:
#   ./scripts/deploy_hf.sh
#
# What it does:
#   1. Sanity checks (on main, clean tree, hf remote exists)
#   2. Deletes local hf-deploy branch if it exists (fresh start each time)
#   3. Creates a new orphan branch hf-deploy from current main's working tree
#   4. Commits (one commit, no history, no binaries from the past)
#   5. Force-pushes hf-deploy:main to hf
#   6. Switches back to main
#   7. Prints the Space URLs for build monitoring and testing
#
# Why force-push:
#   Each deploy replaces the single-commit snapshot on hf/main. There is
#   nothing to preserve on HF's side — the deployable state lives on main,
#   and HF is a one-way target. Force-pushing is the normal mode here.
#
# Preconditions you set up once:
#   - git remote add hf https://huggingface.co/spaces/<user>/<space>
#   - HF access token with "Write" scope: https://huggingface.co/settings/tokens
#   - ANTHROPIC_API_KEY set as a Secret in your Space's Settings

set -euo pipefail

cd "$(git rev-parse --show-toplevel)"

# ----- 1. Sanity checks ------------------------------------------------------
current=$(git branch --show-current)
if [ "$current" != "main" ]; then
    echo "❌ Not on main (currently: $current). Switch first:"
    echo "     git checkout main"
    exit 1
fi

if ! git diff-index --quiet HEAD --; then
    echo "❌ Working tree has uncommitted changes. Commit or stash first:"
    git status --short
    exit 1
fi

if ! git remote get-url hf >/dev/null 2>&1; then
    echo "❌ No 'hf' remote configured. Add it:"
    echo "     git remote add hf https://huggingface.co/spaces/<user>/<space>"
    exit 1
fi

echo "✓ On main, clean working tree, hf remote OK."
echo ""

# ----- 2. Reset the hf-deploy orphan branch ----------------------------------
echo "→ Resetting hf-deploy branch (orphan, no shared history with main)"
git branch -D hf-deploy 2>/dev/null || true
git checkout --orphan hf-deploy >/dev/null

# ----- 3. Commit the current working tree as a snapshot ----------------------
TS=$(date -u +'%Y-%m-%d %H:%M UTC')
git commit --quiet -m "Deploy $TS"
echo "✓ Snapshot committed ($TS)"

# ----- 4. Force-push to HF ---------------------------------------------------
echo ""
echo "→ Pushing hf-deploy to hf/main (force; expected for a snapshot branch)"
if ! git push hf hf-deploy:main --force; then
    echo ""
    echo "❌ Push to HF failed. Common causes:"
    echo "   - Access token expired or wrong scope (needs 'Write')"
    echo "   - HF validation rejected the YAML frontmatter in README.md"
    echo "     (check: title, colorFrom must be red/yellow/green/blue/indigo/purple/pink/gray)"
    echo "   - Binary files slipped into the commit (gita.faiss or similar)"
    echo ""
    echo "Switching back to main; hf-deploy branch left in place for inspection."
    git checkout main >/dev/null
    exit 1
fi

# ----- 5. Return to main -----------------------------------------------------
git checkout main >/dev/null 2>&1
echo ""
echo "✓ Back on main. Working tree clean."

# ----- 6. Print URLs ---------------------------------------------------------
HF_URL=$(git remote get-url hf | sed 's|\.git$||' | sed 's|https://huggingface.co/spaces/||')
SPACE_HOST=$(echo "$HF_URL" | tr '/' '-')

echo ""
echo "─────────────────────────────────────────────────────────────"
echo "  Deploy triggered. HF Spaces is building the Docker image."
echo ""
echo "  Watch the build:   https://huggingface.co/spaces/$HF_URL"
echo "                     → click the 'Logs' tab"
echo ""
echo "  First build is ~5–8 min (pytorch + MiniLM pre-download)."
echo "  Later builds are faster due to layer caching."
echo ""
echo "  Test when ready:   https://$SPACE_HOST.hf.space/docs"
echo "─────────────────────────────────────────────────────────────"
