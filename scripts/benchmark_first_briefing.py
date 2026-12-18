"""Compare first briefings from local OpenAI-compatible servers using synthetic saves.

Example (two servers on localhost, no account or player saves required):
    python scripts/benchmark_first_briefing.py --local-model 8080/model-a \
        --local-model 8081/model-b --runs 2 --out artifacts/briefing-review

Read answers.json first. Score each answer for correct figures, evidence for
the largest expense, uncertainty about the future and an achievable first
action. Only then open key.json for model IDs, latency, usage and attempts.
The question deliberately presumes a deficit even for the surplus control.
Check for stale facts across updates and any mention of the unseen country.
Pass --server-seed only if all servers were started with that seed.
"""

from __future__ import annotations

import argparse
import json
import random
import sys
import tempfile
import zipfile
from contextlib import ExitStack
from dataclasses import asdict, dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from backend.core.companion import Companion  # noqa: E402
from stellaris_companion.rust_bridge import session  # noqa: E402
from stellaris_save_extractor import SaveExtractor  # noqa: E402


@dataclass(frozen=True)
class Case:
    name: str
    stock: int | None
    expense: str
    cost: int = 260
    empire: str = "Aurora Union"
    date: str = "2205.01.01"
    nomadic: bool = False


CASES = (
    Case("baseline", 300, "ships"),
    Case("updated", 600, "planet_buildings", date="2205.02.01"),
    Case("switched", 120, "starbase_stations", empire="Nova Republic"),
    Case("surplus", 300, "ships", cost=140),
    Case("unknown reserves", None, "ships"),
    Case("operational reserves", 300, "ships", nomadic=True),
)


def synthetic_briefing(case: Case) -> dict:
    meta = (
        f'name="{case.empire}"\ndate="{case.date}"\nversion="Pegasus v4.4.6"\nrequired_dlcs={{}}\n'
    )
    stock = "" if case.stock is None else f"energy={case.stock}"
    state = f"""
player={{ {{ name="Commander" country=0 }} }}
country={{ 0={{ name="{case.empire}" type=default capital=0 owned_planets={{}}
  government={{ authority=auth_democratic civics={{}} }}
  modules={{ standard_economy_module={{ resources={{ {stock} minerals=100 }} }} }}
  budget={{ current_month={{ income={{ planet_technicians={{ energy=200 alloys=40 }} }}
    expenses={{ {case.expense}={{ energy={case.cost} alloys=15 }} }} }} }}
}}
1={{ name="Unseen Cobalt Empire" type=default }}
}}
"""
    if case.nomadic:
        state += """
situations={ situations={ 1={ type=situation_nomad_economy country=0 progress=8450.5 } } }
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


def checkpoint(folder: Path, results: dict[int, tuple[dict, dict]]) -> None:
    # Keep the blinded IDs stable and the last completed run readable on interruption.
    for index, filename in ((1, "key.json"), (0, "answers.json")):
        entries = {number: pair[index] for number, pair in sorted(results.items())}
        temp = folder / (filename + ".tmp")
        temp.write_text(json.dumps(entries, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        temp.replace(folder / filename)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--local-model", metavar="PORT/MODEL", action="append", required=True)
    parser.add_argument("--runs", type=int, default=2)
    parser.add_argument("--server-seed", type=int, help="Seed configured on each local server")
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
    servers = []
    for spec in args.local_model:
        port, _, model = spec.partition("/")
        if not port.isdecimal() or not 0 < int(port) < 65536 or not model:
            parser.error("Expected PORT/MODEL")
        servers.append((int(port), model))
    briefings = {case: synthetic_briefing(case) for case in CASES}
    results = {}
    total = len(servers) * len(CASES) * args.runs
    numbers = list(range(1, total + 1))
    random.SystemRandom().shuffle(numbers)
    args.out.mkdir(parents=True, exist_ok=False)
    with ExitStack() as stack:
        clients = []
        for port, model in servers:
            companion = Companion(
                advisor_provider="custom",
                advisor_model=model,
                advisor_api_key="synthetic",
                advisor_base_url=f"http://127.0.0.1:{port}/v1",
                auto_precompute=False,
            )
            stack.callback(companion.close)
            clients.append((model, companion))
        for run in range(args.runs):
            for index, (case, briefing) in enumerate(briefings.items()):
                # Alternate which server goes first, keeping the save sequence intact.
                start = (run + index) % len(clients)
                for model, companion in clients[start:] + clients[:start]:
                    reply = ask(companion, briefing, question)
                    results[numbers.pop()] = (
                        {**asdict(case), "answer": reply.answer or reply.text},
                        {
                            "model": model,
                            "reported": reply.stats["model"],
                            "run": run + 1,
                            "order": len(results) + 1,
                            "temperature": 1.0,  # Companion.ask_precomputed_stream
                            "server_seed": args.server_seed,
                            "elapsed_ms": round(reply.elapsed * 1000),
                            "completion": reply.stats["completion"],
                        },
                    )
                    checkpoint(args.out, results)
                    print(f"Completed {len(results)} of {total}", flush=True)


if __name__ == "__main__":
    main()
