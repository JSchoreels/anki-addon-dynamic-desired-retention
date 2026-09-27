#!/usr/bin/env bash
set -euo pipefail

source_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
target_dir="${HOME}/Library/Application Support/Anki2/addons21/160848019"
stage_dir="$(mktemp -d)"
trap 'rm -rf "${stage_dir}"' EXIT

# Stage only the files that belong to the add-on package.
for runtime_file in __init__.py manifest.json config.json config.schema.json \
  config.md README.md docs dynamic_desired_retention; do
  rsync -a --exclude '__pycache__/' --exclude '*.pyc' \
    "${source_dir}/${runtime_file}" "${stage_dir}/"
done

mkdir -p "${target_dir}"
rsync -a --delete --exclude '/meta.json' --exclude '/user_files/' \
  "${stage_dir}/" "${target_dir}/"

echo "Synchronized ${target_dir}"
echo "Fully quit and reopen Anki to load the updated Python modules."
