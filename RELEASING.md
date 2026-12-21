# Releases

For the pending User release, see [I8.2.1](docs/i8-release-sync.md).

The overall repository and pipeline architecture is documented in
`ARCHITECTURE.md`.

The API, admin application, and customer application use independent Semantic
Versioning. The root repository records the exact combination deployed to
production in `release.env` and gives that combination a CalVer deployment ID.

## Versioning rules

- Increment `MAJOR` for incompatible API or behavior changes.
- Increment `MINOR` for backward-compatible features.
- Increment `PATCH` for backward-compatible fixes.
- Change only the services included in a release. A customer-application-only
  release leaves the API and admin versions and commits unchanged.
- Component tags are immutable. GHCR uses a build key covering revision, version,
  frontend build URL and platform. The bundle records the resolved digest.
- Use Conventional Commit prefixes (`feat:`, `fix:`, `refactor:`, `docs:`,
  `chore:`, `ci:`, `ops:`) so Release Please can calculate and document the next
  version.

Each component keeps its own `CHANGELOG.md`. The root `CHANGELOG.md` describes
deployment and infrastructure changes.

## Preparing a component release

For every changed component:

1. Use Conventional Commit messages for all changes.
2. Push the changes and wait for the component CI to pass.
3. Review the release PR created or updated by Release Please. It changes
   `package.json`, `package-lock.json`, `.release-please-manifest.json`, and
   `CHANGELOG.md`.
4. Approve the release PR workflow when GitHub requires maintainer approval and
   wait for all checks to pass.
5. Merge the release PR. Release Please creates the matching `v<version>` tag
   and GitHub Release.

Do not manually edit the version or create a tag for a normal component release.
Do not release unchanged components.

## Preparing the deployment manifest

Update `release.env` with:

- a new `RELEASE_VERSION` in `YYYY.MM.DD.N` format;
- the SemVer and full commit SHA for each component;
- the root `INFRA_VERSION` from `VERSION`.

Stage the three gitlinks before running `./validate-release.sh`. A candidate
may contain unreleased commits on a development branch. A root release tag
requires each gitlink to be the corresponding component release tag. Never
retarget an existing tag. The current user changes need a Release Please
release before packaging for production.

For local source builds use only a fresh test project and local API URLs.

```sh
docker compose --env-file tests/local.env --env-file release.env -p "monino-dev-$$" \
  -f docker-compose.yml -f docker-compose.dev.yml -f docker-compose.verify.yml build api admin user
```

For a trusted release, validate and merge the exact combination on main,
then protect and tag the root as `v<INFRA_VERSION>`. The root CI validates
without publishing by default. Publication requires a manual run on a
protected version tag, the publish checkbox, repository variable
`MONINO_PUBLISH=true`, and the ghcr-release environment. Configure mandatory
reviewers there. No installation or VPS credentials belong to that workflow.

Record the archive and manifest checksums from the trusted job independently.
Use the same manifest SHA-256 for verify and deploy. Keep current and previous
artifacts and their images. See [operations](DEPLOYMENT.md) and
[local acceptance](docs/i2-release.md).
