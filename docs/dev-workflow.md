# Development workflow

## Branches and releases

`main` is the shared integration baseline. Fetch `origin` and start each focused change from `origin/main` on a short-lived `codex/` branch or worktree. Before resuming older work, compare it with current `main` and port only the changes that are still missing. Preserve local edits before switching branches.

Open pull requests against `main` and validate the combined result before merging. Separate worktrees can use separate feature branches; they should share this baseline rather than accumulating independent release branches. A merge does not publish the app: version changes and release tags wait until the release is requested. Track pending validation in [Next release](next-release.md).

## Prerequisites

- Node.js 22.12+ + npm
- Python 3 (recommended: venv)
- Rust toolchain (for `stellaris-parser`)
- Optional: a Gemini API key (`GOOGLE_API_KEY`) when Gemini is selected

## Setup

```bash
python3 -m venv venv
source venv/bin/activate
pip install .
```

Build the Rust parser (required):

```bash
cd stellaris-parser
cargo build --release
cd ..
```

## Run the Electron app (recommended)

The simplest “one command” dev flow:

```bash
./dev.sh
```

What it does:
- starts the backend on `127.0.0.1:8742`
- starts the Electron dev process + renderer

Key env vars:
- `GOOGLE_API_KEY` (required when Gemini is selected)
- `STELLARIS_ADVISOR_PROVIDER` (`gemini`, `ollama`, `lm_studio`, `openrouter`, or `custom`; controls Advisor and Chronicle)
- `STELLARIS_ADVISOR_MODEL` (required for non-Gemini providers)
- `STELLARIS_ADVISOR_BASE_URL` (optional preset override or custom API base)
- `STELLARIS_ADVISOR_API_KEY` (required by OpenRouter; optional for custom endpoints)
- `STELLARIS_API_TOKEN` (dev.sh will generate one if missing)
- `STELLARIS_DB_PATH` (defaults to `./stellaris_history.db`)

## Run Electron + backend separately

Backend:

```bash
python3 -m backend.electron_main --host 127.0.0.1 --port 8742
```

Electron (in a second terminal):

```bash
npm -C electron install
npm -C electron run dev
```

Note: Electron main proxies all backend HTTP calls and attaches the auth token.

## Sanity checks

Python:

```bash
python3 -m compileall -q backend stellaris_companion stellaris_save_extractor
pytest -q
```

Your own saves, through the real pipeline (no model calls):

```bash
python3 scripts/check_local_saves.py
```

What the Advisor then says about them. This asks the configured model questions whose
answers are lists in the briefing (a planet's buildings, the tradition trees taken) and
counts the names given exactly. Each question is a real model call, so start with
`--dry-run`, which lists the questions and the number of calls. Answers vary between
runs; compare totals, not single answers.

```bash
python3 scripts/check_advisor_answers.py --dry-run
python3 scripts/check_advisor_answers.py --out artifacts/advisor-check
```

That asks Gemini with the key in `GOOGLE_API_KEY`. To ask the ChatGPT plan connected
in the app, quit the app and run the check through Electron, which starts the app's
own local bridge so the sign-in never leaves that process:

```bash
electron/node_modules/.bin/electron scripts/advisor_check_chatgpt.cjs -- --out artifacts/advisor-check
```

The score says whether the Advisor repeats the briefing's names. It does not say the
briefing's names are right: on a build that reads a war's name as `war_vs_adjectives`,
an answer that says `war_vs_adjectives` scores as exact. Read the answers as well.

Renderer:

```bash
npm -C electron/renderer run build
```

Main process syntax check:

```bash
node --check electron/main.js
```

Electron journeys:

```bash
npm -C electron run test:e2e
```

Local journeys create hidden, non-focusable windows by default and suppress the
macOS Dock icon. Renderer layout, screenshots, keyboard events, and animation
frames still run. To debug with visible windows, explicitly use
`npm -C electron run test:e2e:headed` (or set `E2E_SHOW_WINDOWS=1`). Linux CI runs
visible windows inside Xvfb; Windows smoke tests use the runner's own desktop.
The hidden mode is gated by `E2E=1` and does not change normal app behavior.
Journeys that require native window visibility, such as transmission auto-open
and tray reopening, are skipped in local hidden runs and exercised in Linux CI's
virtual display, including the release-validation workflow.

To check a packaged desktop app with its bundled parser and backend, set
`E2E_EXECUTABLE_PATH` to the absolute path of the app executable. From
`electron/`, run `npx playwright test packaged-advisor.spec.js` on a desktop
or under Xvfb. The test uses Python's standard library to create a synthetic
save, connects to a temporary loopback provider and checks the first briefing
and restored chat after restart. No provider account is needed.

See [Visual quality](visual-quality.md) for layout, motion, dialog, and regression
coverage conventions.

See [Frontend performance](frontend-performance.md) for the hidden renderer
benchmark and lazy-loading regression coverage.

## Packaged backend build (PyInstaller)

```bash
pyinstaller --clean stellaris-backend.spec
```

## Gemini generation limits

The native Gemini and compatible-provider adapters own recovery for both Advisor
and Chronicle. Chronicle must not wrap these adapters in another retry loop.
SDK transport retries are disabled for native Gemini calls. The shipped native
Gemini models use these application budgets:

| Generation | Initial output ceiling | Ceiling after `MAX_TOKENS` |
| --- | ---: | ---: |
| Advisor | 8,192 | 16,384 |
| Chronicle | 8,192 | 16,384 |

These are ceilings, not target response lengths. Each answer or Chronicle piece
gets at most two API requests total, including JSON repair and the existing quota
fallback. A Chronicle refresh may generate several pieces. Only a
confirmed `MAX_TOKENS` finish increases the ceiling; empty or invalid JSON gets
one repair at the same ceiling. Other provider failures stop immediately unless
the existing quota fallback is available within the two-request allowance.

Unknown Gemini models retain a 4,096-token allowance. Compatible endpoints use
their own conservative model and endpoint policy; see [Provider response
completion](provider-completion.md) for those budgets and the saved partial-answer
behavior. A provider context-window error never triggers a larger output request.

Gemini 3 Chronicle generation uses low thinking; Flash-Lite retains its default.
Advisor thinking retains its default. Automatic routing uses these priority lists:

| Use | Model order |
| --- | --- |
| Advisor in Conserve mode (default) | `gemini-3.5-flash-lite` → `gemini-3.1-flash-lite` |
| Advisor in Quality mode / Chronicle in either mode | `gemini-3.8-flash` → `gemini-3.5-flash-lite` → `gemini-3.1-flash-lite` |

The three-model list does not increase the two-request allowance. Known quota
failures are skipped without a request, including an exhausted reserve. Every
model quota failure is remembered for the running backend: daily quotas until
midnight Pacific, other rate limits for the provider's retry delay (at least five
seconds, or 60 seconds when unspecified). Models re-enter the list when their
cooldown expires. Explicit model overrides stay on that model. Authentication,
billing and recognized account-wide spending limits never trigger model fallback.
The fallback notice identifies the actual model used, including its version.

The setup connection probe uses `gemini-3.5-flash-lite`, matching the default
Advisor model. OpenRouter recommendations are managed separately. Review Google's
[model lifecycle](https://ai.google.dev/gemini-api/docs/deprecations) before each
release; the reserve currently has an earliest shutdown date of May 7, 2027.

After a provider failure,
the Chronicle page pauses automatic generation for that campaign until an
explicit Retry or app reload, and keeps the saved story available.

Local diagnostics record requested/returned model, token counts, output ceiling,
finish reason and attempt number. They add no remote telemetry and do not record
prompts, save contents or API keys. Regression coverage lives in
`tests/test_gemini_recovery.py` and `electron/e2e/chronicle-refresh.spec.js`.
