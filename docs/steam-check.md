# Steam browser check · five minutes

This optional compatibility check uses three synthetic messages. It needs Node.js 22 or newer, Steam and a game with Steam Overlay enabled on the same computer. No Companion installation, provider key, AI request or save file is needed. The script serves only a local test page on 127.0.0.1 for ten minutes. It does not send the typed text, read game files or contact a service.

1. From the repository root run `node scripts/steam-check.cjs`, or copy the script and run `node steam-check.cjs` beside it. Leave the terminal open.
2. Copy the full URL it prints into a normal browser. Type TEST and press Run check. Expect three updates at roughly 0, 3 and 6 seconds. Wait for the check to finish before testing another browser.
3. Open Stellaris through Steam. Open the Steam overlay with Shift+Tab or your configured key. Try the same URL in its web browser.
4. Type TEST. Run the check and pin the browser window if offered. Return to the game. Can you see the second and third updates? Does the game receive mouse or keyboard input when it should?
5. Reopen the overlay. Check that TEST and the final result survived. Reload the page. It should say Ready and the input should be empty.
6. Stop the test with Ctrl+C. Close the test tabs. Do not share the local URL or enter private text.

## Record only the following

- OS, Steam client version, game, display mode and whether you were streaming a remote desktop
- System browser passed / failed
- Steam page opened / blocked / unavailable
- Text entry and mouse focus worked / failed
- Stream appeared incrementally / only on return / never
- Pin available / unavailable, and visible / hidden while playing
- On returning, tab kept state / reloaded / disappeared
- Any unexpected game input or minimization

A different game can help isolate Steam problems. It cannot confirm Stellaris compatibility. No data is sent back automatically.

## Desktop comparison

Run the separate desktop Ask tests on a private desktop. Start a second app in borderless mode, give it focus, invoke Ask from the system shortcut and type a character immediately. Verify which process received it. Hide the panel with Escape and check which app now owns focus. Repeat while a reply is in progress, pin the panel and click the other app. Check stacking independently of keyboard focus. Repeat with fullscreen enabled, recording whether the game minimizes or covers the panel. A successful summon alone does not prove pinning works.

The initial X11/Openbox experiment with a borderless fixture allowed both summon and pin. With the other app in window-manager fullscreen it covered the panel on refocus. Use real Stellaris sessions to qualify each operating system. The [Steam overlay](https://help.steampowered.com/en/faqs/view/3978-072C-18DF-FBF9) and its browser must be checked separately. Keep any experimental browser connection unavailable by default until validated.
