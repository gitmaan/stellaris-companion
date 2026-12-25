# Patch Notes System

How the advisor stays accurate across Stellaris versions.

## The Problem

Stellaris 4.0 "Phoenix" overhauled nearly every core system. Population scaled by 100x, Trade replaced Energy as the market currency, the strata hierarchy was renamed, and workforce math changed from 1:1 to 100:1. The LLM advisor (Gemini 3 Flash) was trained on pre-4.0 data, so without correction it gives confidently wrong answers — calling 94,000 pops "physically impossible" or telling players that one pop fills one job.

Patch notes injected into the system prompt fix this. They give the model ground-truth facts about how mechanics actually work in the player's game version.

## How It Works

Each major Stellaris version has a corresponding source file in `patches/`:

```
patches/
  4.0.md   Stellaris 4.0 "Phoenix"
  4.1.md   Stellaris 4.1 "Lyra"
  4.2.md   Stellaris 4.2 "Corvus"
  4.3.md   Stellaris 4.3 "Cetus"
  4.4.md   Stellaris 4.4 "Pegasus"
  4.5.md   Stellaris 4.5 "Cygnus" release-note coverage
  4.5.1.md Cygnus hotfix coverage
  4.5.2.md Cygnus policy, economy, and ascension corrections
  4.5.3.md Cygnus specialization, ethics stacking, and colonization updates
  4.6.md   Stellaris 4.6 "Corona Borealis" & Willpower release-note coverage
  4.6.1.md Corona Borealis balance and Cryo-Pod updates
  4.6.2.md Corona Borealis Surplus policy, civic, and Nomad updates
  snapshots/
    4.4.6.md compiled current-state Pegasus snapshot
```

When Advisor or Chronicle builds a prompt, the shared resolver reads the game version from the save. For a version with a compiled snapshot, it loads an eligible snapshot and applicable hotfix overlays. For 4.5, the Pop Group redesign makes the 4.4.6 snapshot unsafe to carry forward, so the resolver loads only the `4.5.x` files, extended by `4.6.x`, through the save's version. They hold release-note changes plus the foundations that could be sourced again for 4.5 to 4.6.2. It labels this coverage partial until a full current-state snapshot has been checked against shipped game data. Future snapshots do not relax the boundary for earlier saves. Unknown newer release lines receive no older mechanics pack.

Advisor selects relevant sections using headings, bold rule labels, and body text; Chronicle receives the full pack. MCP Advisor Briefing returns the same Advisor knowledge with coverage metadata, outside briefing truncation. Explicit `supersedes-rule` comments replace individual older rules before selection; see `patches/README.md` for the authoring contract.

HTML comments are stripped during loading. Markdown headers remain in the model context to group related mechanics.

## Content Format

We A/B tested two formatting approaches with 15 adversarial test cases and live Gemini 3 Flash API calls:

| Approach | Format | Score | Tokens |
|----------|--------|-------|--------|
| Baseline | No patch notes | 3/13 pass | ~219 |
| A: Compact bullets | Terse bullets (4.3 style) | 10/13 pass | ~2,041 |
| **B: Structured tables** | **Reference tables + bullets** | **12/13 pass** | **~1,550** |

Structured tables won on both accuracy and token efficiency. Tables give the model a lookup structure for key numbers ("is 94k pops normal?" maps to a table row) and compartmentalize information so mechanics don't leak into unrelated questions.

The test script is at `scripts/experiments/patch_notes_stress.py`. It runs standalone Gemini API calls with crafted system prompts and collects responses for manual review.

### Format by file

**4.0.md** uses reference tables for the fundamental system overhaul — the numbers the model needs to anchor on:

- Pop Scale (empire start through late-game benchmarks)
- Workforce Conversion (pops per job, job efficiency)
- Strata Hierarchy (Elites/Specialist/Worker/Civilian)
- Trade System (market currency, deficit mechanics, ship upkeep)
- District Specializations (slot counts, jobs per slot)

Below the tables, standard bullets cover other 4.0 mechanics (growth, colonies, zones, MegaCorp, Empire Focus).

**4.1.md and 4.2.md** use terse bullets only, since they're incremental changes building on the 4.0 baseline.

**`snapshots/4.3.md`** is a compiled current-state sheet. It keeps the still-true 4.0 fundamentals, folds in relevant 4.1-4.3.5 mechanics, removes superseded facts, and trims low-value patch noise. This keeps the prompt cumulative without paying for repeated legacy text every advisor call.

### Writing rules

All patch files follow the same conventions:

- **Present-tense facts only.** Avoid change-history language ("used to", "was changed", "patch"). The model should present mechanics as how the game works.
- **Parenthetical strategic implications** at the end of bullets where useful, e.g. "(Early colonies require military protection.)"
- **Concrete numbers inline.** Don't say "a lot of pops" — say "80,000-120,000 pops."
- **Section headers by gameplay domain** (`### Population & Growth`, `### Trade & Logistics`, etc.) so the model can keep related rules together.

## Content Selection

Not everything from official patch notes belongs here. The advisor needs mechanics that affect strategic advice, not every balance tweak.

**Tier 1 (must include):** System-level changes that cause wrong advice without correction. Pop scaling, workforce math, market currency, strata names.

**Tier 2 (should include):** Mechanics the advisor might reference in strategy. Colony development time, MegaCorp branch offices, trade deficit cascading, district specialization slots.

**Tier 3 (usually skip):** Cosmetic changes, performance changes, modding fields, UI wording, and isolated fixes that do not change advice. Include balance numbers when they materially change a decision, such as upkeep or an economy-wide Job Efficiency penalty.

## Adding a New Patch Version

1. Create `patches/{major}.{minor}.md` with the `# Stellaris X.Y "Name" Game Mechanics` header and `<!-- LLM-transformed -->` comment.
2. Audit the official notes into Tier 1 / Tier 2 / Tier 3 buckets. Keep only mechanics that materially change advice, common terminology, or high-frequency user questions.
3. Write present-tense facts covering Tier 1 and Tier 2 content. Use terse bullets unless the patch introduces a fundamental system overhaul (in which case, reference tables).
4. If the cumulative prompt is getting too large or the release is a major rebalance, create or refresh `patches/snapshots/{major}.{minor}.md` as a compiled current-state snapshot.
5. Run the stress tests against the target version:
   - `PYTHONPATH=. python3 scripts/experiments/patch_notes_stress.py --version "Cetus v4.3.0" --hypothesis raw`
   - `PYTHONPATH=. python3 scripts/experiments/patch_notes_stress.py --version "Cetus v4.3.0" --hypothesis real`
   - `PYTHONPATH=. python3 scripts/experiments/patch_notes_stress.py --version "Cetus v4.3.0" --hypothesis real --test-name naval_cap_corvette_43`
6. Check that unrelated questions (fleet comp, federation mechanics, lore) don't leak the new content, and compare raw cumulative vs compiled snapshot answers before shipping.

## Sources

Patch file content is compiled from:

- Official Stellaris patch notes (Paradox Interactive)
- Dev Diaries on Steam and Paradox Forums
- Stellaris Wiki patch pages
- Community guides (e.g. Paradox Forums economy threads)
- Hotfix patch notes (4.0.13, 4.1.5, 4.2.2-4.2.4, 4.3.1-4.3.5)
