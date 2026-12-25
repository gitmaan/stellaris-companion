# Stable 1.3.0 candidate

Released on 18 December 2026 as
[v1.3.0](https://github.com/gitmaan/stellaris-companion/releases/tag/v1.3.0).

This file lists what is left to check before the next release. Remove items when they
are done. Older release records are in this file's Git history.

# Release checklist

- [ ] Write 3 to 5 short highlights in `electron/release-notes.md`. The app and the
  GitHub release both show them.
- [ ] For an illustrated release, deploy the site article first and add its link after
  the highlights.
- [ ] Run the `electron-release.yml` workflow by hand for all four platforms. A manual
  run does not publish.
- [ ] Check updating from the previous stable version, including saved API keys, on
  Windows and macOS.
- [ ] Check the compact window and shortcuts with the game running, and Advisor and
  Chronicle with a live provider.
- [ ] Tag the merged commit on `main`. The tag starts publishing.
- [ ] Check the published release, installer checksums, and stable and beta update feeds.

# Open checks

- [ ] Check the MCP Relay in each supported AI app.
- [ ] Check offline language switching, keyboard input and reduced motion in packaged
  builds on each platform.
