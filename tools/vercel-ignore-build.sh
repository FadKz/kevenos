#!/usr/bin/env bash
# Vercel "Ignored Build Step" (vercel.json ignoreCommand).
# Exit 0 = skip this deployment, non-zero = build it.
#
# Every preview build pushes a new image to the project's Vercel Container
# Registry, which has a hard image limit (see docs/VERCEL-DEMO.md). Previews
# are therefore skipped when no file that goes into the Vercel image changed.
# Production deployments always build, and any doubt means build.
set -u

if [ "${VERCEL_ENV:-}" != "preview" ]; then
  echo "Not a preview (VERCEL_ENV=${VERCEL_ENV:-unset}): building."
  exit 1
fi

# VERCEL_GIT_PREVIOUS_SHA is the last successful deployment of this branch, so
# the diff covers every commit since the preview that is currently live. Without
# it (first push of a branch, or the commit is outside the shallow checkout) we
# cannot tell what changed, so we build.
base="${VERCEL_GIT_PREVIOUS_SHA:-}"
if [ -z "$base" ] || ! git cat-file -e "${base}^{commit}" 2>/dev/null; then
  echo "No earlier successful deployment to compare with: building."
  exit 1
fi

if ! changed="$(git diff --name-only "$base" HEAD)"; then
  echo "Could not diff against $base: building."
  exit 1
fi

# Inputs of the Vercel image: every COPY source in Dockerfile.vercel, plus the
# files that define the build itself.
inputs="$(awk 'toupper($1) == "COPY" { for (i = 2; i < NF; i++) if ($i !~ /^--/) print $i }' Dockerfile.vercel)
Dockerfile.vercel
vercel.json
.dockerignore
tools/vercel-ignore-build.sh"

while IFS= read -r file; do
  [ -n "$file" ] || continue
  while IFS= read -r input; do
    input="${input%/}"
    [ -n "$input" ] || continue
    if [ "$input" = "." ] || [ "$file" = "$input" ] || [ "${file#"$input"/}" != "$file" ]; then
      echo "Image input changed since $base ($file): building."
      exit 1
    fi
  done <<< "$inputs"
done <<< "$changed"

echo "No Vercel image input changed since $base: skipping this preview."
exit 0
