"""MatchMind evaluation with the real model (Nebius Token Factory or Microsoft Foundry).

Runs the full five-agent workflow over a grid of questions, minutes and matches and measures
how often the model's takes survive the Skeptic, how often the grounding guard blocks the
model's answer, how often calls fail over to rules, and how long answers take.

Run from the repo root, with backend/.env holding your key:
    python eval_live.py            # 90 questions (about 15-30 minutes)
    python eval_live.py --n 30     # quicker trial run
    python eval_live.py --offline  # no model, rule-based agents only (free)
Writes a summary to the screen and every answer to eval_live_results.json.
"""
import argparse, asyncio, collections, json, random, statistics, sys, time
from pathlib import Path

BACKEND = Path(__file__).resolve().parent / "backend"
sys.path.insert(0, str(BACKEND))
from dotenv import load_dotenv                    # noqa: E402
load_dotenv(BACKEND / ".env")
from app.agents.llm import model_client           # noqa: E402
from app.agents.workflow import run_analysis      # noqa: E402
from app.synthetic import MATCHES                 # noqa: E402

MINUTES = [20, 35, 50, 65, 80, 90]
TEMPLATES = [
    "Who is on top right now?",
    "Why did {home} lose control after 60?",
    "Why did {away} lose control after 60?",
    "Are {home} pressing more since half-time?",
    "Is {away} creating more chances than {home}?",
    "Has {home} stopped passing well in the last 15 minutes?",
    "Did {away} dominate possession in the first half?",
    "Why are {home} losing the ball so much?",
    "Who has been more dangerous since the 30th minute?",
    "",
]
MODES = ["fan", "analyst", "simple"]
PUNDIT_FAILED = "Model call failed, using rule-based takes"
GUARD_BLOCKED = "Grounding guard blocked the model's draft"
NARRATOR_FAILED = "Model call failed, using the template"


def grid(n: int) -> list[tuple[str, int, str, str]]:
    rng = random.Random(7)
    jobs = []
    for match_id, spec in MATCHES.items():
        names = {k: v["name"] for k, v in spec.teams.items()}
        for minute in MINUTES:
            for template in TEMPLATES:
                jobs.append((match_id, minute, template.format(**names), rng.choice(MODES)))
    rng.shuffle(jobs)
    return jobs[:n]


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--n", type=int, default=90, help="how many questions to run")
    parser.add_argument("--offline", action="store_true", help="rule-based agents only, no model")
    parser.add_argument("--parallel", type=int, default=3, help="questions in flight at once")
    args = parser.parse_args()

    client, provider = (None, "offline") if args.offline else model_client()
    if client is None and not args.offline:
        sys.exit("No model key found in backend/.env (NEBIUS_API_KEY or AZURE_OPENAI_*). "
                 "Add it, or use --offline.")
    print(f"Provider: {provider}. Running {args.n} questions...", flush=True)

    gate = asyncio.Semaphore(args.parallel)
    done = 0

    async def one(match_id, minute, question, mode):
        nonlocal done
        async with gate:
            t0 = time.perf_counter()
            try:
                result = await run_analysis(minute, mode, "home", question, client=client,
                                            provider=provider, match=match_id)
            except Exception as exc:  # count it rather than stop the whole run
                result = {"crashed": f"{type(exc).__name__}: {exc}", "claims": [], "trace": []}
            seconds = time.perf_counter() - t0
        done += 1
        if done % 10 == 0:
            print(f"  {done}/{args.n} done", flush=True)
        return {"match": match_id, "minute": minute, "question": question, "mode": mode,
                "seconds": round(seconds, 2), **result}

    started = time.perf_counter()
    results = await asyncio.gather(*(one(*job) for job in grid(args.n)))
    wall = time.perf_counter() - started

    model_verdicts, premise_verdicts = collections.Counter(), collections.Counter()
    pundit_failed = guard_blocked = narrator_failed = narrator_model = rethinks = 0
    busted_examples = []
    for r in results:
        actions = [step["action"] for step in r["trace"]]
        pundit_on_model = PUNDIT_FAILED not in actions and r.get("engine") != "offline"
        pundit_failed += PUNDIT_FAILED in actions
        guard_blocked += GUARD_BLOCKED in actions
        narrator_failed += NARRATOR_FAILED in actions
        narrator_model += r.get("narrative_source") == "model"
        rethinks += r.get("rounds", 0) > 0
        for c in r["claims"]:
            if c.get("premise"):
                premise_verdicts[c["verdict"]] += 1
            elif pundit_on_model or args.offline:
                model_verdicts[c["verdict"]] += 1
                if c["verdict"] == "rejected" and len(busted_examples) < 8:
                    busted_examples.append({"take": c["text"], "data": c.get("finding", "")})

    takes = sum(model_verdicts.values()) or 1
    seconds = sorted(r["seconds"] for r in results)
    summary = {
        "provider": provider,
        "questions": len(results),
        "crashed": sum(1 for r in results if r.get("crashed")),
        "pundit_takes_checked": sum(model_verdicts.values()),
        "pundit_verdicts": dict(model_verdicts),
        "takes_held_up_pct": round(100 * (model_verdicts["verified"] + model_verdicts["corrected"]) / takes, 1),
        "takes_numbers_corrected_pct": round(100 * model_verdicts["corrected"] / takes, 1),
        "takes_busted_pct": round(100 * model_verdicts["rejected"] / takes, 1),
        "takes_unproven_pct": round(100 * model_verdicts["unproven"] / takes, 1),
        "question_assumptions": dict(premise_verdicts),
        "runs_with_a_rethink_pct": round(100 * rethinks / len(results), 1),
        "answers_written_by_model": narrator_model,
        "model_answers_blocked_by_grounding_guard": guard_blocked,
        "pundit_model_failures_fell_back_to_rules": pundit_failed,
        "narrator_model_failures_fell_back_to_template": narrator_failed,
        "seconds_per_answer_median": round(statistics.median(seconds), 2),
        "seconds_per_answer_p95": seconds[max(0, int(0.95 * len(seconds)) - 1)],
        "wall_clock_minutes": round(wall / 60, 1),
        "examples_of_busted_takes": busted_examples,
    }
    out = Path(__file__).resolve().parent / "eval_live_results.json"
    out.write_text(json.dumps({"summary": summary, "results": results}, indent=2, default=str))
    print(json.dumps(summary, indent=2))
    print(f"\nEvery answer saved to {out.name}")


if __name__ == "__main__":
    asyncio.run(main())
