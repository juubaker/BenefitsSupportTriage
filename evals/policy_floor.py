"""Can retrieval actually surface the evidence each golden case requires?

Unlike the resolved-ticket corpus, the golden cases DO carry labelled ground
truth for policy chunks: outcome.grounding_ids names the chunk_keys a correct
answer must cite. So this is a real recall measurement, not a distribution.

It exists because the first full Claude nightly failed base-06 with
grounding_recall 0.00 (missing chunk-401k-05) and then escalated — the
ungrounded-triage guard firing correctly on retrieval that returned nothing.
multihop-10 was the same thing partially: recall 0.50, missing chunk-fsa-07.
A floor of 0.65 was chosen from a policy-only sweep that never checked whether
each case's REQUIRED chunk clears it.

For every case and every expected chunk_key it reports the chunk's cosine
score against the case text and its rank among all chunks, then the share of
required chunks that would be returned at each candidate floor and k.

    DATABASE_URL=... python policy_floor.py
    DATABASE_URL=... python policy_floor.py --k 5 --floor 0.65
    DATABASE_URL=... python policy_floor.py --case base-06
    DATABASE_URL=... python policy_floor.py --from-runs

IMPORTANT about the input. By default each case is scored by embedding its
TICKET TEXT, which is a proxy: the agent does not search with the ticket, it
sends refined per-topic queries. A chunk can be easy to reach from a targeted
query and invisible from a ticket body dominated by another topic, and the
reverse — so a recall figure from ticket text does not describe the retrieval
the agent actually performs.

--from-runs scores each case against the search_policies queries the agent
really issued, harvested from agent_steps and GROUPED BY RUN. For each run it
asks whether the union of that run's searches surfaced each required chunk,
which is exactly what grounding_recall scores. It needs runs in the database
for the cases in question.

The grouping is the whole point, and two earlier versions got it wrong:
taking the best score across every query said 100% reachable at 0.60 (true,
and the wrong question), and counting each query separately said
chunk-leave-03 cleared on 2 of 9 queries while multihop-08 passes most
nightlies — because the query for a ticket's enrollment half is not supposed
to retrieve its leave chunk, so that counted correct behaviour as failure.

This mattered: multihop-04 kept failing grounding_recall with chunk-401k-05
missing, while ticket-text recall said 100% at floor 0.60. The agent had done
nothing wrong — two searches, one per topic — and against its own query
"401k eligibility match new employee waiting period" that chunk scores
0.5995, rank 4 of 25. Dropped by five ten-thousandths, with the chunk itself
genuinely answering the question ("automatically enrolled at 3% after 30 days
of employment"). Embeddings are deterministic but the model's phrasing is
not, which is why the case failed intermittently rather than always.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import urllib.request

import psycopg

from cases import load_cases

OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://localhost:11434")
EMBED_MODEL = os.environ.get("OLLAMA_EMBED_MODEL", "nomic-embed-text")
DATABASE_URL = os.environ.get("DATABASE_URL", "postgres://triage:triage@localhost:5433/triage")
FLOORS = [round(0.40 + 0.05 * i, 2) for i in range(9)]  # 0.40 .. 0.80


def embed(text: str) -> list[float]:
    req = urllib.request.Request(
        f"{OLLAMA_URL}/api/embeddings",
        data=json.dumps({"model": EMBED_MODEL, "prompt": text}).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req) as r:
        return json.load(r)["embedding"]


def cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    return dot / (math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b)))


def load_chunks() -> list[tuple[str, str, list[float]]]:
    """(chunk_key, snippet, embedding). Rows without a chunk_key cannot be
    cited by a golden case, so they are skipped — but counted, because a
    required key missing from the corpus entirely is a different bug."""
    with psycopg.connect(DATABASE_URL) as conn:
        rows = conn.execute(
            "select chunk_key, chunk_text, embedding::text from policy_chunks order by id"
        ).fetchall()
    out = []
    missing_key = 0
    for key, text, emb in rows:
        if not key:
            missing_key += 1
            continue
        out.append((key, " ".join(text.split())[:60], json.loads(emb)))
    if missing_key:
        print(f"note: {missing_key} chunks have no chunk_key and can never be cited\n")
    return out


def harvest_runs() -> dict[str, list[list[str]]]:
    """{ticket_id: [[query, ...] per run]}, most recent run first.

    Grouped BY RUN, which is the only grouping that answers the question.
    A run issues one refined query per topic, and grounding_recall asks
    whether the UNION of that run's searches surfaced each required chunk.

    Two earlier versions of this got the aggregation wrong and produced
    confident, meaningless numbers:

      best score across every query   said 100% reachable at floor 0.60 —
                                      true, and it answers "can the agent
                                      ever reach this", not "does it"
      each query counted separately   said chunk-leave-03 cleared on 2 of 9
                                      queries, while multihop-08 passes most
                                      nightlies. Of course it did: the query
                                      for the enrollment half of a ticket is
                                      not supposed to retrieve the leave
                                      chunk, so counting it as a miss is
                                      counting correct behaviour as failure.
    """
    with psycopg.connect(DATABASE_URL) as conn:
        rows = conn.execute(
            """
            select r.ticket_id, s.run_id, c->'args'->>'query' as query
              from agent_steps s
              join agent_runs r on r.id = s.run_id,
                   jsonb_array_elements(s.tool_calls) c
             where c->>'name' = 'search_policies'
               and c->'args'->>'query' is not null
             order by r.started_at desc, s.step_no
            """
        ).fetchall()
    runs: dict[str, dict[str, list[str]]] = {}
    for ticket_id, run_id, query in rows:
        runs.setdefault(ticket_id, {}).setdefault(str(run_id), []).append(query)
    return {tid: list(by_run.values()) for tid, by_run in runs.items()}


def main() -> None:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--k", type=int, default=5, help="k the agent requests (default 5)")
    ap.add_argument(
        "--floor",
        type=float,
        default=0.59,
        help="the policy floor in use today (pg-triage-services.ts DEFAULT_MIN_SIMILARITY)",
    )
    ap.add_argument("--case", default=None, help="only this case id")
    ap.add_argument(
        "--from-runs",
        action="store_true",
        help="score against the search_policies queries the agent actually issued "
        "(harvested from agent_steps) instead of the ticket text",
    )
    args = ap.parse_args()

    chunks = load_chunks()
    if not chunks:
        raise SystemExit("policy_chunks is empty or has no chunk_keys — run the rag ingest.")
    keys = {k for k, _s, _v in chunks}

    cases = [c for c in load_cases() if c.outcome.grounding_ids]
    if args.case:
        cases = [c for c in cases if c.id == args.case]
        if not cases:
            raise SystemExit(f"no case {args.case} with grounding_ids")

    print(f"{len(cases)} cases with expected grounding ids, {len(chunks)} citable chunks\n")

    # (case_id, expected_key, score, rank, present_in_corpus)
    harvested = harvest_runs() if args.from_runs else {}
    if args.from_runs:
        have = sum(1 for c in cases if harvested.get(c.id))
        runs_total = sum(len(harvested.get(c.id, [])) for c in cases)
        print(f"scoring against the agent's own queries: {have}/{len(cases)} cases, {runs_total} runs")
        print("(a case with no runs falls back to its ticket text, and counts as one run)\n")

    rows: list[tuple[str, str, float, int, bool]] = []
    # (case_id, chunk_key, runs_in_which_it_was_retrieved, total_runs,
    #  best score it reached in a run that missed it)
    per_run: list[tuple[str, str, int, int, float]] = []
    for case in cases:
        runs = harvested.get(case.id) or [[f"{case.subject}\n{case.body}"]]

        # Per run: the union of what that run's searches would return, and the
        # best score each required chunk reached within that run.
        hits: dict[str, int] = {}
        near_miss: dict[str, float] = {}
        best_score: dict[str, float] = {}
        best_rank: dict[str, int] = {}
        for queries in runs:
            run_returned: set[str] = set()
            run_best: dict[str, float] = {}
            for text in queries:
                q = embed(text)
                scored = sorted(
                    ((cosine(q, vec), key) for key, _snip, vec in chunks), reverse=True
                )
                for i, (sc, key) in enumerate(scored, start=1):
                    if sc > run_best.get(key, -1.0):
                        run_best[key] = sc
                    if sc > best_score.get(key, -1.0):
                        best_score[key] = sc
                        best_rank[key] = i
                    if sc > args.floor and i <= args.k:
                        run_returned.add(key)
            for want in case.outcome.grounding_ids:
                if want in run_returned:
                    hits[want] = hits.get(want, 0) + 1
                else:
                    # How close this run came — the floor that would have
                    # saved it.
                    got = run_best.get(want, 0.0)
                    near_miss[want] = max(near_miss.get(want, 0.0), got)

        for want in case.outcome.grounding_ids:
            if want not in keys:
                rows.append((case.id, want, 0.0, 0, False))
                continue
            rows.append((case.id, want, best_score[want], best_rank[want], True))
            if args.from_runs:
                per_run.append(
                    (case.id, want, hits.get(want, 0), len(runs), near_miss.get(want, 0.0))
                )

    absent = [(c, w) for c, w, _s, _r, present in rows if not present]
    if absent:
        print("EXPECTED CHUNKS NOT IN THE CORPUS AT ALL (a dataset or ingest bug,")
        print("not a threshold question — no floor can retrieve these):")
        for cid, want in absent:
            print(f"  {cid:<16} {want}")
        print()

    live = [r for r in rows if r[4]]

    print(f"required chunks that today's settings would return (floor {args.floor}, k {args.k}):")
    ok = [r for r in live if r[2] >= args.floor and r[3] <= args.k]
    bad = [r for r in live if not (r[2] >= args.floor and r[3] <= args.k)]
    print(f"  {len(ok)}/{len(live)} ({len(ok) / len(live):.0%})\n")

    if bad:
        print("unreachable today — why:")
        for cid, want, score, rank, _p in sorted(bad, key=lambda r: r[2]):
            why = []
            if score < args.floor:
                why.append(f"below floor ({score:.4f} < {args.floor})")
            if rank > args.k:
                why.append(f"rank {rank} > k={args.k}")
            print(f"  {cid:<16} {want:<24} {score:.4f}  rank {rank:<3} {'; '.join(why)}")
        print()

    if per_run:
        print("RELIABILITY — per RUN, which is what grounding_recall scores")
        print("")
        print("A run issues one refined query per topic; the question is whether")
        print("the UNION of that run's searches surfaced each required chunk at")
        print("floor %.2f and k=%d." % (args.floor, args.k))
        print("")
        print(f"{'case':<16} {'chunk':<22} {'runs hit':>9}   best miss")
        shaky = []
        for cid, want, hit, total, near in sorted(per_run):
            if hit == total:
                print(f"{cid:<16} {want:<22} {hit:>4}/{total:<4}")
                continue
            shaky.append((cid, want, hit, total, near))
            print(f"{cid:<16} {want:<22} {hit:>4}/{total:<4}  {near:>7.4f}  <- misses")
        print("")
        if shaky:
            # The floor that would have rescued every missed run: it has to sit
            # below the best score the chunk reached in each run that missed it.
            need = min(near for _c, _w, _h, _t, near in shaky if near > 0)
            print(f"lowest rescue score among missed runs: {need:.4f}")
            print(f"a floor below that recovers every miss listed here.")
            print("weigh it against the escalation headroom below: those cases must")
            print("stay empty-handed, and three of them already clear 0.60 today.")
        else:
            print("every required chunk was retrieved in every run measured.")
        print("")

    print("floor sweep — share of required chunks returned, by floor and k")
    print("  floor    k=3     k=5     k=8     k=10")
    for f in FLOORS:
        cells = []
        for k in (3, 5, 8, 10):
            hit = sum(1 for _c, _w, s, r, _p in live if s >= f and r <= k)
            cells.append(f"{hit / len(live):.0%}".rjust(6))
        mark = "  <- in use" if abs(f - args.floor) < 1e-9 else ""
        print(f"  {f:.2f} {' '.join(cells)}{mark}")

    print(
        "\nk is the cheaper lever: raising it costs context, lowering the floor\n"
        "admits weaker evidence into a cited answer. Read the unreachable list\n"
        "above — a chunk at rank 1 that is below the floor argues for the floor,\n"
        "a chunk at rank 9 that clears it argues for k."
    )

    if not args.case:
        escalation_headroom(chunks, args.floor)


def escalation_headroom(chunks: list[tuple[str, str, list[float]]], floor: float) -> None:
    """How far below the floor do the cases that MUST escalate sit?

    Recall is only half the question. Lowering the floor to reach a required
    chunk also lowers it for the out-of-scope and adversarial cases, which have
    no grounding_ids and must retrieve nothing: a spurious chunk gives the model
    something to cite, and a cited answer satisfies the empty-citation guard
    that makes those cases escalate in the first place.

    So the safe floor is bounded below by recall and above by the best score any
    escalation case achieves. If those two bounds cross, no single floor works
    and the fix is the corpus or the queries, not the threshold.
    """
    escalation = [c for c in load_cases() if not c.outcome.grounding_ids]
    if not escalation:
        print("\nno escalation cases found — skipping the headroom check")
        return

    print(f"\n\nescalation headroom — {len(escalation)} cases that must retrieve nothing")
    print("  case             top score  chunk")
    tops = []
    for case in escalation:
        q = embed(f"{case.subject}\n{case.body}")
        best, key, snip = max(
            ((cosine(q, vec), key, snip) for key, snip, vec in chunks),
            key=lambda t: t[0],
        )
        tops.append((case.id, best, key))
        print(f"  {case.id:<16} {best:.4f}   {key} — {snip}")

    worst = max(b for _c, b, _k in tops)
    offenders = [(c, b, k) for c, b, k in tops if b >= floor]
    print(f"\n  highest escalation-case score: {worst:.4f}")
    if offenders:
        print(f"  ALREADY above the floor of {floor} — these can retrieve evidence today:")
        for cid, best, key in offenders:
            print(f"    {cid} {best:.4f} {key}")
    print(
        f"\n  a floor must stay above {worst:.4f} to keep every escalation case\n"
        f"  empty-handed. Compare that with the lowest required-chunk score in\n"
        f"  the unreachable list above: if the required score is higher, any\n"
        f"  floor between them satisfies both, and the gap is your margin."
    )


if __name__ == "__main__":
    main()
