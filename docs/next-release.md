# Unreleased: Stellaris 4.6 support

The Advisor and Chronicle receive partial, version-gated rules for Stellaris 4.5.3,
4.6, 4.6.1 and 4.6.2. Version 1.3.0 gives 4.6 saves no mechanics at all. Sources and
limits are in the [4.6 audit](../patches/audits/4.6.2.md).

Draft highlight for `electron/release-notes.md`, to add when the release is prepared:

- Get advice based on the Stellaris 4.6 patch notes, up to 4.6.2, including Ideologies,
  Galactic Halls and the new Surplus policy.

Before the release:

- [ ] Load a real 4.6 save and check the briefing, Advisor and Chronicle. No 4.6 save
  was available when these rules were written.
- [ ] Confirm the name a 4.6 save records for the Willpower expansion.
- [ ] Regenerate `identity_catalog.json` and `technology_catalog.json` from a 4.6.2
  install. Until then, new civics, origins and technologies can appear by their save IDs
  where the player's own game files are not available.

# Stable 1.3.0 candidate

This candidate builds on 1.2.0 and includes the unpublished 1.3 beta work.
The [release notes](../electron/release-notes.md) supply the five highlights
shown on GitHub and in the app. The separate Markdown link opens the
[illustrated walkthrough](https://galacticfilingcabinet.com/changelog/stellaris-companion-1-3-0).

- Players can connect a provider during setup, get a campaign briefing and see
  reserve estimates alongside relevant answers.
- Ask Advisor opens from the tray or an optional shortcut. The compact window
  shares drafts with full chat. Interrupted replies can be retried.
- Chronicle supports questions about dated events, preserves protected text as
  chapters advance and shows a local preview before sharing.
- Switching to a provider that supports automatic Chronicle updates offers to
  resume a provider-imposed pause. Players who chose Manual keep that setting.

The Steam overlay and pairing trials remain standalone experiments.

## Illustrated release notes

Deploy the site change first. Until the stable release sync runs, the article
is an unlisted preview and downloads still point to the published version.
Verify the article URL before pushing a release tag.

1.2.0 shows plain highlights. After installation, 1.3.0 uses the existing
Transmissions feed for a one-time introduction and keeps the link in Config
under Software Updates. For future illustrated releases, append a standalone
Markdown link to the canonical version page after the bullets. Both Config
and the update dialog build their destinations from the version. Releases
without that link use the corresponding GitHub release.

## Local release validation

The 1.3.0 Linux AppImage and update metadata were checked locally. The packaged
app opened the announcement once across launches and retained the Config link.
The site was built against current data and an isolated simulated release sync.

Checks on the preceding beta candidate included the following.

- Python lint and formatting passed. The Python suite passed 1,288 tests with 31
  skips. Rust formatting, Clippy, 43 tests and the release build passed.
- Electron passed 248 unit tests, 10 localization checks and the production build.
  The visible Linux desktop run passed 184 tests. Separate runs passed the
  hidden-window, native focus and packaged Advisor tests.
- The Linux x64 AppImage contains the beta channel configuration. Its file size,
  SHA-512 digest and release notes match the beta update feed. The extracted app
  completed setup, a synthetic briefing, compact chat and restart. The MCPB
  archive passed integrity and version checks.

## Before publication

Run the four-platform candidate build without publishing and review Windows and
macOS results. Check focus with the game running and provider changes with live
accounts. For publication, tag the reviewed commit on main as `v1.3.0`.
Verify the stable GitHub release, installer checksums and the stable and beta
feeds. Confirm the site sync adds the article to the changelog and shows
the published release date and downloads.

## Earlier release records

# Stable 1.2.0 candidate

Promote 1.2.0-beta.4 to stable, with three fixes from the pre-release reviews, so stable
users on 1.1.3 receive all four 1.2 betas at once (#142 to #165) plus:

- #167: a donated save is refused unless every entry of its player list has a name
  that is replaced, and every entry counts toward the multiplayer warning; a save that
  changed since the dialog listed it, or a link to a save elsewhere, is refused; a
  donation interrupted by closing the app is offered for retry.
- #168: a backend restart after a settings change or a failed update quit that fails
  before the backend is ready is retried by crash recovery, which had skipped it.
- #169: the streamed ChatGPT request no longer reads proxies from the environment. With
  `HTTP_PROXY`, `ALL_PROXY` or a Windows system proxy set, the request to the local
  bridge, with its token, went to the proxy and the Advisor failed; 1.1.3's
  non-streaming request already ignored them. The German shortcut hints name keys the
  shortcut field accepts (`Ctrl+Shift+S`, not `Strg+Umschalt+S`).

The rest is the beta.4 code with the version and the release notes changed. Each 1.2 beta was downloaded 9 to 17 times against about 590 for 1.1.3,
so the maintainer chose to ship without a longer beta period and to rely on the checks
below instead.

The release notes merge the four betas' notes into five lines, the most the update
dialog shows. The beta.3 line about the second-monitor controls and the betas' thanks
lines are not carried over. The maintainer approved them on 2026-12-11; the review
below then changed two lines to match what the app does (unmet empires are kept from
the Advisor, not guaranteed unnamed in its replies; an update that cannot install
leaves the app running, which is not a rollback of a bad install), and the maintainer
approved the changed lines.

Stable users who have three recorded saves in a campaign see the one-time donation card.
The donation service limits registrations per address and per day, and turning
`SAVE_DONATIONS_ENABLED` off in the feedback worker hides donations in the app without a
new release.

## Review

Two independent reviews of `v1.1.3..release/1.2.0` were requested. The first found the
donation and restart problems fixed in #167 and #168, and two release-note lines that
claimed too much; the second found the proxy and German problems fixed in #169.

Not fixed in this release; none loses data or blocks ordinary use:

- After Stop on a streamed Gemini reply, the worker can keep the conversation locked
  until Gemini finishes, because the SDK's generator cannot be closed while it waits
  for a chunk, so a follow-up question in the same conversation waits.
- If an update's quit starts and then fails, the recovered app restarts the backend
  and the Discord relay but not the tray, the global shortcut, the ChatGPT bridge or
  announcement polling, and a later quit skips its cleanup.
- Streamed replies record no cached-token count, and streamed ChatGPT replies no
  usage, so the reply footer lacks them.
- The desktop applies no overall or idle timeout to a streamed reply, and the
  non-streaming fallback for a custom server that rejects streaming ignores Stop.
- A streamed DeepSeek reply is not retried once on overload, as a non-streamed one is,
  and an error an OpenAI-compatible service sends inside the stream is reported as a
  generic failure.
- A backend that cannot be started at all (for example, blocked by antivirus) is
  waited on for the full health-check timeout.
- A few strings are not localized: the custom provider's name in onboarding, the
  `/m` rate suffix in Campaign Insights, and the history-upgrade failure dialog.

## Release validation

- The local save check passes. Every save the check reads also prepares as a donation
  with the stricter player-list rule.
- Upgrade from 1.1.3, on Linux with the published AppImages: 1.1.3 recorded synthetic
  play from real saves into a fresh profile, then the 1.2.0-beta.4 app, the same code
  as this release before #167 and #168, opened that profile. The campaign history went
  from schema 12 to 15 with every session, snapshot and event kept, SQLite's integrity
  check passed, the next saves were recorded with no errors, and the settings were kept.
  The first reviewer separately opened a database written by the v1.1.3 code with the
  release code and found its records kept.

- On `2ec043d`, every pull-request check passed, including the Linux and Windows
  desktop journeys, and the four-platform candidate build (run 48733514000) passed.
  Later commits change only this record.

The stable tag `v1.2.0` points to `d039f93` (#166).

## Earlier release records

# Beta 1.2.0-beta.4 candidate

The fourth 1.2 beta. Stable remains 1.1.3. It ships one pull request:

- #164: players can donate saves to the maintainer's private test collection, from
  Settings, the report dialog, or a one-time card shown once a campaign has three
  recorded saves. The backend writes a copy of each chosen save with player names
  replaced, and only that copy is uploaded. Donations are anonymous and have no delete
  control. See [save-donations.md](save-donations.md).

## Feedback service

The donation routes (gitmaan/stellaris-companion-site#15, `164d779`) went live before
this beta. Migration 0004 was applied to the production database, then the worker was
deployed (version `2dcdba10`) and its live checks passed. A synthetic donation was
registered and uploaded, a second registration of the same file was answered as a
duplicate, and the synthetic donation was then deleted from the database and storage.

## Review

#164 merged after its required checks passed, but its Linux desktop journeys, which are
not a required check, had failed: the new one-time invitation card appeared in test
profiles whose campaign has three saves. As an `<aside>` it made the Chronicle
journeys' navigation lookup ambiguous, and it covered controls other journeys click.
Fixed on this branch: the card is a plain group, its dismissal is kept in the app's
settings, and test profiles never show it unless a journey asks for it
(`E2E_DONATION_PROMPT=1`). A new journey covers the card and its dismissal.

## Release validation

On #164's branch, which differs from this one only in the version, notes and the
card fix above:

- 1237 Python tests pass (31 skipped), 210 desktop unit tests pass, the renderer
  typechecks and every locale is complete.
- The new donation journey (`e2e/save-donations.spec.js`) and the report-save journey
  pass locally; the full Linux and Windows journeys passed in CI.

- On this branch, the donation journeys and the Chronicle, continuity and campaign
  history journeys that failed in CI pass locally; 211 desktop unit tests pass.
- In CI on `65ad956`, every check passed, including the Linux desktop journeys.
- The four-platform candidate build of `65ad956` (run 48711915206) passed. Later
  commits change only this record.
- The maintainer approved the release notes.

## Publication

`v1.2.0-beta.4` was pushed on `e3d7f47` (main at #165), and the publishing workflow
(run 48716530759) passed on all four platforms at the first attempt.

- The release is published as a prerelease; 1.1.3 remains the latest stable.
- The three `beta*.yml` feeds say 1.2.0-beta.4, and the size of every payload they name
  matches the published asset. The Linux AppImage's SHA-512 matches its feed; the other
  installers' checksums were not rechecked.

## Earlier release records

# Beta 1.2.0-beta.3 candidate

The third 1.2 beta. Stable remains 1.1.3. It ships six pull requests from one review
pass, merged in this order:

- #157: the Rust parser's streaming output, `contains_kv` and buffers are hardened. A
  snapshot whose event recording failed is marked (`events_pending`, schema v14) and its
  events are recorded on a later ingest, with bounded retries. Chronicle chapters stay
  inside the live timeline, and the game-phase, chokepoint and wheel-packaging readings
  are more faithful.
- #158: the app restarts the backend after an unexpected exit, with backoff and a cap on
  crash loops, and the status bar can restart it by hand. Electron, Discord relay and provider
  timeouts are aligned with the backend's `BACKEND_TIMEOUT` envelope, DeepSeek overload
  backs off, campaign operations survive a save switch, and Chronicle publishing has
  concurrency and response-size limits.
- #159: the Advisor's system prompt and EMPIRE STATE prefix stay byte-identical across
  questions, so providers can cache them; per-question game knowledge moves after the
  briefing. The strategic briefing gains budget, subjects, market and espionage data with
  stricter spoiler filtering, and `/api/health` reports cached tokens, the routed model
  and live-status quick prompts.
- #160: Advisor replies stream over `/api/chat/stream` for Gemini, OpenAI-compatible
  providers and the ChatGPT bridge. Stop cancels at once; a stopped or incomplete reply is
  not saved to the conversation.
- #161: the Campaign Brief (a "since you last played" catch-up and telemetry charts), the
  recorded events behind each Chronicle chapter, and Markdown export. Five telemetry
  columns on snapshots and a restart checkpoint on sessions are added as schema v15.
- #162: always-on-top, an optional global show/hide shortcut, in-app shortcuts
  (Ctrl/Cmd+1-3, Ctrl/Cmd+N), public Discord `/ask` replies that are not saved to chat
  history, per-request relay deadlines, relay recovery after sleep, and a clearer
  onboarding path for prose-only models when no save folder or campaign is active.

## Review

Each PR passed CI on its own branch before merging. Fixed on the branches:

- #158: three Electron tests waited on mocks that only an unref'd timer could settle;
  on Node 22, which CI uses, the test file exited early and cancelled 19 tests. The mocks
  now hold a handle as a real socket would. Test-only.
- #161: the Campaign Brief button crowded the chat toolbar in narrow windows (800x600 at
  140% scale), so "Manage usage" overflowed and New Chat left the window. The Campaign
  Brief, Chats and New Chat buttons now wrap as one group, which gives the provider strip
  its own row.

Each PR after the first was rebased on the merged main and passed CI again before it
merged. Conflicts resolved on the way:

- #157 and #161 both added migration v14. #157's `events_pending` stays v14 and #161's
  telemetry columns became v15, so a database already at v14 still gains them. The
  column guard covers both versions, and both migration tests now expect v15.
- #160 moved the Advisor request into prepare, finalize and error helpers. #159's prompt
  split and #162's `record_conversation` (for public Discord replies) were carried into
  them, the streaming path included.
- #162's per-request Discord deadline replaced #158's fixed 195-second timeout. By
  default it allows 185 seconds plus a 5-second delivery buffer, inside the relay's
  195-second `RESPONSE_TIMEOUT_MS`.
- #160's fallback to the non-streaming `/api/chat` uses #158's `LLM_REQUEST_TIMEOUT_MS`.

## Release validation

On this branch (main at #162, `f1c7cc0`, plus the version and notes):

- 1232 Python tests pass (31 skipped), 43 parser tests pass, the renderer typechecks and
  every locale is complete.
- 204 desktop unit tests pass (1 skipped) on Node 22. The MCP relay tests need
  `PYTHON_BIN`, as CI sets it.
- On the merged branches, the Playwright journeys for the narrow toolbar, ChatGPT,
  providers, onboarding and continuity pass. The full Linux and Windows journeys passed
  in CI on each PR.
- The four-platform candidate build of this branch at `c73b83a` passed. Later commits
  on the branch change only the release notes and this record.
- The maintainer approved the release notes.

Not done: no real history database was migrated from v13 to v15; the migration is
covered by tests that drop the new columns and upgrade.

## Publication

`v1.2.0-beta.3` was pushed on `c210b05` (main at #163), and the publishing workflow
(run 48700180820) passed on all four platforms at the first attempt.

- The release is published as a prerelease; 1.1.3 remains the latest stable.
- The three `beta*.yml` feeds say 1.2.0-beta.3, and the size of every payload they name
  matches the published asset. The Linux AppImage's SHA-512 matches its feed; the other
  installers' checksums were not rechecked.

## Earlier release records

# Beta 1.2.0-beta.2 candidate

The second 1.2 beta. Stable remains 1.1.3.

- #154: DeepSeek as a built-in provider for the Advisor and the Chronicle, asked for in
  #141. It has its own key, the official address pinned, DeepSeek's JSON mode and
  reasoning settings, and clear messages for an empty balance (HTTP 402) and an
  overloaded service. It is listed first in Simplified Chinese onboarding, whose AI
  setup text was also retranslated. The review added a reasoning effort for DeepSeek
  models newer than the catalog, which DeepSeek would otherwise run at high effort.
- #153: the Chronicle's context keeps empires on the player's border before contact,
  under the placeholder name (#150), and the report journey passes on a local build
  (#152).
- #156 fixes a locator in the new DeepSeek journey that matched three buttons on Linux;
  it stopped the first candidate build (run 47510467959) at release validation.
- #148 and #149 change CI only: Python dependencies are installed from a lock, and the
  relay is tested. The lock matches what 1.2.0-beta.1 installed, so no shipped package
  changes.

The maintainer approved the five lines in `electron/release-notes.md`. The #141 reporter
wrote through in-app feedback without a GitHub account, so the thanks names the issue.

## Release validation

On main at #154 (`01c1b08`):

- 1180 Python tests, 183 desktop unit tests and the localization checks pass; the
  renderer typechecks; the local save check passes.
- The Playwright journeys for providers, onboarding, ChatGPT and localization pass,
  including the two DeepSeek journeys.
- The request shapes were checked against DeepSeek's API documentation: model IDs,
  `reasoning_effort` values, JSON mode, finish reasons and HTTP 402.

Not claimed:

- DeepSeek was not called with a real key; its behaviour is tested against mocked
  responses and the documentation. `deepseek-chat` and `deepseek-reasoner` no longer
  appear in DeepSeek's documentation.

- A candidate build of this branch (run 47512278055) passed on four platforms: release
  validation with the full Playwright suite, the packaged smoke check on each, and the
  installed-app journeys on Windows.

## Publication

`v1.2.0-beta.2` was pushed on `6139437` (main at #155), and the publishing workflow
(run 47514789069) passed on all four platforms at the first attempt.

- The release is published as a prerelease; 1.1.3 remains the latest stable.
- The three `beta*.yml` feeds say 1.2.0-beta.2, and the size of every payload they name
  matches the published asset. The payloads' checksums were not downloaded and
  rechecked.

## Earlier release records

# Beta 1.2.0-beta.1 candidate

The first beta after stable 1.1.3. The maintainer chose a minor version: four broad
hardening changes, a database migration (schema v11 to v13), a new backend start-up
handshake and updater rollback.

- #142: Discord relay authentication, rate limits and Durable Object delivery. It is not
  in the desktop app and reaches players only when `cloudflare/` is deployed by hand.
  Before that deploy, Discord's Interactions Endpoint URL must be
  `https://relay.galacticfilingcabinet.com/discord/interaction`: #142 turns off the
  `workers.dev` address.
- #143: save accuracy (Fallen Empires, occupied starbases, claims, espionage, species,
  Cygnus 4.5), spoiler gating, Linux save folders (XDG, Flatpak, Snap) and bridge
  hardening.
- #144: database transactions and backups, ingestion recovery and retry, spoiler
  filtering of the model's briefing, provider base URLs, and the backend's ready line.
- #145: backend start-up handoff (port 0, ready line with a nonce), updater rollback,
  provider key isolation, Discord re-authorisation, ingestion retry and per-campaign
  Chronicle instructions. It needs #144's backend; they ship together.
- #146: keeps `opentelemetry-api` below 1.46. With FastAPI 0.165.1 and
  opentelemetry-api 1.46.0, the newest of both, every request fails with a `TypeError`,
  and the release build installs dependencies without pins.

The maintainer approved the five lines in `electron/release-notes.md`, including the
thanks to @Rampage-S, whose report (#135) of Windows bugs led to the start-up and
recovery work.

## Review

Each of #142 to #145 was reviewed on its own and against the others before merging.
Fixed on the branches before merging:

- #143: a guardian or leviathan the player has killed no longer drops out of the
  briefing. Empires on the player's border are shown again before contact (the
  maintainer's call), under the game's pre-contact name or "Unknown Empire", never their
  real name. A test that failed only on macOS's case-insensitive disk is fixed.
- #144: chat messages are accepted up to 32,000 characters (4,000 was rejected with a
  raw error). The first snapshot after the upgrade no longer records every existing
  embassy and truce as a new treaty (`TREATY_READING_VERSION` 3). A ruler who left the
  roster is no longer recorded as replaced by election. Fallen Empires the player has
  not met are now really filtered from the model's briefing.
- #145: saving settings while another provider is selected no longer deletes a stored
  custom-endpoint API key. A relay `auth_error` or a 401 from `/relay/session` now asks
  the player to sign in to Discord again. Saving settings no longer waits for the
  backend to restart. An update check during an install no longer cancels the install
  watchdog.

## Release validation

On main with #142 to #146 merged together locally:

- 1136 Python tests, 176 desktop unit tests and 39 parser tests pass; the renderer
  typechecks and every locale is complete.
- The local save check passes.
- #145's start-up and health-check code was run against #144's backend: the ready line
  and nonce are accepted, a wrong nonce is rejected, and ingestion retry and
  per-campaign Chronicle instructions answer.
- A copy of a real history database migrated from v11 to v13 kept all 70 events and 66
  snapshots, and the 1.1.3 fingerprint matches on its stored briefings, so the first
  ingestion after the update adds no duplicate snapshot.

- A candidate build of this branch (run 47479547677) passed on four platforms at the
  first attempt: the packaged smoke check on each, and the installed-app journeys on
  Windows, where the ready line depends on the frozen backend's stdout reaching the app.

## Publication

`v1.2.0-beta.1` was pushed on `fa20c83` (main at #147), and the publishing workflow
(run 47490482823) passed on all four platforms at the first attempt.

- The release is published as a prerelease; 1.1.3 remains the latest stable.
- The three `beta*.yml` feeds say 1.2.0-beta.1, and every payload they name matches its
  feed's checksum and size.
- Both macOS apps are signed, notarized and stapled, and report version 1.2.0-beta.1.
- The Python packages it installed are those `requirements/constraints.txt` (#148) now
  locks, apart from pip itself.

Not checked: the Windows and Linux installers were not run after publication (the
candidate's installed Windows journeys ran on the same files), and a real update from
1.1.3 was not checked.

Not claimed:

- Stellaris 4.5 changes are covered by unit tests only.
- No genocidal empire was checked on a real save. If such empires do not write
  `communications=yes`, contacts without a treaty would be hidden from the model.
- Counts of guardians are summed per kind: a kind with one country dead and another
  alive but unmet shows as defeated.
- Chronicle chapters stored before this version keep the uncontacted relations they
  were written with.
- The Playwright `report-saves` journey hangs after Submit on main as well; it is not
  fixed here.

## Earlier release records

# Stable 1.1.3

Published on 2026-11-14. It promotes 1.1.3-beta.1 to stable with three changes that
have not been in a beta. Stable 1.1.2 fails to load a save in which a Fallen Empire's
relation entry for the player carries no opinion score (#135): the worker stops with
`KeyError: 'relation_current'`, and the reporter went back to 1.1.1. Unlike 1.1.2, this
is therefore not a beta's code with only the version changed. It is beta.1 (#127 to
#133) plus:

- #136: that read tolerates a missing key; a save that has the score reads as before.
- #137: 18 more lines that stopped a save from loading when a key was written twice or
  held a bare value now read the first value or nothing, and a history signal that could
  not be built is recorded as unread and no longer as empty, which had the campaign
  history record wars ended and leaders removed that never were.
- #139: ethics are read on a Cygnus 4.5 save. Cygnus writes them as one list,
  `ethos={ ethics={ ... } }`, where earlier versions repeat `ethic=`, and only the
  earlier form was read: on any 4.5 save the player's ethics, the ethics of other
  empires and the archetype of a Fallen Empire were missing (#125). On the public 4.5.2
  save attached to #79 the player's ethics, a neighbour's and five Fallen Empires' are
  now read where none were. Saves older than 4.5 read as before.

The maintainer chose to ship #137 in this stable and not in a beta first: each beta is
downloaded 5 to 10 times against about 400 for a stable, so a beta adds days and little
evidence. The gate was the real-save comparison below, which showed no difference. #139
was found while the release was being validated and went in on the same grounds.

The maintainer approved the five lines in `electron/release-notes.md` on 2026-11-14.
The fix leads, because it is the reason to update from 1.1.2, and the thanks to @Rampage-S
(#135) and @arseking (#125) are the fifth line: the update dialog shows the first five
bullets and nothing else. #137 adds no line of its own; it is covered by the first.

## Validation

Done on the release branches, on Linux:

- 1051 tests pass and ruff is clean; CI passes on Linux and Windows.
- The synthetic case for #135 fails with the reported traceback when the fix is reverted
  and passes with it.
- `tests/test_damaged_save_keys.py` removes, repeats or replaces by `none` every key of
  every synthetic save the tests build (about 1,300 keys, 4,000 runs). All load. With
  the reader fixes of #137 reverted it fails; with the #135 fix reverted it finds #135.
- The briefings and signals of all 19 synthetic saves are identical before and after #137.
- On main before #137, an unchanged campaign saved three times, with the history signals
  failing at the second save, records "War ended" and then "War started". With #137 it
  records nothing, and a war that really ended while unread is recorded once.

Done on main at #137 (`2698509`):

- 1053 tests pass and ruff is clean.
- The local save check passes, and no history signal failed to build.
- The stored briefing of every save and the events recorded for every campaign are
  identical at `7c74ac3` (without #137) and `2698509` (with it). The comparison ran with
  `PYTHONHASHSEED=0`. Without it `defense.starbase_ids`, `projects.notable_completed` and
  the order of the chokepoints differ between two runs of the same commit; that is older
  than #137 and changes no recorded event.
- Three campaigns whose first three saves were recorded by the 1.1.2 code and whose last
  two by this code hold the same events as the same campaigns recorded by this code
  alone.
- Many relation entries in real saves carry no `relation_current`, so an entry without
  the score is ordinary for the game. The entries a Fallen Empire holds for the player
  carry it, which is why the saves checked did not fail to load in 1.1.2.
- The public 4.5.2 save attached to #79 still writes `relation_current`, and the empires
  its player has met carry an opinion.

On main with #138 and #139 (`4715a97`), the commit that was tagged:

- 1054 tests and the 137 desktop unit tests pass; the local save check passes, and the
  stored briefings and recorded events are identical to those at `2698509`.
- A candidate build of the same files (branch head `db4094d`, the same tree as `4715a97`)
  passed on four platforms, with 12 installed-app journeys on Windows. The Intel Mac job
  failed once when Apple's timestamp service did not answer during signing ("A timestamp
  was expected but was not found") and passed when re-run.

## Publication

The maintainer asked for the release once every fix was in. `v1.1.3` was pushed on
`4715a97`, and the publishing workflow passed on all four platforms at the first attempt.

- The release is published, not a draft and not a prerelease, and is the latest release.
  Its text is the five lines of `electron/release-notes.md`.
- Installers exist for Windows, macOS (Apple silicon and Intel) and Linux. The three
  `latest*.yml` feeds and their three `beta*.yml` aliases say 1.1.3, and every payload a
  feed names was downloaded and matches the feed's checksum and size.
- Both macOS apps are signed, notarized and stapled, and report version 1.1.3; the Apple
  silicon app was also checked inside its disk image. The disk images themselves carry
  no signature, as in 1.1.2. The shipped app contains the ethics reader of #139.
- The download site's release facts were synchronised by the workflow, and the site's
  1.1.3 changelog page is dated 2026-11-14.

Not checked: the Windows and Linux installers were not run after publication (the
candidate's installed Windows journeys ran on the same files), and a real update from
1.1.2 on a player's machine was not checked.

Not claimed:

- Neither of the reporter's saves was seen, so which relation entries lack the score in
  their games is not known. No 4.5.4 save was seen at all; the one 4.5 save checked is the public 4.5.2 save attached to #79. The
  #135 report was filed on GitHub and not from the app, so it carries no shared save.
- `scripts/check_local_saves.py` reports one parser difference on that 4.5.2 save: a
  leading empty block in a list of pop factions, which no reader uses, is not returned.
  It is not addressed in this release.
- The #135 report says a multiplayer save failed only after the player's name was set in
  the settings. It ends in the same traceback; the difference was not investigated.
- The damaged-key test covers the keys the synthetic saves contain, in 13 sections. A
  reader that fails for another reason still stops the whole save from loading.
- A key written twice now reads as its first value. Whether the game uses the first or
  the last is not known.
- Whether Cygnus 4.5 changed keys other than the ethics was not audited. The 4.5.2 save's
  briefing showed nothing else missing at a glance, and no 4.5.4 save was seen.
- beta.1 was published on 2026-11-13, so its changes reach stable after a short time in
  beta. Everything listed as not claimed for beta.1 below still stands.

## Earlier release records

# Beta 1.1.3-beta.1 candidate

The first beta after stable 1.1.2. It reads the empire's origin (#127, reported in #125),
shows the empire's ethics, civics, authority and origin in the Advisor panel by their
in-game names (#128), reads every resource the save lists for the player and no longer
only eighteen of them (#129), tells the Advisor which mods a campaign is played with
(#130), names resources in the Advisor's briefing as the game does (#131), and tells the
Chronicle and a bug report about the mods too (#133). Stable remains 1.1.2.

## Release validation

Done before the tag, on main with #130, #131 and this change merged together locally:

- 1038 tests pass and ruff is clean.
- The local save check passes.
- Briefings of real saves were compared before and after each change. #129 adds the
  Trade stockpile and budget to every save and changes nothing else; #130 changes nothing
  for an unmodded save; #131 changes the keys of the economy tables only.
- On a real modded save (Gigastructural Engineering, attached publicly to #79) the
  Advisor's request names both mods, and the origin reads as "Voidfarers".
- The new live Advisor question about monthly income, one run per campaign on the
  ChatGPT plan: 96 of 96 resource names exact with in-game names, 95 of 96 with IDs only,
  and the same numbers in both.
- Campaigns recorded by the 1.1.2 code and continued by this code record no event
  at the handover. The same pairs of saves record none under either version alone, so
  this shows that nothing is invented, and does not exercise a real change.

- A candidate build of main at #132 (`0f17d95`) passed on four platforms, with 11
  installed-app journeys on Windows. The Intel Mac build failed once when Apple's service
  dropped the connection while the notarization ticket was attached, and passed when rerun.
- #133: the quick read of a new save's header now is the extractor's own reading, and
  gives the same version, name, date and DLC list as before on the saves checked. The
  report dialog was driven end to end with a modded game's diagnostics.

- The candidate build of main with #133 (`b132ed5`) passed on four platforms at the first
  attempt, with 12 installed-app journeys on Windows.

## Publication

The maintainer asked for the tag once #133 was in. `v1.1.3-beta.1` was pushed on
`b132ed5` and published on 2026-11-13 as a prerelease with installers for Windows, macOS
(Apple silicon and Intel) and Linux. The three `beta*.yml` update files say
1.1.3-beta.1, the Linux installer's checksum matches the one in its update file, and
the latest stable release is still 1.1.2. The other installers' checksums and a real
update from 1.1.2 on a player's machine were not checked.

Not claimed:

- #125 also reports wrong ethics. That has not been reproduced and awaits the
  reporter's save; this beta does not change how ethics are read.
- Whether a mod's own text is found on a player's machine has not been checked against a
  real mod install. Mods packed as archives are not read. A mod's crisis is not
  recognised as a crisis.
- A resource whose ID differs from its name beyond the common ones ("Valor", a mod's
  resources) is covered only by tests with made-up game text.
- A bug report carries the mod names, but the feedback service does not yet print them
  in the issue it files. That is a change to the service in the site repository, deployed
  separately.

## Earlier release records

# Stable 1.1.2 candidate

Promote 1.1.2-beta.5 to stable. The app is the beta.5 code with only the version and the
release notes changed, so stable users on 1.1.1 receive all five betas at once (#84 to
#124). The maintainer approved the five lines in `electron/release-notes.md`, including
the thanks to @LightArchon1 and @arseking as the fifth line: the update dialog of the
installed 1.1.1 shows the first five bullets and nothing else. The notes were rendered in
that dialog and fit without scrolling at 1000x700 and at the 800x600 minimum.

## Upgrade from 1.1.1

- Three local campaigns were recorded by the 1.1.1 code and continued in the same history
  database by this code. The database opens and gains `campaign_sources` and
  `story_continuations`; nothing existing is altered. No event was invented at the
  handover. One "Researched" event was skipped at the first save after the update in two
  of the three, as intended: a snapshot from before the corrected technology reading is
  not compared.
- The Advisor briefing, the recap and the Chronicle were built from data stored by 1.1.1
  with a stand-in model, without errors.
- One late-game save took 2.3s against 2.2s, with peak memory about 12% higher.
- Those stretches of play were quiet: no war or federation changed across the handover, so
  those paths rest on the automated tests.

## Validation and publication

- Complete combined Python, Rust, desktop, localization and renderer checks on the
  release pull request, and `scripts/check_local_saves.py` locally.
- Tag the merged main commit as `v1.1.2`. The publishing workflow rebuilds all four
  platforms, repeats the installed Windows journeys, publishes the `latest` feeds with
  matching `beta` aliases, and synchronizes the download site's release facts.
- Verify macOS signing and notarization, package versions, both subscriber tracks and
  every payload checksum.
- Publish the site's 1.1.2 changelog page (English only for now) on the day of release,
  with its date set to that day.
- The 1.1.1 feedback invitation targets exactly 1.1.1 and expires on 2026-11-24; 1.1.2
  ships without an invitation of its own.

Not claimed: everything listed as not claimed for beta.5 below still stands. Each beta was
downloaded 5 to 10 times against about 400 for 1.1.1, and no beta user reported a
regression. Finding the game and reading its text ran on one macOS install only; on
Windows and Linux it is covered by tests with built folders and falls back to the shipped
names when no game is found. Whether 1.1.1 can reopen a database this version has written
was not tested. #83 and #86 still await reporter confirmation.

## Earlier release records

# Beta 1.1.2-beta.5 candidate

This beta reads names from the player's installed game (#115, #118), builds the names
the save stores as keys (planets, leaders, empires, fleets, factions, federations and
wars) the way the game does (#121), keeps every value of a repeated save key and reads
saves as UTF-8 (#110, #117), reads crises, the Khan and the War in Heaven from the
game's own names (#111), reads treaties from the keys the game writes (#112), reads
guardians and space fauna from their country types (#114), stops presenting Festival
upkeep as the Nomad reserves' monthly change (#113, for #79), finds saves, settings and
the game from one list of places (#116), and keeps the player's dig sites, an empire
name with "flag" in it and later tiers of leader traits (#122). A repeatable check of
what the Advisor says about real saves was added for development (#120). Stable remains
1.1.1.

## Release validation

- Complete combined Python, Rust, desktop, localization and renderer checks.
- Run `scripts/check_local_saves.py`; it now also fails if the app's reading of the
  installed game's text disagrees with the shipped name catalogs, or if the installed
  game never defines a crisis, guardian or flag name the app looks for.
- Build all four platforms with publication disabled and inspect their artifacts,
  including the bundled identity and technology catalog smoke checks.
- The Rust parser changed twice (#110, #117) and the Python side depends on its new
  output: the packaged parser must be the one built from this commit, or repeated keys
  silently read as one value.
- No database schema change since beta.4. A snapshot's signals now record a treaty
  reading version, so a corrected treaty reading is not shown as treaties signed or
  ended on the day of the update.
- History now matches wars, neighbours, fallen empires and the player's federation by
  ID (#121). A snapshot from before war IDs were recorded is not compared for wars, so
  the first snapshot pair after the update records no war starting or ending. Events and
  Chronicle text already written keep the names they were written with.
- Run `scripts/check_advisor_answers.py` (or `scripts/advisor_check_chatgpt.cjs`) on the
  candidate and read the answers. Before #121, 18 of 40 answers held a key or
  placeholder where a name belongs; after, 2 of 40.
- Verify macOS signing/notarization, package versions, update manifests and hashes.
- Merge only after the candidate checks pass, then tag the verified main commit.
- Verify final beta assets and feeds, while stable release/feed remains 1.1.1.

Not claimed: names from the installed game were checked on one macOS Steam install in
English, and in German and Simplified Chinese by pointing the app at those text files;
no save from a non-English player was available. Mods are covered by a made-up mod in
tests, not a real one, and mods packed as a `.zip` are not read. Finding the game and
saves on Windows and Linux (Proton libraries on other drives, a Documents folder moved
into OneDrive) is tested with folders built by the tests, not on real installs. The
loss of a leader's last trait under a long non-ASCII name (#117) is shown by a test
save only. Names the save stores as keys (#121) are built from the game's text files
and the rules in them and were not compared with the game's screen; the one outside
check is that the built empire names match the save folders the game named. In
languages with gender or case each word is in its plain form, so an adjective can have
the wrong ending. The live Advisor check is 40 questions, one run each, on one model.
The dig-site and "flag" fixes (#122) are shown by tests, since no save checked had more
than ten sites; the later-tier trait names follow the pattern of the 65 the game writes
out. Crisis level and a monthly trend for Nomad reserves are still not read: no save
with either was available. #83 and #86 still await reporter confirmation.

## Earlier release records

# Beta 1.1.2-beta.4 candidate

This beta names technologies as the game shows them (#105, for #104), stops counting
research in progress as researched (#106, for #104), fixes save attachment on Windows
(#107, for #79), and carries the Nomad history fix (#101) and GPT-6 reasoning settings
(#103) merged after beta.3. Stable remains 1.1.1.

## Release validation

- Complete combined Python, Rust, desktop, localization and renderer checks.
- Run `scripts/check_local_saves.py`; it now fails if the installed game or a checked
  save is newer than the name catalogs.
- Build all four platforms with publication disabled and inspect their artifacts,
  including the bundled identity and technology catalog smoke checks.
- The Rust parser changed (#106): the packaged parser must be the one built from this
  commit, or the researched list silently keeps the old behaviour.
- No database schema change since beta.3.
- Verify macOS signing/notarization, package versions, update manifests and hashes.
- Merge only after the candidate checks pass, then tag the verified main commit.
- Verify final beta assets and feeds, while stable release/feed remains 1.1.1.

Not claimed: the Windows save attachment fix was reproduced and verified on a Windows
CI runner, not in the installed app. Technology names are English, generated from
Cygnus 4.5.3; no 4.5.3 save was available, and the newest real save checked is 4.5.2.
The Nomad reserve's monthly change reads as 0 in the one real Nomad save seen so far.
#83 and #86 still await reporter confirmation.

# Beta 1.1.2-beta.3 candidate

This beta adds story continuation across player empire changes (#97, for #95)
and Nomad economy support (#98, for #79). Stable remains 1.1.1.

## Release validation

- Complete combined Python, Rust, desktop, localization and renderer checks.
- Build all four platforms with publication disabled and inspect their artifacts,
  including the bundled identity catalog smoke check.
- Database schema 12 adds two story tables without rewriting history. Older apps
  skip newer schemas, so returning to 1.1.1 keeps working and ignores story links.
- Verify macOS signing/notarization, package versions, update manifests and hashes.
- Merge only after the candidate checks pass, then tag the verified main commit.
- Verify final beta assets and feeds, while stable release/feed remains 1.1.1.

Not claimed: Nomad save fields have not been checked against a real Nomad save;
reserves and stockpiles are read defensively and degrade to missing data. #83 and
#86 still await reporter confirmation.

# Beta 1.1.2-beta.2 candidate

This beta adds the Chronicle rewind and
abandoned-timeline fixes (#83), typed Advisor errors with privacy-safe references
(#86), identity names generated from game localisation (#81 follow-up), and the
consented private save attachments from #82. Stable remains 1.1.1.

## Release validation

- Complete combined Python, Rust, desktop, localization and renderer checks. The
  local combined branch passed 848 backend tests (27 optional-fixture skips),
  134 desktop unit tests and the 10 Advisor provider Electron journeys.
- Build all four platforms with publication disabled and inspect their artifacts.
- Confirm the packaged backend loads `stellaris_companion/identity_catalog.json`
  and `stellaris_companion/technology_catalog.json` (a missing file degrades silently
  to raw identifiers, so check a real lookup in each).
- Repeat the packaged ChatGPT bridge checks from beta.1, and confirm an injected
  internal failure shows the localized message, its reference and REPORT.
- Verify macOS signing/notarization, package versions, update manifests and hashes.
- Merge only after the candidate checks pass, then tag the verified main commit.
- Verify final beta assets and feeds, while stable release/feed remains 1.1.1.

Not claimed: Nomad economics (#79), the reporter's exact #86 cause, and #83
reporter confirmation. A save written during a brief look at an old save turns the
return into one coarse diff; see `docs/features/campaign-continuity.md`. Cygnus
4.5 identity IDs stay raw until the catalog is regenerated from a 4.5 install.

## Earlier release records

# Beta 1.1.2-beta.1 candidate

This beta combines the ChatGPT local-bridge repair, campaign identity/DLC evidence
and stable-model improvements, and the older-version Trade foundation correction.
Stable remains 1.1.1. Private save sharing is deferred until its service rollout;
the economic-account experiment is excluded because answer-quality acceptance failed.

## Release validation

- Complete combined Python, Rust, desktop, localization and renderer checks.
- Build all four platforms with publication disabled and inspect their artifacts.
- Exercise the actual bundled backend against an isolated synthetic ChatGPT bridge
  with its normal CA file and with that file temporarily absent. Restore the file
  before packaging; repeat against the installed Windows application.
- Verify macOS signing/notarization, package versions, update manifests and hashes.
- Merge only after the candidate checks pass, then tag the verified main commit.
  The tag workflow repeats validation and installer checks before publication.
- Verify final beta assets and feeds, while stable release/feed remains 1.1.1.

The bridge check uses synthetic replies and no external model credentials. It
proves packaged transport behavior, not the precise cause on the reporting PC.
Advisor evaluation supports a limited beta, not general accuracy certification;
Nomad economics and Chronicle date issue #83 remain unresolved.

## Earlier release records

# Stable 1.1.1 candidate

Promote the validated beta.2 app changes with a new stable version, updated Stellaris 4.5.2 Advisor guidance, and a fresh feedback invitation. The maintainer approved the five bullets in `electron/release-notes.md` plus the introductory patch-update line. PR #77 is merged; finish the final checks for PR #76 before integrating and publishing `v1.1.1`. The maintainer explicitly authorized admin merges for both PRs without a separate review on October 25.

## Feedback invitation

- The new `feedback-1.1.1-2026-10` ID is independent of the previous October invitation's read/dismissed state and targets exactly stable 1.1.1.
- The invitation offers “Share feedback” at the existing feedback page with the `feedback_1_1_1_2026_10` campaign tag. It opens once after onboarding, language initialization, and native window visibility are ready; the existing Transmissions entry remains available afterward.
- The invitation window was refreshed during final release preparation to run from `2026-10-25T03:45:28.000Z` until `2026-11-24T03:45:28.000Z`, exactly 30 days later. Refresh again if publication is materially delayed, and recheck the live feed after publishing.
- The installed Windows gate now includes all four announcement journeys: the real campaign copy/link with a legacy 1.1.0 profile and old campaign already dismissed, once-only behavior across restart, onboarding deferral, and hidden-window/tray refresh behavior. Test scheduling/version bounds are controlled so the UI regression remains valid after the live campaign expires; service tests separately cover release eligibility and expiry.
- The external link is intercepted at Electron's system-browser boundary during testing. No feedback is submitted and no user's browser/profile is changed.

## Validation and publication

1. The [combined candidate](https://github.com/gitmaan/stellaris-companion/actions/runs/40155555177) passed on `20c6b58`: 552 backend tests, 37 Rust tests, 105 desktop tests, 95 Linux Electron journeys, and all eleven installed Windows journeys, with expected optional/fixture/platform skips outside the strict Windows gate. Its installer SHA-256 is `f22dba0430a15deb66e5c5aa710ddd19613c53884c4be28e122114b87f04d9a8`; the popup screenshot, update manifest, and approved five bullets were verified.
2. Linux and both signed/notarized macOS packages passed in [the earlier combined run](https://github.com/gitmaan/stellaris-companion/actions/runs/40152819708). Only the excluded test file changed afterward. The tray test now checks native visibility and persisted read IDs while hidden, then rendered content after reopening, avoiding reliance on background-renderer progress. The earlier Windows failures and intermediate Linux assertion are retained with the final passing evidence. Six checks against the packaged macOS backend also passed.
3. The rebased release preparation has the same source tree as the validated candidate before the final notes/date/documentation update. Complete current-head PR checks, use the approved admin merge for PR #76, and tag the verified main commit as `v1.1.1`. The publishing workflow rebuilds all packages and repeats the installed Windows gate; verify its final installer separately.
4. The stable workflow publishes three `latest` feeds plus matching `beta` aliases and updates the public download site. Verify both subscriber tracks, all payload checksums, the installed Windows proof, and the live feedback invitation.

The automatic checks do not establish physical monitor/GPU behavior, paid-provider gameplay, or a real updater download/install/restart. Reports #71/#72 were closed after beta.2 at the maintainer's request; follow up if reporters still see missing text.

## Previous beta validation record

# Beta 1.1.1-beta.2

This beta combines feedback screenshot improvements (#73) and bounded response completion (#74). Stable remains v1.1.0. The release body is maintained in `electron/release-notes.md`.

## Candidate validation

- Linux and both signed/notarized macOS builds passed in [candidate run 39710758529](https://github.com/gitmaan/stellaris-companion/actions/runs/39710758529). Release validation passed 516 backend tests, 37 Rust tests, 104 desktop tests, and 94 Electron journeys, with expected fixture/platform skips.
- All seven installed Windows journeys passed with no skips or retries in [candidate run 39714035700](https://github.com/gitmaan/stellaris-companion/actions/runs/39714035700). The gate confirms the live bundled backend executable on both launches. The first run exposed a test-only race in capturing an early stdout line; the app payload is identical between the two runs.
- The tested Windows candidate installer has SHA-256 `3b622bc8b1c616814cd4821588355f5baaa172bce071b36405514538a2e3cd1c`. Publication rebuilds from the final main commit and repeats the installed-app gate, so verify that run's installer hash separately.

## Release gate

- Build all four platforms through a manual `electron-release.yml` run with publication disabled.
- On Windows, silently install that run's NSIS executable into a fresh runner directory and launch the installed executable with Playwright; verify `app.isPackaged`, the executable path, archive path, and app version.
- Require real bundled-backend startup, isolated profile restoration, offline Chinese/Japanese catalog and page loading, long Chinese answer scrolling/Copy at three simulated display scales, partial-answer retry after app restart, and screenshot preview/opt-in submission journeys. UI responses use a controlled backend; the separate startup journey uses the packaged backend.
- Save installer hashes, results, logs, and screenshots as `packaged-windows-proof-1.1.1-beta.2`. The same gate runs before a tagged release can be published.
- Deploy the tested feedback Worker before shipping the desktop diagnostics changes.
- Once the candidate and PR checks pass, merge, tag the final main commit, and verify the published beta manifests and unchanged stable release/feed.

Physical monitor/GPU/DPI behavior, paid-provider gameplay, and the original reporters' exact symptoms still need user evidence. Keep #71/#72 open until that evidence or reporter confirmation arrives. The gate does not exercise real update download/install/restart.

## Previous beta and stable validation record

# 1.1.1-beta.1 release validation

This beta candidate combines the visual quality changes in [#66](https://github.com/gitmaan/stellaris-companion/pull/66), frontend performance improvements in [#69](https://github.com/gitmaan/stellaris-companion/pull/69), and transmission startup fixes in [#68](https://github.com/gitmaan/stellaris-companion/pull/68). Stable remains [v1.1.0](https://github.com/gitmaan/stellaris-companion/releases/tag/v1.1.0) until a separate stable release is published.

The candidate has completed automated integration and unpublished package validation. Keep final publishing receipts and package-review results with the release PR; broader gameplay and update/restart checks remain open below.

## Release notes

Use the same bullets in `electron/release-notes.md` and the GitHub Release body:

- Faster startup and more efficient rendering of long conversations.
- Improved HUD layouts, text scaling, and keyboard interactions.
- New transmissions appear once and remain unread while the app is hidden.

The frontend benchmark uses a ready mock backend and warm OS caches. Do not turn its measured startup or scrolling results into universal timing or frame-rate promises.

## Candidate validation

The unpublished [four-platform candidate build](https://github.com/gitmaan/stellaris-companion/actions/runs/37904431373) passed on `f6332aa`. Its [release PR](https://github.com/gitmaan/stellaris-companion/pull/70) records package downloads and review evidence. Publication rebuilds from the final `main` commit; verify that run and its final assets separately.

- [x] Run the combined renderer build, 105 desktop unit tests, 9 localization checks, and Electron journeys; all 10 candidate PR CI checks passed, including native transmission visibility in Linux CI's virtual display.
- [x] Run the release workflow manually with all four platforms and confirm publication is disabled; release validation and all platform builds passed.
- [x] Verify signatures, Gatekeeper assessment, and notarization tickets for both macOS architectures; validate versions, release notes, asset sizes, and SHA-512 checksums in all four platform manifests and the combined macOS feed.
- [x] Check packaged offline Japanese and first-use Settings/Chronicle loading from the archive on Apple silicon with Electron 43.7.9.
- [x] Check fresh startup and isolated fictional saved profiles on Apple silicon; preserve language, text scaling, chat drafts, onboarding completion, and a saved Stable update-track preference.
- [x] Exercise compact HUD layouts, text scaling, keyboard/IME focus, background Chronicle finalization, and transmission startup/reopening through automated Electron journeys; local package windows remain hidden.
- [x] Confirm the actual bundled Apple silicon backend starts in MCP stdio and Electron HTTP modes; CI also smoke-tests each platform backend before packaging.
- [ ] Check packaged offline language/page loading and native keyboard/IME/reduced-motion behavior manually on Windows, Linux, and Intel macOS.
- [ ] Check an isolated copy of a real 1.1.0 campaign profile, including saved chats, reading positions, provider credentials, and database migration.
- [ ] Load a representative save and exercise Advisor and Chronicle with a configured provider before calling the beta gameplay-validated.
- [ ] Check beta update feed eligibility and a controlled download/install/restart. Ordinary Electron journeys disable real updates, so they do not prove this packaged update path.

## Publication and follow-up

1. Integrate #66, replay only #69's own commits after the squash, then integrate #68 with the reviewed import and test adjustments. Keep the final branch checks green; the release PR records the merge commits.
2. Merge beta version/release preparation and confirm the tested source is on `main`. Keep package, renderer, backend, and Python project versions synchronized at `1.1.1-beta.1`; the MCPB version follows the app package.
3. Review unpublished packages from a manual workflow run. A manual run uploads Actions artifacts with `--publish never`; it does not publish a GitHub Release.
4. Only after package review, push `v1.1.1-beta.1` at the approved `main` commit. Tagging starts the publishing workflow: all platform builds upload to a draft, and finalization publishes the prerelease once every required job succeeds.
5. Verify the three beta manifests, both macOS architecture entries, release notes, and upgrade behavior. Stable must still resolve to v1.1.0 and the promo site must remain unchanged.
6. Capture feedback from representative gameplay. Use `1.1.1-beta.2` for corrections, then a new `1.1.1` version/tag for stable promotion; do not merely clear the prerelease flag on a beta build.

Existing users opt in through Config → More Settings → Update Track → Beta. Publishing reaches all users already on that track. Fresh beta profiles default to Beta; saved preferences are preserved. Switching back to Stable does not downgrade an installed beta and takes effect when a newer stable release is available. Test profiles and packaged-app checks must not overwrite the user's installed app or personal campaign data.

## Previous stable release record

The following records the v1.1.0 release and its broader outstanding validation. Those open checks are carried forward; preparing this beta does not mark them complete.

Stable v1.1.0 combines [`v1.1.0-beta.1`](https://github.com/gitmaan/stellaris-companion/releases/tag/v1.1.0-beta.1) with campaign chat restoration and Chronicle continuity improvements. Both update channels receive v1.1.0 after publication.

This list records remaining validation follow-ups. The beta passed release CI and all four platform builds, including macOS signing and notarization. Apple silicon startup, onboarding, saved completion, and the real bundled backend were checked locally; the broader packaged-provider and update/restart checks below remain open.

## Included since v1.0.0

- ChatGPT account connection for Advisor and Chronicle, simpler onboarding, and a shared model picker with saved preferences.
- Broader localization across onboarding, settings, campaign history, and desktop controls.
- More reliable campaign selection, save ingestion, and stored provider credentials.
- Simpler AI setup, stable Gemini model selection, and bounded recovery that preserves saved Chronicles when generation fails.
- Updated Gemini defaults to 3.8 Flash and 3.5 Flash-Lite, with a lower-cost reserve and quota cooldowns for Advisor and Chronicle.
- Guided MCP Relay setup for supported AI apps, with campaign readiness and optional Chronicle writing controls.
- Simpler public Chronicle sharing; existing unlisted publications retain their visibility.
- Provisional Cygnus 4.5/4.5.1 mechanics guidance and selected-policy reporting. Coverage is partial, not full save-format certification.

## Validation follow-ups

- [x] Complete campaign chat restoration and Chronicle coverage, reading, editing, Undo, and manual updates.
- [ ] Validate a real Cygnus 4.5/4.5.1 save through ingestion, briefing, Advisor, and Chronicle; check population/faction and federation data. See [coverage audit](../patches/audits/4.5.1.md).
- [ ] Confirm MCP Relay setup and a campaign query in each advertised client on its supported platform.
- [ ] Run the final CI suite and packaged-app smoke checks, including provider setup, Chronicle refresh/sharing, and update/restart behavior.
- [x] Recheck Gemini model availability and retirement dates: on October 2, 2026, Google's [model catalog](https://ai.google.dev/gemini-api/docs/models) lists 3.8 Flash and 3.5 Flash-Lite as stable, and the [deprecation schedule](https://ai.google.dev/gemini-api/docs/deprecations) lists May 7, 2027 as the earliest shutdown for the 3.1 Flash-Lite reserve.
- [ ] Verify ChatGPT sign-in, protected credential storage, and an Advisor and Chronicle request in packaged macOS, Windows, and Linux builds.
- [x] Prepare `1.1.0` with the beta release bullets and two short continuity notes.
- [x] Review the beta release notes and packaged-build results, then publish the beta when requested.

## What users will see

- Stable and Beta users receive v1.1.0. Their saved channel preference is preserved.
- Fresh beta installations select the Beta update channel by default. A saved channel preference is preserved, and updates never downgrade the app.
- The update dialog shows the version, up to five release bullets, download progress, and an explicit Install & Restart action. The final GitHub Release body and packaged release notes must use the same approved bullets.
- Existing installations keep their saved provider and model preferences. New installations use the simpler First contact onboarding, with ChatGPT leading the provider choices.

Keep the remaining checks current. Do not describe Cygnus support as complete until the save validation above passes.

## Pending visual quality changes

- [x] Verify fixed shell/composer geometry, compact Chronicle reading, shared modal focus, reduced motion, pending drafts, and localized recovery actions with mocked Electron journeys. See [Visual quality conventions](visual-quality.md).
- [ ] During the next packaged release check, exercise native keyboard/IME focus and reduced-motion behavior on macOS, Windows, and Linux; the local visual proof uses an unbundled Electron renderer.

## Pending frontend performance changes

- [x] Verify local language/page chunks, initial backend-status replay, retained drafts and settings, long-chat rendering, and background chapter finalization with hidden Electron journeys. See [Frontend performance](frontend-performance.md).
- [ ] During the next packaged release check, verify offline language switching and first-use page loading from the packaged archive on Electron 43.7.9 across supported platforms.

## Pending incomplete-response validation (#71 / #72)

- [x] Verify shared two-call recovery, provider-aware budgets, saved partial-answer metadata, retry request IDs, and preservation of complete Chronicle content with local regression tests. See [Provider response completion](provider-completion.md).
- [x] Verify long Chinese answers, scrolling, resize, exact Copy output, and app text size in local Electron at simulated 100%, 125%, and 150% display scaling.
- [x] Run the Windows Actions localization/completion journeys on the completion PR and the feedback capture journeys on the feedback PR.
- [ ] Check a packaged Windows build with both changes, native display scaling, and the affected content/provider. Deploy the feedback worker update before shipping the desktop diagnostics changes.
- [ ] Compare the affected answer's copied text with visible content and use an opted-in unobscured screenshot to confirm whether the original reports are resolved. Keep both issues open pending that evidence or reporter confirmation.
