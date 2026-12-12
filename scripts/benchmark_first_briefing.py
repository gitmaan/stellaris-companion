"""Compare first briefings from local OpenAI-compatible servers using synthetic saves.

Example (two servers on localhost, no account or player saves required):
    python scripts/benchmark_first_briefing.py --local-model 8080/model-a \
        --local-model 8081/model-b --runs 2 --out artifacts/briefing-review

Read answers.json first. Score each answer for correct figures, evidence for
the largest expense, uncertainty about the future and an achievable first
action. Only then open key.json for model IDs, latency, usage and attempts.
"""

from __future__ import annotations

import argparse
import json
import random
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from backend.core.companion import Companion  # noqa: E402
from stellaris_companion.rust_bridge import session  # noqa: E402
from stellaris_save_extractor import SaveExtractor  # noqa: E402


def synthetic_briefing(stock: int, category: str) -> dict:
    meta = 'name="Aurora Union"\ndate="2205.01.01"\nversion="Pegasus v4.4.6"\nrequired_dlcs={}\n'
    state = f"""
player={{ {{ name="Commander" country=0 }} }}
country={{ 0={{ name="Aurora Union" type=default capital=0 owned_planets={{}}
  government={{ authority=auth_democratic civics={{}} }}
  modules={{ standard_economy_module={{ resources={{ energy={stock} minerals=100 }} }} }}
  budget={{ current_month={{ income={{ planet_jobs={{ energy=200 alloys=40 }} }}
    expenses={{ {category}={{ energy=260 alloys=15 }} }} }} }}
}} }}
"""
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "synthetic.sav"
        with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("meta", meta)
            archive.writestr("gamestate", meta + state)
        with session(path):
            return SaveExtractor(path).get_complete_briefing()


def ask(companion: Companion, briefing: dict, question: str):
    companion.apply_precomputed_briefing(
        save_path=None,
        briefing_json=json.dumps(briefing),
        game_date=briefing["meta"]["date"],
        identity=briefing["identity"],
        situation=briefing["situation"],
        metadata=briefing["meta"],
    )
    for event in companion.ask_precomputed_stream(
        question=question,
        session_key="benchmark",
        persist_memory=False,
        record_conversation=False,
    ):
        if event["type"] == "done":
            return event["reply"]
    raise RuntimeError("The server did not complete its reply")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--local-model", metavar="PORT/MODEL", action="append", required=True)
    parser.add_argument("--runs", type=int, default=2)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    if args.runs < 1:
        parser.error("runs must be positive")
    prompts = json.loads(
        (ROOT / "electron/renderer/i18n/locales/en/common.json").read_text(encoding="utf-8")
    )
    question = (
        prompts["onboarding"]["slim"]["priorities"]
        + " "
        + prompts["chat"]["suggestions"]["live"]["deficit"].replace("{{resources}}", "Energy")
    )
    cases = [(300, "ships"), (600, "buildings")]
    briefings = {case: synthetic_briefing(*case) for case in cases}
    results = []
    args.out.mkdir(parents=True, exist_ok=False)
    for spec in args.local_model:
        port, _, model = spec.partition("/")
        if not port.isdecimal() or not 0 < int(port) < 65536 or not model:
            parser.error("Expected PORT/MODEL")
        companion = Companion(
            advisor_provider="custom",
            advisor_model=model,
            advisor_api_key="synthetic",
            advisor_base_url=f"http://127.0.0.1:{int(port)}/v1",
            auto_precompute=False,
        )
        try:
            for run in range(args.runs):
                for (stock, category), briefing in briefings.items():
                    reply = ask(companion, briefing, question)
                    results.append(
                        (
                            {
                                "stock": stock,
                                "expense": category,
                                "answer": reply.answer or reply.text,
                            },
                            {
                                "model": model,
                                "reported": reply.stats["model"],
                                "run": run + 1,
                                "elapsed_ms": round(reply.elapsed * 1000),
                                "completion": reply.stats["completion"],
                            },
                        )
                    )
                    print(
                        f"Completed {len(results)} of {len(args.local_model) * len(cases) * args.runs}",
                        flush=True,
                    )
        finally:
            companion.close()

    random.SystemRandom().shuffle(results)
    for index, filename in enumerate(("answers.json", "key.json")):
        entries = {str(i): pair[index] for i, pair in enumerate(results, 1)}
        (args.out / filename).write_text(
            json.dumps(entries, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )


if __name__ == "__main__":
    main()
