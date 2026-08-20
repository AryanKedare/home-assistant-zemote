# Releasing Zemote

Use this checklist when publishing a new public version.

## Before release

1. Confirm the integration has been tested on the intended Home Assistant version.
2. Run:

   ```bash
   python -m compileall -q .
   python -m json.tool custom_components/zemote/manifest.json >/dev/null
   python -m json.tool hacs.json >/dev/null
   ```

3. Update `custom_components/zemote/manifest.json` with the release version.
4. Add the release notes to `CHANGELOG.md`.

## Publishing

1. Merge or move the tested release history onto `ha-zemote`.
2. Confirm `ha-zemote` contains the exact tested tree.
3. Create a GitHub Release named and tagged `v<version>` (for example `v1.7.0`) from the final `ha-zemote` commit.
4. Use the matching `CHANGELOG.md` section as the release notes.
5. Install/update through HACS once more and verify Home Assistant can load the released version.

## History policy

Keep commits focused on logical changes instead of committing every small iteration or version bump separately. Prefer one commit for each feature or fix.
