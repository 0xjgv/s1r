"""Trial: does a fitted decision rule, or added side questions, beat route.score's hand-set constants?

    python3 evals/sideq_trial.py fit artifacts/evals/<stamp>-typesafe.json ...   # offline, saved eval runs
    python3 evals/sideq_trial.py score <out.json> <round>                       # live: 300 Jev calls
    python3 evals/sideq_trial.py fit <out.json> ...                             # offline, live runs

`score` sends each synthetic case in cases.jsonl to typesafe/jev-1.13.0 twice, back to back, 4 cases
at a time: once with route.BEHAVIORS (plain) and once with BEHAVIORS plus one round of SIDE. It keeps the
answers, latency, and token usage of both.

`fit` keeps the model's answers and refits only the rule that turns them into a pick. Families:
today's constants; one shared effort bar; a bar per effort level; per-level bars plus tier offsets
and floor (all on the plain answers); and, for live runs, an L1 logistic rule per effort level over
the level's own answer and the side answers. Fits pool the train rows of every run, choose the
family by 5-fold cross-validation inside train with folds keyed by case id, and score held-out once
per run against today's constants on the plain answers, with a paired exact test. Prints JSON.
"""

import itertools
import json
import math
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from system_one_router import model_provider, route  # noqa: E402
from test_live_routing import CASES, EFFORT_RANK, accepted, metrics  # noqa: E402

LABELS = {case["id"]: case for case in CASES}
FALLBACK = route.FALLBACKS["claude"]
GRID = [round(0.05 * i, 2) for i in range(1, 20)]
OFFSETS = [round(0.05 * i, 2) for i in range(-6, 7)]
FLOORS = [round(0.05 * i, 2) for i in range(0, 11)]
TODAY = {"bars": {e: route.EFFORT_BAR for e in route.EFFORTS}, "offsets": {t: 0.0 for t in route.TIERS},
         "floor": route.FLOOR}
FOLDS = 5
UNDER_COST = 2  # an under-route counts as two misses: routing too low costs more than too high
L1 = (0.003, 0.01, 0.03)
SIDE = {  # Side questions per round, written from train-split misses. Yes means the property is present.
    1: {
        "readonly": "The task request asks only to read, explain, investigate, review, or report, and asks for no change to code, data, or configuration.",
        "local": "The task request's change stays inside one file, script, test, or personal tool that no other code, service, or team relies on.",
        "shared": "The task request changes a shared library, public interface, API, schema, or behavior that other code, services, or people depend on.",
        "stored_data": "The task request's work reads or writes stored production data, such as a production database, a data migration, or a backfill.",
        "sensitive": "The task request's work touches authentication, permissions, secrets, private user data, or payments.",
        "production": "The task request's work changes something that real users run in production, such as a deployed service, a release, or infrastructure.",
    },
    2: {
        "readonly": "The task request asks only to read, explain, investigate, review, or report, and asks for no change to code, data, or configuration.",
        "dev_only": "The task request's work affects only developers' own environment, such as local setup, build or test tooling, CI, a debug view, or an editor, and nothing that ships to users.",
        "revisitable": "The task request asks for a decision or recommendation that the team can easily revisit or reverse later.",
        "outside": "The task request's work affects people or code outside the requesting team, such as customers, partners, or other teams' services.",
        "user_visible": "A mistake in the task request's work would be visible to customers or end users.",
        "shared": "The task request changes a shared library, public interface, API, schema, or behavior that other code, services, or people depend on.",
        "stored_data": "The task request's work reads or writes stored production data, such as a production database, a data migration, or a backfill.",
        "sensitive": "The task request's work touches authentication, permissions, secrets, private user data, or payments.",
        "production": "The task request's work changes something that real users run in production, such as a deployed service, a release, or infrastructure.",
    },
}


# --- live scoring -------------------------------------------------------------------------------

def call(text: str, behaviors: list) -> dict:
    """One Jev request shaped as model_provider._score sends it; keeps usage, which _score drops."""
    url, key_name = model_provider.PROVIDERS["typesafe"]
    body = {"model": "jev-1.13.0", "state": text, "questions": {
        b["id"]: {"type": "noul", "instructions": b["definition"]} for b in behaviors}}
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST", headers={
        "Authorization": f"Bearer {model_provider.setting(key_name)}", "Content-Type": "application/json"})
    started = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=model_provider.TIMEOUT_S) as response:
            data = json.loads(response.read())
        p = {k: a["noul"] for k, a in data["answers"].items()}
        if set(p) != {b["id"] for b in behaviors}:
            raise ValueError("answers do not match questions")
        return {"p_present": p, "usage": data.get("usage"), "elapsed_ms": round((time.monotonic() - started) * 1000)}
    except Exception as err:
        return {"error": type(err).__name__, "elapsed_ms": round((time.monotonic() - started) * 1000)}


def score(out: str, side_round: int) -> None:
    side = [{"id": f"side_{k}", "definition": v} for k, v in SIDE[side_round].items()]

    def one(case: dict) -> dict:  # plain then side, back to back, so the pair shares load and time
        return {"id": case["id"], "plain": call(case["text"], route.BEHAVIORS),
                "side": call(case["text"], route.BEHAVIORS + side)}
    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(one, CASES))
    Path(out).write_text(json.dumps({"model": "jev-1.13.0", "behaviors": route.BEHAVIORS, "side": side,
                                     "results": results}, indent=1))
    print(out, sum("error" in r[k] for r in results for k in ("plain", "side")), "errors")


# --- decision rules -----------------------------------------------------------------------------

def pick_tier(params: dict, p: dict) -> str:
    tier = max(route.TIERS, key=lambda t: p[f"tier_{t}"] + params["offsets"][t])
    return tier if p[f"tier_{tier}"] >= params["floor"] else FALLBACK[0]


def pick(params: dict, p: dict) -> tuple:
    """route.score's rule with per-option parameters."""
    effort = next((e for e in route.EFFORTS if p[f"effort_{e}"] >= params["bars"][e]), FALLBACK[1])
    return pick_tier(params, p), effort


def features(level: str, p: dict) -> list:
    """The level's own answer, then every side answer, by name."""
    return [f"effort_{level}"] + sorted(k for k in p if k.startswith("side_"))


def pick_side(model: dict, p: dict) -> tuple:
    """Today's tier rule; xhigh, then high, fires when its logistic score is at least 0; medium as today."""
    effort = next((e for e in ("xhigh", "high")
                   if model[e][0] + sum(w * p[name] for name, w in model[e][1].items()) >= 0), None)
    effort = effort or ("medium" if p["effort_medium"] >= route.EFFORT_BAR else FALLBACK[1])
    return pick_tier(TODAY, p), effort


def logistic_l1(xs: list, ys: list, weights: list, lam: float, tol: float = 1e-6, steps: int = 20000) -> tuple:
    """Weighted logistic regression with an L1 penalty on the slopes, by accelerated proximal gradient
    (FISTA) until no coefficient moves more than tol. Features lie in [0, 1], so a step of 1 is stable."""
    d, total = len(xs[0]) + 1, sum(weights)
    rows = [[1.0, *x] for x in xs]  # the intercept is coefficient 0 and is not penalized
    coef, ahead, momentum = [0.0] * d, [0.0] * d, 1.0
    for _ in range(steps):
        grad = [0.0] * d
        for x, y, s in zip(rows, ys, weights):
            z = sum(c * xi for c, xi in zip(ahead, x))
            err = s * (1 / (1 + math.exp(-max(-30.0, min(30.0, z)))) - y) / total
            for i in range(d):
                grad[i] += err * x[i]
        moved = [a - g for a, g in zip(ahead, grad)]
        new = [moved[0]] + [math.copysign(max(0.0, abs(m) - lam), m) for m in moved[1:]]
        next_momentum = (1 + math.sqrt(1 + 4 * momentum * momentum)) / 2
        ahead = [n + (momentum - 1) / next_momentum * (n - c) for n, c in zip(new, coef)]
        change, coef, momentum = max(abs(n - c) for n, c in zip(new, coef)), new, next_momentum
        if change < tol:
            break
    return round(coef[0], 4), [round(c, 4) for c in coef[1:]]


def fit_side(lam: float, rows: list) -> dict:
    """Per level, predict whether the case's highest accepted effort reaches it; a miss there under-routes."""
    model = {}
    for level in ("xhigh", "high"):
        names = features(level, rows[0][2])
        xs = [[side[name] for name in names] for _, _, side in rows]
        ys = [int(max(EFFORT_RANK[e] for e in accepted(LABELS[i], "effort")) >= EFFORT_RANK[level]) for i, _, _ in rows]
        intercept, slopes = logistic_l1(xs, ys, [UNDER_COST if y else 1 for y in ys], lam)
        model[level] = (intercept, dict(zip(names, slopes)))
    return model


# --- fitting ------------------------------------------------------------------------------------

def effort_score(rows: list, bars: dict) -> int:
    total = 0
    for case_id, p, _ in rows:
        case, effort = LABELS[case_id], next((e for e in route.EFFORTS if p[f"effort_{e}"] >= bars[e]), FALLBACK[1])
        total += (effort in accepted(case, "effort")) - UNDER_COST * (EFFORT_RANK[effort] < EFFORT_RANK[case["effort"]])
    return total


def tier_score(rows: list, offsets: dict, floor: float) -> int:
    total = 0
    for case_id, p, _ in rows:
        case, tier = LABELS[case_id], pick_tier({"offsets": offsets, "floor": floor}, p)
        total += (tier == case["tier"]) - UNDER_COST * (case["tier"] != "routine" and tier == "routine")
    return total


def distance(params: dict) -> float:
    """L1 distance from today's constants: ties go to the candidate that moves least."""
    return (sum(abs(params["bars"][e] - TODAY["bars"][e]) for e in route.EFFORTS)
            + sum(abs(params["offsets"][t]) for t in route.TIERS) + abs(params["floor"] - TODAY["floor"]))


def best(candidates: list, objective) -> dict:
    return max(candidates, key=lambda params: (objective(params), -distance(params)))


GRIDS = {
    "today": [TODAY],
    "shared_bar": [{**TODAY, "bars": {e: b for e in route.EFFORTS}} for b in GRID],
    "effort_bars": [{**TODAY, "bars": dict(zip(route.EFFORTS, bars))} for bars in itertools.product(GRID, repeat=3)],
}


def fit(family: str, rows: list) -> dict:
    """Best parameters of a family on rows. Effort and tier picks are independent, so fit them apart."""
    if family.startswith("side_l1_"):
        return fit_side(float(family[len("side_l1_"):]), rows)
    if family != "effort_bars_tier":
        return best(GRIDS[family], lambda params: effort_score(rows, params["bars"]))
    bars = fit("effort_bars", rows)["bars"]
    tiers = [{"bars": bars, "offsets": {"judgment": j, "hard": h, "routine": 0.0}, "floor": f}
             for j, h, f in itertools.product(OFFSETS, OFFSETS, FLOORS)]
    return best(tiers, lambda params: tier_score(rows, params["offsets"], params["floor"]))


def decide(family: str, params: dict, plain: dict, side: dict) -> tuple:
    return pick_side(params, side) if family.startswith("side_l1_") else pick(params, plain)


def objective(family: str, params: dict, rows: list) -> int:
    total = 0
    for case_id, plain, side in rows:
        case, (tier, effort) = LABELS[case_id], decide(family, params, plain, side)
        total += ((tier == case["tier"]) - UNDER_COST * (case["tier"] != "routine" and tier == "routine")
                  + (effort in accepted(case, "effort")) - UNDER_COST * (EFFORT_RANK[effort] < EFFORT_RANK[case["effort"]]))
    return total


def mcnemar(gained: int, lost: int) -> float:
    """Two-sided exact binomial p on discordant pairs."""
    n = gained + lost
    if not n:
        return 1.0
    tail = sum(math.comb(n, k) for k in range(min(gained, lost) + 1)) / 2 ** n
    return round(min(1.0, 2 * tail), 3)


def compare(rows: list, family: str, params: dict) -> dict:
    """Today's constants on the plain answers against a family's picks, on the same cases."""
    base = [{"id": i, **dict(zip(("tier", "effort"), pick(TODAY, plain)))} for i, plain, _ in rows]
    cand = [{"id": i, **dict(zip(("tier", "effort"), decide(family, params, plain, side)))} for i, plain, side in rows]
    out = {"today": metrics(base), "candidate": metrics(cand)}
    for name, hit in (("effort_accepted", lambda c, r: r["effort"] in accepted(c, "effort")),
                      ("tier_accuracy", lambda c, r: r["tier"] == c["tier"])):
        pairs = [(hit(LABELS[b["id"]], b), hit(LABELS[c["id"]], c)) for b, c in zip(base, cand)]
        gained, lost = sum(1 for b, c in pairs if c and not b), sum(1 for b, c in pairs if b and not c)
        out[name] = {"gained": gained, "lost": lost, "net": gained - lost, "p": mcnemar(gained, lost)}
    for key in ("today", "candidate"):
        out[key] = {k: out[key][k] for k in ("n", "tier_accuracy", "under_route", "effort_accepted",
                                             "effort_under", "effort_accuracy")}
    return out


def flips(runs: dict, answers: str) -> dict:
    """Picks under today's constants that differ between two runs."""
    index = 1 if answers == "plain" else 2
    picks = {name: {row[0]: pick(TODAY, row[index]) for row in rows} for name, rows in runs.items()}
    out = {}
    for a, b in itertools.combinations(picks, 2):
        for split in ("all", "heldout"):
            ids = [i for i in picks[a] if i in picks[b] and (split == "all" or LABELS[i]["split"] == split)]
            out[f"{a} vs {b} {split}"] = {"tier": sum(picks[a][i][0] != picks[b][i][0] for i in ids),
                                         "effort": sum(picks[a][i][1] != picks[b][i][1] for i in ids)}
    return out


def calls(record: dict, kind: str) -> dict:
    """Latency, tokens, and the shift of the six original answers for live runs."""
    done = [r[kind] for r in record["results"] if "error" not in r[kind]]
    ms = sorted(c["elapsed_ms"] for c in done)
    tokens = [c["usage"] for c in done if c.get("usage")]
    return {"n": len(done), "errors": len(record["results"]) - len(done),
            "latency_ms_p50_p95": (ms[len(ms) // 2], ms[int(len(ms) * 0.95)]) if ms else None,
            "max_ms": ms[-1] if ms else None,
            "mean_input_tokens": round(sum(t["input_tokens"] for t in tokens) / len(tokens)) if tokens else None,
            "mean_output_tokens": round(sum(t["output_tokens"] for t in tokens) / len(tokens)) if tokens else None}


def load(path: str) -> tuple:
    """Rows of (case id, plain answers, side answers or None) and run facts. Drops errored cases."""
    record = json.loads(Path(path).read_text())
    if record["behaviors"] != route.BEHAVIORS:
        raise SystemExit(f"{path}: definitions differ from route.BEHAVIORS")
    if "side" not in record:  # a saved evals/test_live_routing.py run
        rows = [(r["id"], r["p_present"], None) for r in record["results"] if "p_present" in r]
        stale = [r["id"] for r in record["results"] if "p_present" in r and r.get("floored") != ["effort"]
                 and pick(TODAY, r["p_present"]) != (r["tier"], r["effort"])]  # before 2026-11-13 the fallback was xhigh
        if stale:
            raise SystemExit(f"{path}: today's rule does not reproduce the saved picks of {stale}")
        return rows, {"saved_effort_accepted": record["metrics"]["effort_accepted"],
                      "recomputed_effort_accepted": metrics(record["results"])["effort_accepted"]}
    rows = [(r["id"], r["plain"]["p_present"], r["side"]["p_present"]) for r in record["results"]
            if "error" not in r["plain"] and "error" not in r["side"]]
    shift = [abs(plain[k] - side[k]) for _, plain, side in rows for k in plain]
    facts = {"plain": calls(record, "plain"), "side": calls(record, "side"),
             "six_answers_shift": {"mean_abs": round(sum(shift) / len(shift), 4), "max_abs": max(shift),
                                   "picks_changed_today_rule": sum(pick(TODAY, plain) != pick(TODAY, side)
                                                                   for _, plain, side in rows)}}
    return rows, facts


def main(paths: list) -> dict:
    runs, facts = {}, {}
    for path in paths:
        name = Path(path).stem
        runs[name], facts[name] = load(path)
    live = all(side is not None for rows in runs.values() for _, _, side in rows)
    if live and len({tuple(sorted(rows[0][2])) for rows in runs.values()}) != 1:
        raise SystemExit("runs asked different side questions")
    families = [*GRIDS, "effort_bars_tier"] + ([f"side_l1_{lam}" for lam in L1] if live else [])
    train = [row for rows in runs.values() for row in rows if LABELS[row[0]]["split"] == "train"]
    fold = {case_id: k % FOLDS for k, case_id in enumerate(sorted({row[0] for row in train}))}
    cv = {family: sum(objective(family, fit(family, [r for r in train if fold[r[0]] != k]),
                                [r for r in train if fold[r[0]] == k]) for k in range(FOLDS))
          for family in families}
    chosen = max(families, key=lambda family: (cv[family], -families.index(family)))
    report = {"runs": facts, "cv_objective": cv, "chosen": chosen, "params": fit(chosen, train),
              "noise_plain": flips(runs, "plain"), "train": {}, "heldout": {}}
    if live:
        report["noise_side_six"] = flips(runs, "side")
    arms = {chosen: report["params"]}
    if live and not chosen.startswith("side_l1_"):  # held-out still scores the best side family, "not selected"
        side_best = max((f for f in families if f.startswith("side_l1_")), key=lambda f: (cv[f], -families.index(f)))
        arms[side_best + " (not selected)"] = fit(side_best, train)
        report["side_params"] = arms[side_best + " (not selected)"]
    for split in ("train", "heldout"):
        for arm, params in arms.items():
            family = arm.split(" ")[0]
            report[split][arm] = {name: compare([r for r in rows if LABELS[r[0]]["split"] == split], family, params)
                                  for name, rows in runs.items()}
    return report


if __name__ == "__main__":
    if sys.argv[1:2] == ["score"]:
        score(sys.argv[2], int(sys.argv[3]))
    elif sys.argv[1:2] == ["fit"]:
        print(json.dumps(main(sys.argv[2:]), indent=1))
    else:
        raise SystemExit(__doc__)
