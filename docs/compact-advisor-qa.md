# Compact Advisor validation

Use test profiles, synthetic campaigns and a local fake provider. Avoid recording any private gameplay, prompts, account details or paths.

## Automated checks

From `electron/` with both sets of npm dependencies installed, run `npm test`, `npm run test:localization` and `node scripts/build-renderer-for-e2e.cjs`. For the visible journeys set `E2E_SHOW_WINDOWS=1` and run `npx playwright test e2e/ask-advisor.spec.js e2e/compact-advisor.spec.js e2e/steam-trial.spec.js` on a disposable desktop. Set `COMPACT_PROOF` to an absolute output folder for synthetic screenshots. On Linux use a private Xvfb display at 1920 × 1080 or larger.

- Check cold and warm opens, temporary preview, pin, Escape, missing provider, hidden streaming, Stop, Retry, campaign and Chronicle draft isolation, and full-chat handoff. An open or dismissal must make zero requests.
- Compare the same draft before dismissal and after reopening. Check clipping, named controls, effective pixel ratio and changed pixel channels. The suite crosses simulated display factors 1, 1.25, 1.5 and 2 with app scales 1 and 1.4. Review captures against the previous build on the same OS and scale for changes across versions.
- The native journey runs separately with `COMPACT_NATIVE_TEST=1`. It starts a second process, registers Ctrl+Shift+A and checks the actual foreground window before each key. On Windows the input helper only runs in a disposable GitHub-hosted job. On Linux use a private Xvfb display with a window manager, xprop, Python and XTest, and set `PRIVATE_XVFB_FOR_TEST` to that display inside the isolated session. Run `npx playwright test e2e/compact-native.spec.js`. Never run input automation on a personal desktop.
- Inspect foreground.json for the cold open, 19 warm opens and pin cycle. Timings include the automation overhead. The first letter is sent after foreground activation. Test immediate typing manually too. A skip or unavailable interactive desktop provides no evidence about foreground behaviour.
- The manual Windows artifact workflow exercises the installed app against a synthetic save and loopback provider. The packaged Advisor test checks first connection, one briefing, handoff, restart, restored preference and one explicit follow-up.

## Real-game acceptance

Record OS, GPU, desktop scale, game display mode and app version. Exercise windowed, borderless and fullscreen separately. Use an isolated test campaign. Do not promise fullscreen pinning based on a desktop fixture.

1. Confirm the existing Show/Hide shortcut and main-window pin still work. Leave Ask unassigned, try the preview, then assign Ask. Verify a shortcut conflict keeps the previous binding.
2. Start with the game focused. Summon, type immediately, dismiss, then reopen. Check both windows for lost input. Test IME conversion, AltGr, Shift+Enter and Escape. Verify the game stays usable.
3. Pin a streaming response, return to the game and observe whether the panel stays above it. Test clicks outside the panel. Verify focus stays with the game when the response completes.
4. Change monitors, disconnect a display, resume from sleep and switch scale. Confirm the panel remains reachable, and the main window keeps its bounds.
5. Check a native file picker, an offline provider, a campaign switch and a restart. A failed compact launch should open the main Advisor without sending anything.
6. Run the [Steam browser checks](steam-check.md) separately. Record any overlay reload, lost input, focus loss or visible spectator content.
