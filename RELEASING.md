# Releasing

Docker images are published only for **published GitHub Releases** and for
**dev builds**. Pushing to `main` no longer publishes an image.

## Image tags

| Trigger | Published tags |
| --- | --- |
| GitHub Release `v1.3.0` (stable) | `1.3.0`, `1.3`, `latest` |
| GitHub Release `v1.3.0-rc.1` (prerelease) | `1.3.0-rc.1` (does not move `latest`) |
| Push to `dev` | `dev`, `sha-<short-commit>` |
| Manual workflow run | `dev`, `sha-<short-commit>` |
| Tag pushed without a GitHub Release | nothing |

`latest` moves to each stable release you publish. `dev` is a rolling tag that
is overwritten on every `dev` build; use the `sha-…` tag if you need to pin one
specific dev build.

> Existing `v1.0.0` through `v1.2.0` are git tags only; this fork has no GitHub
> Releases yet. Once the workflow change is merged, `v1.3.0` is the natural
> next release because `main` contains new features since `v1.2.0`.

## Versioning

Tags must be valid semver with a `v` prefix: `vMAJOR.MINOR.PATCH`
(optionally `vMAJOR.MINOR.PATCH-rc.1` for a prerelease).

- **Patch** (`v1.2.3` → `v1.2.4`): bug fixes and small internal changes.
- **Minor** (`v1.2.3` → `v1.3.0`): new features, backwards compatible.
- **Major** (`v1.2.3` → `v2.0.0`): breaking changes, such as a required config
  or storage migration.
- **Prerelease** (`v1.3.0-rc.1`): test a release candidate without moving
  `latest`.

## Before your first release

The workflow file must already be in the commit you tag. Merge the release
workflow change to `main` first; otherwise the release runs the old workflow
and no image is built.

Start from a green `main` (CI runs on every push and pull request).

## Cutting a release

### Option A: GitHub UI

1. Open <https://github.com/vember31/vaultrequestrr/releases>.
2. Click **Draft a new release**.
3. Click **Choose a tag**, type `v1.3.0`, then choose
   **Create new tag on publish** and make sure the target is `main`.
4. Set the title to `v1.3.0` (or leave it blank).
5. Click **Generate release notes** (or write your own).
6. Leave **Set as a pre-release** unchecked for a stable release.
7. Click **Publish release**.

That is the trigger. A *draft* release does nothing until you publish it.

### Option B: `gh` CLI

```bash
gh release create v1.3.0 \
  -R vember31/vaultrequestrr \
  --target main \
  --title "v1.3.0" \
  --generate-notes \
  --notes-start-tag v1.2.0
```

`-R vember31/vaultrequestrr` matters here: this clone has both `origin` (the
fork) and `upstream` (the original project) configured, and `gh` may otherwise
pick upstream. Run `gh repo set-default vember31/vaultrequestrr` once if you
would rather not pass `-R` every time. With `--target main`, `gh` creates the
tag for you if it does not exist yet.

If you prefer to create and push the annotated tag yourself first:

```bash
git checkout main
git pull
git tag -a v1.3.0 -m "v1.3.0"
git push origin v1.3.0
gh release create v1.3.0 -R vember31/vaultrequestrr --title v1.3.0 --generate-notes
```

### After publishing

1. Open <https://github.com/vember31/vaultrequestrr/actions> and watch the
   **Build and publish Docker image** run. The multi-arch build takes a few
   minutes.
2. Check the tags on the package page:
   <https://github.com/vember31/vaultrequestrr/pkgs/container/vaultrequestrr>.
   A stable `v1.3.0` release publishes `1.3.0`, `1.3`, and `latest`.
3. Pull it:

   ```bash
   docker pull ghcr.io/vember31/vaultrequestrr:1.3.0
   ```

   GHCR packages are private by default. Log in with a GitHub token that has
   `read:packages`, or make the package public in its package settings.

## Release candidates

Check **Set as a pre-release** in the UI (or pass `--prerelease` to `gh`):

```bash
gh release create v1.3.0-rc.1 \
  -R vember31/vaultrequestrr \
  --target main \
  --title "v1.3.0-rc.1" \
  --prerelease \
  --generate-notes \
  --notes-start-tag v1.2.0
```

This publishes `ghcr.io/vember31/vaultrequestrr:1.3.0-rc.1` and leaves
`:latest` on the previous stable release.

## Testing dev builds

Push to the `dev` branch (or run the **Build and publish Docker image**
workflow manually from the Actions tab):

```bash
git checkout dev
git merge main
git push origin dev
```

Then deploy `ghcr.io/vember31/vaultrequestrr:dev`. A manual run can be started
from any branch and also publishes `dev` plus the commit's `sha-…` tag.

## If you don't want automatic dev builds

Remove these lines from `.github/workflows/docker-publish.yml`:

```yaml
  push:
    branches: [dev]
```

Manual runs (`workflow_dispatch`) will still publish `:dev`.
