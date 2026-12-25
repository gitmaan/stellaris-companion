# Stellaris LLM Companion

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Rust CI](https://github.com/gitmaan/stellaris-companion/actions/workflows/rust-parser.yml/badge.svg)](https://github.com/gitmaan/stellaris-companion/actions/workflows/rust-parser.yml)
[![Python CI](https://github.com/gitmaan/stellaris-companion/actions/workflows/python.yml/badge.svg)](https://github.com/gitmaan/stellaris-companion/actions/workflows/python.yml)

Ask your AI advisor what to do next. Companion reads your Stellaris saves, tracks changes across your campaign and turns your history into a Chronicle.

**[Download Stellaris Companion for Windows, macOS or Linux](https://github.com/gitmaan/stellaris-companion/releases/latest)**

Under **Assets**, choose the Windows `.exe`, macOS `.dmg` (Apple silicon or Intel) or Linux `.AppImage`. You don’t need developer tools or a separate Companion account.

## Ask your first question

1. Open Companion and choose **Continue with ChatGPT**. Sign in through your browser and allow plan usage. Eligible accounts can use Advisor and Chronicle without an API key. [Other ways to connect](#connect-your-ai-provider) include OpenRouter and local models.
2. Companion looks for saves while you sign in. Check the latest filename. Choose **Show full location** to verify the folder or **Choose another folder** to change it. If you haven't saved a game yet, create a save in Stellaris and scan again.
3. In **Advisor**, choose **Get my first briefing** for three priorities based on your campaign. You can also type a question such as **“What should I prioritise over the next ten years, and why?”**

Your save file stays on your computer. Your chosen AI provider receives your question and relevant campaign details. [How your data is used](#privacy-plain-english).

![Stellaris Companion Hero Screenshot](docs/images/hero-screenshot.jpeg)

## Why use it

- **Strategic advice**: Military, economy, diplomacy, leaders, planets, tech, and more.
- **Chronicle mode**: Turn your campaign into a narrative history with chaptered events.
- **Local AI app access**: Use the MCP Relay to bring your current campaign context into Claude Desktop, Codex, and other MCP-compatible clients.
- **In-game workflow**: Open a floating Advisor with a shortcut while playing in a window or borderless mode.
- **Privacy-first architecture**: Saves stay local. Connect your ChatGPT account or bring your own provider.

## Connect your AI provider

To use your ChatGPT plan, choose **Continue with ChatGPT** during onboarding, or choose
**Config → Chat in Companion → ChatGPT**. Finish signing in with OpenAI in your browser.
The app chooses GPT-6.1 Terra when available, checks the connection, and saves it automatically.
The connection powers both Advisor and Chronicle. No API key is needed.

Change the **ChatGPT model** directly beneath the Advisor input, in Chronicle, or in
Config. Terra is marked **Recommended**, Luna **Lower usage**, and the remaining available
models appear under **More models**. Your choice is saved per account and applies to both Advisor and
Chronicle on the next request, without interrupting a reply. Terra, Luna, and Sol use low
reasoning for Advisor and medium for Chronicle. Existing model choices are preserved.
**Manage usage** opens ChatGPT settings to review plan and app limits. Account controls
are under **Account options**. Credentials stay in the desktop main process and use the
operating system's protected storage; without protected storage, the connection lasts only
for the current session. Access depends on account and workspace eligibility during the
[OpenAI preview](https://developers.openai.com/siwc/token-sharing-open-source).

Choose **OpenRouter → Sign in and use a free model** during setup to skip picking a model. Companion checks for an available free text model with at least 32K context. If none qualifies, setup stops without trying a paid model. Provider limits apply. This option sets Chronicle updates to manual so you can choose when to spend requests.

To change providers later, open **Config → Chat in Companion**.

- **Gemini:** create a key in [Google AI Studio](https://aistudio.google.com/app/apikey), paste it, and choose **Check and save**. Model selection is automatic. If your key lists neither stable Flash nor Flash-Lite, Companion can use Gemini 4 Hydrogen. Google’s pricing and usage limits apply.
- **DeepSeek:** choose **Online provider → DeepSeek** (or **DeepSeek** during onboarding), create an API key on the [DeepSeek platform](https://platform.deepseek.com/api_keys), and paste it. First-run setup checks DeepSeek Flash when available. Choose a model yourself to use another option. In Config, choose **Check and save**.
- **OpenRouter:** choose **Online provider**, connect in your browser, select a model, and choose **Check and save**. Check the listed prices when available. Provider credits may be required.
- **Ollama or LM Studio:** start the local app, load a model, and enable its server. Choose **On this device**, find models, select one, and choose **Check and save**.
- **Custom:** enter a compatible API URL and optional key under **Online provider**. Advanced settings accept a model ID directly.

The selected provider powers both Advisor and Chronicle. Setup checks use a small sample request without campaign data. For local models, use a context window of at least 32K tokens for full campaign briefings.

To use an existing AI app, choose **Connect your AI app** to open **MCP Relay** and follow the [connection guide](docs/local-mcp.md). No API key is needed in Companion for this route. The built-in Advisor and automatic Chronicle generation require a provider; your connected app can help draft and save Chronicle entries.

## What you can ask

- "Give me a strategic briefing"
- "Who should I be worried about right now?"
- "What is hurting my economy?"
- "Should I push alloys or research this decade?"
- "How strong is my military compared to neighbors?"
- "Which tech path gives me the biggest edge next?"

## Core Features

- **Fast Chat**: Uses a precomputed complete briefing JSON (no tool-calling loop).
- **Deep Extraction Coverage**: Military, economy, diplomacy, leaders, planets, starbases, technology.
- **Dynamic Personality**: Advisor tone adapts to ethics, government, and civics.
- **History Tracking**: SQLite snapshots detect change between saves.
- **Chronicle**: AI-generated chaptered narrative from your campaign history.
- **Auto Save Detection**: Finds your newest save automatically.
- **MCP Relay**: Connect Claude Desktop, Claude Code, Codex, Cursor, LM Studio, and other MCP-compatible local AI apps to the latest campaign context.
- **Discord Integration**: Use `/ask` in a connected Discord channel.

## Privacy (Plain English)

- **Your `.sav` files stay on your machine.**
- **Local processing by default**: parsing, extraction, and history storage are local.
- **Real in-game names, read locally**: when Stellaris is installed on the same machine, the app reads the game's own text files so buildings, traditions, technologies and the rest are called what your game calls them, in your game's language and with your mods. Nothing is copied; only the names of things in your campaign travel with the extracted context.
- **What leaves your machine**: Advisor questions, Chronicle prompts, and extracted game context are sent to the provider and model you select. Ollama and LM Studio connect through local loopback addresses by default, but Ollama cloud models process prompts remotely. Gemini, ChatGPT, DeepSeek, OpenRouter, and custom remote endpoints receive that context over the network. When Gemini picks the model automatically, or you chose a **Latest stable** model, the app also asks that provider for its list of models. This starts when you begin typing a question, and contains no question or campaign data.
- **One selected AI provider**: The same provider and model power Advisor and in-app Chronicle generation; existing Chronicle chapters remain readable when that provider is offline.
- **MCP client access**: configured local AI apps can read the extracted campaign cache through the MCP Relay.
- **Chronicle write-back**: MCP clients can save Chronicle edits only through explicit Chronicle save/update tools, and those edits stay in the local Chronicle cache.
- **Discord relay scope**: relay forwards `/ask` requests/responses between Discord and your local app.
- **Issue reports are opt-in**: you review what is included before submitting.

## Optional: Local AI Apps / MCP Relay

Stellaris Companion can expose your current campaign context to local AI apps through the Model Context Protocol (MCP). This lets tools like Claude Desktop, Claude Code, Codex, Cursor, LM Studio, and other MCP-compatible clients answer questions using the same local campaign archive as the desktop app.

What the MCP Relay provides:

- **Advisor context**: active campaign status, strategic briefings, economy, military, diplomacy, territory, technology, and recent events.
- **Chronicle context**: saved Chronicle chapters and source material for drafting new campaign prose.
- **Chronicle save-back tools**: optional local save/update/create/undo actions for Chronicle text after you explicitly ask the AI client to save changes back to Stellaris Companion.

Setup:

1. During onboarding or in **Config**, choose **Connect your AI app**. Select your save folder and check that your campaign is ready.
2. Choose **Claude Desktop**, **ChatGPT desktop**, or **Cursor**, then select **Add to…**. Existing app connections are preserved.
3. Open or restart your AI app, start a new chat, and paste a question using **Copy question**.

Keep Companion open while you play. Your AI app's plan and usage limits apply. ChatGPT desktop and Codex on the same computer share the connection; ChatGPT web uses a different setup. Manual configuration and troubleshooting are under **Advanced MCP setup**.

The MCP Relay reads the app's local campaign cache without exposing provider API keys or raw save files. It checks edits against the latest Chronicle to prevent overwrites and supports undoing the latest external edit. See [local MCP integration](docs/local-mcp.md) for details.

## Ask Advisor while playing

In **Config → Window & Shortcuts**, try the compact window, then choose **Compact window** under **Ask Advisor opens**. Choose an optional Ask shortcut or use **Ask Advisor** from the tray. Full chat remains the default.

Type a question and press Enter to send. Shift+Enter adds a line. Escape hides the window and keeps your draft. Pin keeps it open when you return to the game. Stop cancels a reply. The expand button returns to the same conversation in Companion.

Answers use the latest analysed save. No screen capture is involved. The panel is a desktop window. Try windowed or borderless mode if fullscreen covers it. Window stacking and global shortcuts depend on the desktop. Pinned answers may be visible on stream.

## Optional Discord setup

1. Open the Electron app and go to **Config**.
2. Click **CONNECT DISCORD** and authorize in your browser.
3. Click **INVITE BOT** to add `/ask` to your server (first time only).
4. In a channel where the bot is available, try the following commands.

```text
/ask Should I attack the fallen empire?
/ask What's my economy looking like?
/ask Who should I be worried about?
```

The Electron app must be running for Discord commands to work.

For relay self-hosting and maintainer setup, see `cloudflare/README.md`.

## Save File Locations

Auto-detected defaults:

- **macOS**: `~/Documents/Paradox Interactive/Stellaris/save games/`
- **Linux (Steam)**: `~/.local/share/Paradox Interactive/Stellaris/save games/`
- **Linux (Flatpak Steam)**: `~/.var/app/com.valvesoftware.Steam/.local/share/Paradox Interactive/Stellaris/save games/`
- **Windows**: `Documents\\Paradox Interactive\\Stellaris\\save games\\`

You can always override the folder in **Config**.

For GeForce Now / cloud gaming, download your `.sav` from Steam Remote Storage and point **Config** -> **DATA INGESTION** -> **BROWSE** to that folder.

## How It Works

For in-app chat and Discord:

```text
User Question
     |
     v
Selected AI provider + empire-specific personality
     |
     v
Complete Briefing JSON (precomputed + cached)
     |
     v
Strategic response
```

The MCP Relay is different: Stellaris Companion exposes structured local campaign context, and the connected MCP client generates the response in its own chat UI.

Main interfaces:

- **Electron app**: primary UI for chat, chronicle, history, settings.
- **MCP Relay**: local context bridge for Claude Desktop, Codex, and other MCP-compatible AI apps.
- **Discord**: in-game `/ask` routed through Cloudflare relay to your local app.

## Perspective & Spoilers

The AI is told what your empire knows. Before a briefing reaches the Advisor or
the Chronicle, the companion removes the empires you haven't met: their names,
relations, treaties, species and the espionage aimed at them, and the Galactic
Market host if it is one of them. Fallen Empires stay hidden until you meet them,
and leviathan rewards and the galaxy-wide species summary are left out. Empires on
your border are included before first contact, since you can see their borders on
the map, but under a placeholder instead of their name.

Some galaxy-wide context is kept, such as the state of an endgame crisis, so the AI
can occasionally mention something before you would notice it in the game. The
filtering covers what the AI receives; it cannot stop a model from guessing.

## Rust Parser (`stellaris-parser`)

The Rust parser is required. It is built on [jomini](https://crates.io/crates/jomini) and is significantly faster than regex-style parsing for large saves.

Pre-built binaries are published via [GitHub Releases](https://github.com/gitmaan/stellaris-companion/releases). The local `bin/` directory is used for packaging/manual placement.

Build from source:

```bash
cd stellaris-parser
cargo build --release
# Binary: stellaris-parser/target/release/stellaris-parser
```

Example CLI usage:

```bash
./stellaris-parser/target/release/stellaris-parser extract-save test_save.sav --sections meta,galaxy --output -
./stellaris-parser/target/release/stellaris-parser iter-save test_save.sav --section country --format jsonl
```

Python integration is automatic via `stellaris_companion.rust_bridge`.

## Development

[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/downloads/)
[![Rust](https://img.shields.io/badge/rust-required-orange.svg)](https://rustup.rs/)

### Requirements

- **Python 3.10+**
- **Rust toolchain** (required for `stellaris-parser`)
- **Node.js 22.12+** (for Electron app)

### Run from source

```bash
cd ~/stellaris-companion

# Python deps (declared in pyproject.toml, versions locked in requirements/constraints.txt)
python3 -m venv venv
source venv/bin/activate
pip install -c requirements/constraints.txt .

# Build Rust parser (required)
cd stellaris-parser && cargo build --release && cd ..

# Install Electron deps
npm -C electron install
npm -C electron/renderer install

# Run backend + desktop app
./dev.sh
```

For Gemini development, set `GOOGLE_API_KEY` in `.env` or use the same setup screen.

Helpful docs:

- `docs/architecture.md` - Three-process architecture overview
- `docs/ipc-contract.md` - IPC response envelope specification
- `docs/dev-workflow.md` - Development workflow guide
- `docs/RUST_PARSER_ARCHITECTURE.md` - Rust parser CLI + session IPC contract

Useful commands:

```bash
ruff check .
ruff format --check .
pytest tests/ -v --tb=short
npm -C electron/renderer run build
```

## Project Structure

```text
stellaris-companion/
├── electron/                     # Desktop app (React + Electron)
├── backend/                      # Python backend (FastAPI)
├── cloudflare/                   # Discord relay worker
├── workers/stellaris-feedback/   # Feedback service ownership and API documentation
├── stellaris_companion/          # Shared Python runtime package
├── stellaris_save_extractor/     # Extraction logic and domains
├── stellaris-parser/             # Rust parser
├── scripts/                      # Build/dev scripts
├── docs/                         # Architecture docs
├── tests/                        # Test suite
└── pyproject.toml
```

## Current Contribution Focus

For upcoming releases, we are prioritizing:

- DLC coverage and correctness across Stellaris content
- Cross-platform reliability, with extra focus on Windows and Linux
- Stability and polish of existing features (bug fixes, regressions, docs/tests)

New feature work is temporarily de-prioritized unless it unblocks a critical bug or platform reliability issue.

## Contributing

See `CONTRIBUTING.md`.

## License

MIT
