# Packaging Data

`package.sh` creates `dist/dynamic_desired_retention.ankiaddon`.

The script reads the add-on source files from the repository root and writes a
fresh package archive. If an older archive exists at the same path, it is
deleted before the new archive is created.

After creating the archive, the script runs `scripts/validate_ankiaddon.py`.
Validation reads the archive, checks that required runtime files such as
`dynamic_desired_retention/api.py` are present, and rejects cache/build files
that should not ship.

The generated archive is ignored by git because it is build output.

After verification and packaging, run `./copy_to_anki.sh` to synchronize the
source runtime files into the local installed add-on at
`~/Library/Application Support/Anki2/addons21/160848019`. The script stages only
package files, removes stale runtime files, and preserves Anki's `meta.json`
and `user_files/`. Fully quit and reopen Anki to load the updated modules.

Before publishing an update, run the test suite's previous-release persisted
configuration regression case. Add-on updates preserve `meta.json`, so new
code must continue to load missing newer keys with safe defaults. Optional Anki
integration points must also remain guarded so the update can run on the Anki
build supported by the previous release.
