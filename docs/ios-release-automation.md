# Production iOS review handoff

One app per Frappe site. Install Flutter Utils on the app's production site and
migrate. The scheduler, Redis and background workers must be running. No app
subclass, new mobile API, or GitHub runner waiting for Xcode Cloud is required.

## Onboard an app

1. In the mobile checkout, install the managed workflow and Python client:
   `python3 /path/to/flutter_utils/release-automation/install.py /path/to/mobile-app`.
   Commit the three files; the workflow must exist on GitHub's default branch and
   on the release ref. Re-run the installer when upgrading; `--update` replaces
   those files. The workflow is self-contained, including for private repos.
2. In Xcode Cloud, restrict the production workflow to the exact release branch,
   lock editing, configure an iOS Archive with **TestFlight and App Store** eligibility
   and distribute to the intended tester group. Use a single iOS archive per run.
   Development and internal-only builds are not candidates.
3. In **iOS Release Settings** (System Manager), enter the logical app ID already
   in Flutter Utils Settings, numeric Apple app ID, Cloud workflow and tester group
   IDs, `owner/repo`, production branch, and the required two-letter storefronts
   (e.g. `US,IN`). Store a team API issuer/key ID and read-capable Apple key, a
   repository-scoped GitHub token with **Actions: write**, and three independent
   random credentials: Cloud endpoint token, Apple webhook signing secret, and
   GitHub callback token. Use literal `\n` for line breaks in the Password field
   for the Apple `.p8`. Enable the handoff after completing setup. Leave **Publish
   verified store version** off during rehearsal.
4. Configure both Apple webhooks against the site's public HTTPS origin.
   All paths below start with `/api/method/flutter_utils.api.ios_release.`:

   | Provider | Method suffix | Authentication |
   |---|---|---|
   | App → Xcode Cloud → Settings → Webhooks | `cloud_completed?key=<URL-safe-token>` | Private payload URL; redact query strings in ingress/access logs. Worker also verifies the run with Apple. |
   | App Store Connect app webhook, event `APP_STORE_VERSION_APP_VERSION_STATE_UPDATED` | `version_changed` | Apple signs the raw request using the configured signing secret. |
   | GitHub workflow receipt | `submission_result` | `X-Release-Token` with the separate callback secret. |

5. Configure the mobile repository's GitHub **production environment**, restricted
   to the protected production branch. Set variables `ASC_APP_ID`, `ASC_ISSUER_ID`,
   `ASC_KEY_ID`, `CLOUD_WORKFLOW_ID`, `BETA_GROUP_ID`, `IOS_RELEASE_BRANCH`, and
   `RELEASE_CALLBACK` (full HTTPS URL ending in `.submission_result`).
   Set secrets `ASC_PRIVATE_KEY` (team key authorized to manage App Review for
   this app) and `CALLBACK_TOKEN`. No Frappe administrator credential is needed.
   Leave `IOS_AUTO_SUBMIT` unset or `false`.
6. For each update, commit approved `release-notes/ios/<marketing-version>/<Apple-locale>.txt`
   files at the promoted commit for every configured App Store localization.
   For the first public version only, set `IOS_FIRST_RELEASE_VERSION` to its exact
   marketing version. Set up required listing, privacy, review and compliance
   details in Apple before submission.

## What runs

- The Cloud handler records the run once, acknowledges Apple and enqueues after
  commit. The worker verifies workflow, branch, commit and the run's own build.
  It waits for processing and membership in the configured TestFlight group
  before dispatching `ios-submit.yml`. It never selects the most recent build.
- GitHub checks the dispatch SHA against the production ref and independently
  verifies the build. Draft mode **does change the App Store Connect draft**:
  it creates/reuses a version, attaches the build and writes localized notes.
  Review it there. New versions default to manual public release.
- To enable review submission on production promotion, explicitly set
  `IOS_AUTO_SUBMIT=true`. To submit a rehearsed draft, rerun the workflow for
  the same run and unchanged production SHA. The authenticated receipt stores
  the version ID in the release record. GitHub stops; it never waits for review.
- Apple state notifications record verified status, including approval. When
  ready, manually release in Apple. Enable **Publish verified store version** to
  advance `ios_current_version` and `ios_released_on` only after the *submitted*
  version appears in **every configured public storefront**. This requires an
  enabled, matching Flutter Utils policy. No minimum version, force-update,
  maintenance, Android setting or app-store release action is changed.

## Recovery and verification

Inspect **iOS Release Event** in Desk. Cloud records track `Pending → Dispatched
→ Draft/Submitted`; Store records track the verified Apple state in Result.
`Dispatched` alone is not proof of submission. Check GitHub run history if a
receipt is missing. Retry the same GitHub job after correcting notes, metadata
or credentials. An existing different build or unrelated pending review needs
operator resolution. Do not select an arbitrary replacement build.

The five-minute scheduler retries pending backend work with bounded backoff.
Provider configuration errors and exhausted retries end in `Failed`. A repeated
provider event cannot reopen completed work. After correcting a failed event,
POST `flutter_utils.api.ios_release.retry_event` with `event` set to its record
name, authenticated as a System Manager. This also reconciles a recorded Store
event after enabling version sync. Re-deliver a missed Apple event from
Apple's delivery history. A newer release is never overwritten by an older one.

Onboard a second site with different IDs to verify isolation. Before enabling
live submission check the Cloud run, commit, TestFlight group, draft build and
all localizations against Apple's UI. Verify a later signed availability event
against the public store before enabling policy sync.
