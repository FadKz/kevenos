# Vercel demo deployment

The Vercel project is a public demonstration of the sanitized KevenOS package.
It runs the real application and branded UI from
`Dockerfile.vercel`, always starts in Rehearsal, and contains only bundled
synthetic content.

## Shared demo database

Vercel Containers are stateless and can scale to multiple instances. The
production demo therefore selects the Supabase backend and keeps event context,
sessions, synthetic rehearsal data and editable content in one shared database.
The app serializes first-start schema migration and seeding, and CI starts two
independent processes to prove that context, sessions and edits cross instances.
The container binds its protected startup listener before database migration;
`/healthz` waits for full readiness and returns a retryable 503 only if the
one-time bootstrap exceeds two minutes. Current schemas use a constant-time
validation path on later cold starts.

This remains a public synthetic demonstration. Do not enter attendee data or
use the role-named credentials for a real event. A persistent SQLite volume or a
dedicated PostgreSQL/Supabase project is supported for real deployments.

## Git deployment

- Git source: `https://github.com/FadKz/kevenos`
- Production URL: `https://kevenos-demo.vercel.app`
- Production branch: `main`
- Container target: `Dockerfile.vercel`
- Compute region: `dub1`, alongside the current demo database in `eu-west-1`.
  Change this setting if the database moves. Public static responses allow a
  short shared-cache lifetime; confirm cache hits on the deployed platform.
- Health route: `/healthz`
- Optional integrations: disabled

The Vercel project must define these encrypted environment variables for
Production and Preview. Values are held in the governed secret store and are
never committed:

- `KEVENOS_PASSWORD`
- `KEVENOS_GUEST_PASSWORD`
- `KEVENOS_VIEW_KEY`
- `KEVENOS_SESSION_SECRET`
- `KEVENOS_DB_BACKEND=supabase`
- `POSTGRES_URL` (injected by the Supabase Marketplace integration)
- `KEVENOS_DB_SCHEMA_PREFIX` (Production schema prefix)

`tools/vercel_entrypoint.py` validates all four values before writing anything,
projects them into mode-0600 files under `/tmp`, removes the values from the
application environment, adopts Vercel's assigned `$PORT`, and starts the app
in hosted Rehearsal mode.

Preview deployments require Vercel's full Git commit SHA and use a schema
prefix derived from it, overriding the configured prefix. This keeps Preview
state separate from Production and from other commits. Each commit creates its
own pair of schemas; an administrator must review and remove obsolete preview
schemas separately. A Preview without a commit SHA fails before startup.

The synthetic demo passwords are deliberately simple and equal to the selected
role: `admin`, `organizer`, `scoring`, `registration`, `judge`, `participant`
and `guest`. This behavior requires `KEVENOS_DEMO_ROLE_PASSWORDS=1`, which the
Vercel entrypoint sets; normal deployments retain the stronger password rules.

## Preview builds and registry capacity

Every Preview build pushes a new image to the project's Vercel Container
Registry, which refuses pushes once it holds its maximum number of images.
When that happens, every Preview fails a few seconds in with
`denied: repository has reached the maximum allowed number of images`, even
though the image itself builds.

To slow this down, `vercel.json` sets `ignoreCommand` to
`tools/vercel-ignore-build.sh`. It skips a Preview only when no file that goes
into the Vercel image (the `COPY` sources of `Dockerfile.vercel`, plus
`Dockerfile.vercel`, `vercel.json`, `.dockerignore` and the script itself)
changed since the branch's last successful deployment
(`VERCEL_GIT_PREVIOUS_SHA`). Changes limited to tests, CI, the website, the
changelog or root documentation are skipped. Production always builds, and so
does any Preview the script cannot compare, such as a branch's first push.
The branch's previous Preview stays live when a build is skipped.

The registry has no automatic retention. When it fills anyway, delete old
preview-only images from the registry, keeping the current production image,
its rollback images and the latest Preview of each open branch, then redeploy
the failed Previews. Deleting an image makes that old Preview unavailable.

## Verify

1. Confirm the Vercel deployment was built from the expected `main` commit.
2. Request `/healthz` and require HTTP 200 with `{"ok": true}`.
3. Confirm the sign-in page carries KevenOS branding.
4. Sign in as Guest and confirm the event overview uses synthetic content.
5. Sign in as Admin, confirm the Rehearsal pill, and exercise profile switching.
6. Confirm a new branch creates a Preview deployment through the GitHub
   integration.

## Rollback

Use Vercel's deployment history to promote the preceding healthy deployment.
The shared database is retained during an application rollback. Use the
Supabase backup/recovery controls for database recovery; never point an older
application at a newer schema without verifying compatibility. If the Git
source is faulty, revert the offending merge on GitHub and let `main` produce a
replacement production deployment.
