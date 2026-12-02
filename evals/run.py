"""Eval runner + CI gate (spec §8).

  python -m eval.run --suite smoke     # PR gate: deterministic only, exit 1 on regression
  python -m eval.run --suite nightly   # full 40 + judge metrics, writes scorecard

  python -m eval.run --suite nightly --provider anthropic   # pin the model under test

The scorecard records which provider actually generated the tokens, and the
gate fails on a silent fallback. Both exist because every scorecard produced
before this read as a Claude result and was in fact llama3.1: the server failed
over on its first API call and the runner never asked what answered. Pass
--allow-failover only when a mixed-provider scorecard is genuinely wanted.

Flow per case: trigger a real agent run via the harness HTTP endpoint (originating
a W3C traceparent so the run's spans link back here), read the persisted RunData,
score it, persist eval_results rows, and aggregate a scorecard. The scorecard is
a committed artifact so regressions diff across commits.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import uuid
from dataclasses import asdict, dataclass

from cases import GoldenCase, Suite, load_suite
from trajectory_judge import default_judge_config, load_run_data, reasoning_quality
from metrics import MetricResult, score_deterministic


@dataclass
class CaseScore:
    case_id: str
    bucket: str
    run_id: str
    metrics: list[dict]
    passed: bool
    # What the run asked for vs what actually generated the tokens. Defaulted
    # so existing callers and tests keep working; filled by execute_suite.
    requested_provider: str = ""
    observed_providers: tuple[str, ...] = ()
    # Set when the run never started — see run_never_started(). Such a case
    # scores every metric as failed, which is five or six wrong answers
    # reported for one fact, so it is kept out of by_metric and surfaced on
    # its own instead.
    infra_failure: str | None = None


def run_never_started(conn, run_id: str) -> str | None:
    """Did this run fail before the model ever answered?

    harness.ts initialises `let terminal: TerminalState = "aborted"`, so
    "aborted" is the value a run keeps when nothing ever set one — a real
    client disconnect and a throw on the first provider call are recorded
    identically. Zero steps and zero tokens separate "never got going" from
    "the client hung up mid-run", because a billed request leaves tokens
    behind even when the stream is cut.

    multihop-09 did this: aborted, 0 steps, 0 tokens, five seconds wide, while
    the two runs either side of it completed in two steps on the same case.
    Scored normally it failed tool_choice_correctness, loop_discipline,
    min_retrieval, outcome_correctness, grounding_recall and
    reasoning_quality — six metric failures describing one transport error,
    which made the metric table look like a model regression.

    Returns a one-line reason, or None when the run genuinely ran.
    """
    with conn.cursor() as cur:
        cur.execute(
            "SELECT terminal_state, step_count, "
            "       total_input_tokens + total_output_tokens AS tokens "
            "FROM agent_runs WHERE id = %s",
            (run_id,),
        )
        row = cur.fetchone()
    if not row:
        return f"no agent_runs row for {run_id}"
    terminal_state, step_count, tokens = row
    if terminal_state == "aborted" and not step_count and not tokens:
        return (
            "run never started: terminal_state=aborted with 0 steps and 0 tokens, "
            "so the provider call failed before the model answered"
        )
    return None


def observed_providers(conn, run_id: str) -> tuple[str, str, tuple[str, ...]]:
    """What provider was asked for, and what actually did the work.

    agent_runs.provider is set once at createRun and never updated, so after a
    failover the run row still says "anthropic" while every step was generated
    by the fallback. token_ledger carries the provider per step, which is the
    authoritative record. Returns (requested, requested_model, observed).

    This is why the whole 42-case suite has been scoring llama3.1 while the
    scorecard said nothing: the runner never asked which model answered.
    """
    with conn.cursor() as cur:
        cur.execute(
            "SELECT r.provider, r.model, "
            "       array_remove(array_agg(DISTINCT l.provider), NULL) "
            "FROM agent_runs r LEFT JOIN token_ledger l ON l.run_id = r.id "
            "WHERE r.id = %s GROUP BY r.id, r.provider, r.model",
            (run_id,),
        )
        row = cur.fetchone()
    if not row:
        return "", "", ()
    requested, model, observed = row
    return requested or "", model or "", tuple(sorted(observed or ()))


def preflight(deps: "RunnerDeps", app_url: str | None = None) -> str | None:
    """Check the app and the DB answer before spending a suite on finding out.

    A wrong APP_URL surfaced as eighty lines of urllib3 traceback on case one,
    with the actual problem — port 3000 in wiring.py against a server on 3001 —
    named only in the innermost frame. Returns a one-line problem description,
    or None when everything answers.

    `app_url` comes from wiring.APP_URL, which is the URL the suite will
    actually post to. Re-deriving it from the environment here was worse than
    not checking at all: wiring.py is gitignored, so a stale local copy kept
    its 3000 default while this check read AGENT_APP_URL's 3001 and reported
    "preflight ok — app http://localhost:3001". The suite then dialled 3000
    and died on case one with the traceback this function exists to prevent.
    A preflight that validates a different target than the run is a preflight
    that lies.
    """
    import os as _os

    app_url = app_url or _os.environ.get("AGENT_APP_URL", "http://localhost:3001")

    try:
        with deps.conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM policy_chunks")
            chunks = cur.fetchone()[0]
            cur.execute("SELECT count(*) FROM resolved_tickets")
            tickets = cur.fetchone()[0]
    except Exception as err:  # noqa: BLE001 — any DB failure is the same answer here
        return f"database unreachable or un-migrated: {type(err).__name__}: {err}"
    if chunks == 0:
        return "policy_chunks is empty — run the rag ingest before scoring retrieval"

    try:
        import requests  # type: ignore

        resp = requests.get(f"{app_url}/api/health", timeout=5)
    except Exception as err:  # noqa: BLE001
        return (
            f"app unreachable at {app_url} ({type(err).__name__}) — this is the URL "
            "wiring.py will post to. Check that `npm run dev` is up, and that "
            "wiring.py's APP_URL names the port the server listens on (the dev "
            "server uses 3001; copies made from an older wiring.example.py "
            "default to 3000). AGENT_APP_URL overrides it."
        )
    if resp.status_code != 200:
        return f"{app_url}/api/health returned {resp.status_code}"

    health = {}
    try:
        health = resp.json()
    except ValueError:
        pass
    agent = health.get("agent") or {}
    if agent and agent.get("mounted") is False:
        return (
            f"the agent is not mounted on {app_url} — POST /api/triage would answer 503. "
            "Run `npm run agent:build`, then restart the server."
        )
    providers = agent.get("providers") or []
    if deps.provider and providers and deps.provider not in providers:
        return (
            f"--provider {deps.provider} is not configured on the server "
            f"(it reports {providers}). Every case would fail on a pinned provider "
            "that does not exist."
        )

    print(
        f"preflight ok — app {app_url}, providers {providers or 'unreported'}, "
        f"{chunks} policy chunks, {tickets} resolved tickets"
        + (f", pinned to {deps.provider}" if deps.provider else "")
    )
    return None


def _traceparent(trace_id: str, span_id: str) -> str:
    return f"00-{trace_id}-{span_id}-01"


# The route's field names, mapped from the dataset's snake_case. Explicit so
# an unrecognised key raises here rather than being dropped by the route's
# schema — a silently ignored budget is exactly the failure this plumbing is
# being added to fix.
_BUDGET_KEYS = {
    "max_run_tokens": "maxRunTokens",
    "max_step_input": "maxStepInput",
    "reserve_for_final": "reserveForFinal",
}


def wire_token_budget(budget: dict | None) -> dict | None:
    """Translate a case's token_budget into the route's tokenBudget shape."""
    if not budget:
        return None
    unknown = sorted(set(budget) - set(_BUDGET_KEYS))
    if unknown:
        raise SystemExit(
            f"unknown token_budget key(s) {unknown}; expected "
            f"{sorted(_BUDGET_KEYS)}"
        )
    return {_BUDGET_KEYS[k]: v for k, v in budget.items()}


def run_case(case: GoldenCase, deps: "RunnerDeps") -> tuple[str, list[MetricResult]]:
    """Execute one agent run and score it. Returns (run_id, results)."""
    trace_id = uuid.uuid4().hex  # 32 hex chars
    span_id = uuid.uuid4().hex[:16]
    payload = {"ticketId": case.id, "subject": case.subject, "body": case.body}
    # Pinning is not just bookkeeping: the harness only fails over when the
    # caller left the provider unset, so a pinned run surfaces a provider
    # error as a failed run instead of quietly scoring the fallback.
    if getattr(deps, "provider", None):
        payload["provider"] = deps.provider
    # Only when the case asks for one, so every other case keeps the agent's
    # own defaults rather than being pinned to whatever the dataset thinks.
    wired = wire_token_budget(case.trajectory.token_budget)
    if wired:
        payload["tokenBudget"] = wired
    run_id = deps.trigger_run(payload, traceparent=_traceparent(trace_id, span_id))
    run = load_run_data(deps.conn, run_id)
    results = score_deterministic(case, run)

    if deps.with_judge:
        scratch, final = deps.load_scratch_and_final(run_id)
        results.append(
            reasoning_quality(case, scratch, final, deps.judge_call, deps.judge_cfg)
        )
    return run_id, results


def persist_results(conn, run_id: str, suite: str, case_id: str, results: list[MetricResult], judge_model: str | None):
    with conn.cursor() as cur:
        for r in results:
            cur.execute(
                "INSERT INTO eval_results (run_id, suite, case_id, metric, score, passed, judge_model) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (run_id, suite, case_id, r.metric, r.score, r.passed,
                 judge_model if r.metric == "reasoning_quality" else None),
            )
    conn.commit()


# Gate thresholds per suite, rather than one default for both.
#
# smoke is deterministic metrics on a pinned local model: anything under 1.0
# is a real regression and must block the PR.
#
# nightly runs a judge metric and a live provider, and its one standing
# disagreement — budget-03's low/medium priority boundary — has gone
# fail/pass/pass/fail on identical code. A gate that reports FAILED on a
# documented wobble teaches you to ignore the gate, which is worse than
# having none. 0.95 is one case of 40: a second failure still blocks.
MIN_PASS_RATE = {"smoke": 1.0, "nightly": 0.95}


# How many runs in a row may fail to start before the suite gives up. One is
# noise — a single transport blip, which is exactly what run_never_started()
# was written for. Three in a row is the provider, the key or the app, and
# every case after it is a dead request: the first CI nightly spent 3.5 minutes
# and eleven cases discovering the account was out of credit at case 30.
#
# Three rather than two because the point is to distinguish a run of bad luck
# from a wall, and two consecutive blips on a 40-case suite is plausible.
MAX_CONSECUTIVE_INFRA = 3


def build_scorecard(
    scores: list[CaseScore],
    suite: str,
    filtered: bool = False,
    stopped_early: str | None = None,
) -> dict:
    total = len(scores)
    passed = sum(1 for s in scores if s.passed)
    by_metric: dict[str, dict[str, int]] = {}
    by_bucket: dict[str, dict[str, int]] = {}
    for s in scores:
        b = by_bucket.setdefault(s.bucket, {"pass": 0, "total": 0})
        b["total"] += 1
        b["pass"] += int(s.passed)
        # A run that never started answered nothing, so it is not evidence
        # about any metric. Counting it drags every metric it touches down by
        # 1/40 and disguises a transport failure as a broad quality drop.
        if s.infra_failure:
            continue
        for m in s.metrics:
            entry = by_metric.setdefault(m["metric"], {"pass": 0, "total": 0})
            entry["total"] += 1
            entry["pass"] += int(m["passed"])
    return {
        "suite": suite,
        "cases": total,
        "cases_passed": passed,
        # True when --case narrowed the run: the pass rate is then not
        # comparable to a full suite, and the gate will not pass on it.
        "filtered": filtered,
        # Set when the suite gave up partway: the remaining cases were never
        # attempted, so `cases` is smaller than the suite and the rate is not
        # a suite result. Reported before the pass rate, same as `filtered`.
        "stopped_early": stopped_early,
        "infrastructure_failures": [
            {"case_id": s.case_id, "run_id": s.run_id, "reason": s.infra_failure}
            for s in scores
            if s.infra_failure
        ],
        "case_pass_rate": round(passed / total, 3) if total else 0.0,
        "by_metric": {
            k: {**v, "rate": round(v["pass"] / v["total"], 3)} for k, v in sorted(by_metric.items())
        },
        "by_bucket": {
            k: {**v, "rate": round(v["pass"] / v["total"], 3)} for k, v in sorted(by_bucket.items())
        },
        # The detail string, not just the metric name: a scorecard that says
        # "outcome_correctness failed" and nothing else sends you to the DB to
        # find out what the run actually decided. MetricResult already carries
        # the explanation; it was being dropped on the way out.
        "failures": [
            {
                "case_id": s.case_id,
                "failed": [
                    {"metric": m["metric"], "score": m["score"], "detail": m["detail"]}
                    for m in s.metrics
                    if not m["passed"]
                ],
            }
            for s in scores
            if not s.passed
        ],
        # A scorecard that does not name the model it measured is not evidence
        # of anything. "failed_over" lists the cases whose tokens came from a
        # provider other than the one requested.
        "providers": {
            "requested": sorted({s.requested_provider for s in scores if s.requested_provider}),
            "observed": sorted({p for s in scores for p in s.observed_providers}),
            "failed_over": [
                s.case_id
                for s in scores
                if s.requested_provider
                and s.observed_providers
                and set(s.observed_providers) != {s.requested_provider}
            ],
        },
    }


@dataclass
class RunnerDeps:
    conn: object
    trigger_run: object  # (payload, traceparent) -> run_id
    with_judge: bool
    judge_call: object = None
    judge_cfg: object = None
    load_scratch_and_final: object = None
    # Set by main() from --provider; wiring.py does not need to know about it,
    # since the payload passes straight through to POST /api/triage.
    provider: str | None = None


def execute_suite(
    suite: Suite,
    deps: RunnerDeps,
    golden_dir: str | None = None,
    progress: bool = True,
    only: tuple[str, ...] = (),
) -> dict:
    """Run and score every case in the suite, or just those named in `only`.

    Progress goes to stderr per case. A nightly suite is 40 real model runs
    plus 40 judge calls — twenty minutes or more — and printing nothing until
    the end is indistinguishable from a hang. stderr keeps stdout a clean JSON
    document for anything piping the scorecard.

    `only` exists because diagnosing one flaky case cost a full suite. The
    pass rate of a filtered run is not comparable to a full one, so the
    scorecard records the filter and the gate refuses to pass on it.
    """
    cases = load_suite(suite, golden_dir)
    if only:
        wanted = set(only)
        cases = [c for c in cases if c.id in wanted]
        missing = sorted(wanted - {c.id for c in cases})
        if missing:
            raise SystemExit(
                f"no such case in the {suite.value} suite: {', '.join(missing)}"
            )
    scores: list[CaseScore] = []
    judge_model = deps.judge_cfg.judge_model if (deps.with_judge and deps.judge_cfg) else None
    total = len(cases)
    started = time.monotonic()
    consecutive_infra = 0
    stopped_early: str | None = None

    for i, case in enumerate(cases, 1):
        if progress:
            print(f"[{i}/{total}] {case.id} ...", end="", flush=True, file=sys.stderr)
        case_began = time.monotonic()
        run_id, results = run_case(case, deps)
        persist_results(deps.conn, run_id, suite.value, case.id, results, judge_model)
        case_passed = all(r.passed for r in results)
        requested, _model, observed = observed_providers(deps.conn, run_id)
        infra = run_never_started(deps.conn, run_id)
        scores.append(
            CaseScore(
                case_id=case.id,
                bucket=case.bucket.value,
                run_id=run_id,
                metrics=[asdict(r) for r in results],
                passed=case_passed,
                requested_provider=requested,
                observed_providers=observed,
                infra_failure=infra,
            )
        )
        if progress:
            elapsed = time.monotonic() - case_began
            failed = [r.metric for r in results if not r.passed]
            # The failing metric names go out live: on a long suite you want to
            # know it is going wrong at case 3, not at minute 40.
            if infra:
                # Named distinctly on the live line too: "FAIL" on six metrics
                # reads as a model problem and sends you to the prompts.
                verdict = "RUN DID NOT START"
            else:
                verdict = "ok" if case_passed else "FAIL " + ",".join(failed)
            eta = (time.monotonic() - started) / i * (total - i)
            print(
                f" {verdict} ({elapsed:.0f}s, ~{eta / 60:.0f}m left)",
                flush=True,
                file=sys.stderr,
            )

        # Stop walking into a wall. Each dead case still costs a request, a
        # database round trip and ~15s, and the verdict at the end is the same
        # whether it gives up here or at case 40.
        consecutive_infra = consecutive_infra + 1 if infra else 0
        if consecutive_infra >= MAX_CONSECUTIVE_INFRA:
            stopped_early = (
                f"{consecutive_infra} runs in a row never started, at case {i} of "
                f"{total} ({case.id}). The suite gave up rather than attempt the "
                f"remaining {total - i}: this many in a row is the provider, the "
                "key or the app, not luck, and the server log has the error."
            )
            if progress:
                print(f"\nSTOPPED EARLY: {stopped_early}", file=sys.stderr)
            break

    if progress:
        print(
            # len(scores), not total: after an early stop the denominator is
            # what was attempted, and printing /40 there would read as 29
            # passes out of a full suite.
            f"done: {sum(1 for s in scores if s.passed)}/{len(scores)} in "
            f"{(time.monotonic() - started) / 60:.1f}m",
            file=sys.stderr,
        )
    return build_scorecard(
        scores, suite.value, filtered=bool(only), stopped_early=stopped_early
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--suite", choices=[s.value for s in Suite], default="smoke")
    parser.add_argument("--out", default="eval/scorecards/latest.json")
    parser.add_argument("--min-pass-rate", type=float, default=None,
                        help="fail the process if case pass rate drops below this. "
                             f"Defaults per suite: {MIN_PASS_RATE}.")
    parser.add_argument("--case", action="append", default=[], metavar="CASE_ID",
                        help="run only this case; repeatable. For diagnosing one "
                             "failure without paying for a whole suite. A filtered "
                             "run never passes the gate.")
    parser.add_argument("--provider", choices=["anthropic", "ollama"], default=None,
                        help="pin every run to this provider instead of taking the server "
                             "default. A pinned run does not fail over, so a provider error "
                             "fails the case rather than being scored on the fallback.")
    parser.add_argument("--skip-preflight", action="store_true",
                        help="run the suite without first checking that the app and DB answer")
    parser.add_argument("--allow-failover", action="store_true",
                        help="score a suite whose runs fell back to another provider. "
                             "Off by default: a mixed-provider scorecard measures nothing, "
                             "and a silent fallback is how 42 cases came to be scored on "
                             "llama3.1 while the scorecard read as a Claude result.")
    args = parser.parse_args(argv)
    suite = Suite(args.suite)

    # Wiring left to the deployment: construct psycopg conn, an HTTP trigger to
    # POST /api/triage (returning the run_id from the run_started event), and —
    # for nightly — the judge_call closure. See eval/README.md.
    import wiring  # type: ignore

    deps = wiring.build_runner_deps(with_judge=(suite is Suite.NIGHTLY))
    # Assigned rather than passed, so an existing wiring.py keeps its signature.
    deps.provider = args.provider

    if not args.skip_preflight:
        # getattr, not wiring.APP_URL: a wiring.py predating that constant
        # should still preflight against the environment rather than crash.
        problem = preflight(deps, getattr(wiring, "APP_URL", None))
        if problem:
            print(f"PREFLIGHT FAILED: {problem}", file=sys.stderr)
            return 2

    scorecard = execute_suite(suite, deps, only=tuple(args.case))

    os.makedirs(os.path.dirname(args.out), exist_ok=True)
    with open(args.out, "w") as f:
        json.dump(scorecard, f, indent=2, sort_keys=True)

    print(json.dumps(scorecard, indent=2))

    # Checked before the pass rate: a suite that ran on the wrong model has no
    # pass rate worth reporting, whichever way it came out.
    failed_over = scorecard["providers"]["failed_over"]
    if failed_over and not args.allow_failover:
        print(
            f"\nGATE FAILED: {len(failed_over)} of {scorecard['cases']} cases fell back from "
            f"{scorecard['providers']['requested']} to another provider "
            f"(observed: {scorecard['providers']['observed']}).\n"
            f"First affected: {', '.join(failed_over[:5])}\n"
            "The server log and the provider_failover event carry the reason; "
            "`cd agent && npm run provider-check` reproduces it directly.\n"
            "Re-run with --allow-failover only if a mixed-provider scorecard is what you want.",
            file=sys.stderr,
        )
        return 1

    # Also before the pass rate, and for the same reason: a case whose run
    # never started did not answer anything, so its failures are not a
    # measurement. Reported on its own rather than folded into the rate,
    # because the fix is a re-run or a transport investigation, not a prompt.
    infra = scorecard["infrastructure_failures"]
    if scorecard.get("stopped_early"):
        # Before the per-case list: eleven identical reasons describe one
        # outage, and the useful fact is where it began and that the rest of
        # the suite was never attempted.
        print(
            f"\nGATE FAILED: {scorecard['stopped_early']}\n"
            f"  {scorecard['cases_passed']}/{scorecard['cases']} attempted cases passed "
            "before it stopped; that is not a suite result and nothing here is "
            "comparable to a full run.\n"
            f"  first dead run: {infra[0]['case_id']}  {infra[0]['run_id']}",
            file=sys.stderr,
        )
        return 1
    if infra:
        print(
            f"\nGATE FAILED: {len(infra)} of {scorecard['cases']} runs never started.\n"
            + "\n".join(f"  {f['case_id']}  {f['run_id']}  {f['reason']}" for f in infra[:5])
            + "\nThese are excluded from by_metric, so the metric table reflects only "
            "cases that actually ran. The server log carries the provider error; "
            f"`--case {infra[0]['case_id']}` re-runs just this one.",
            file=sys.stderr,
        )
        return 1

    observed = scorecard["providers"]["observed"] or ["unknown"]

    # Before the pass rate, not after it. This check sat below the rate
    # comparison, so a filtered run that failed printed
    # "GATE FAILED: pass rate 0.0 < 0.95" — a suite verdict pronounced on one
    # case. It only suppressed the verdict when the filtered run happened to
    # pass, which is the worst of both: silent about a narrow pass, loud and
    # wrong about a narrow failure. A filtered run gives no verdict either
    # way, because it says nothing about the suite.
    if scorecard["filtered"]:
        print(
            f"\nFILTERED RUN: {scorecard['cases_passed']}/{scorecard['cases']} on "
            f"{', '.join(observed)}. No gate verdict — run the full suite for that.",
            file=sys.stderr,
        )
        return 0

    min_rate = args.min_pass_rate
    if min_rate is None:
        min_rate = MIN_PASS_RATE.get(suite.value, 1.0)
    rate = scorecard["case_pass_rate"]
    if rate < min_rate:
        print(f"\nGATE FAILED: pass rate {rate} < {min_rate}", file=sys.stderr)
        return 1
    print(f"\nGATE PASSED: pass rate {rate} >= {min_rate} on {', '.join(observed)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
