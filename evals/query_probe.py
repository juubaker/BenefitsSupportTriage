"""Why didn't this query find that chunk?

policy_floor.py scores each case's required chunks against the whole TICKET
TEXT. That answers "is this chunk reachable from this ticket", which is a
proxy for what the agent does — the agent searches with its own refined
queries, one per topic, and a chunk can be easy to reach from a targeted query
while invisible from a ticket body dominated by another topic.

This scores an ARBITRARY query, which is what closes the gap. The case that
needed it: multihop-04 kept failing grounding_recall with chunk-401k-05
missing, and the run record showed the agent had done nothing wrong —

    step 1  search_policies  "new hire health benefits enrollment window deadline"
    step 1  search_policies  "401k eligibility match new employee waiting period"

Two searches, one per topic, exactly as the system prompt asks, and the
targeted 401k query still did not surface the chunk the case requires. So the
question was never the agent's behaviour, and policy_floor could not answer
it because it never scores the query the agent actually sent.

    DATABASE_URL=... python query_probe.py "401k eligibility match new employee waiting period"
    DATABASE_URL=... python query_probe.py "..." --expect chunk-401k-05
    DATABASE_URL=... python query_probe.py "..." --expect chunk-401k-05 --k 10 --floor 0.60

Reports the top k by cosine, and for --expect the chunk's own score and rank
whether or not it made the cut — the rank is the part that says whether the
floor or the embedding is at fault. A chunk ranked 2nd at 0.58 is a floor
problem; ranked 19th it is the chunk's text.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import urllib.request

import psycopg

OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://localhost:11434")
EMBED_MODEL = os.environ.get("OLLAMA_EMBED_MODEL", "nomic-embed-text")
DATABASE_URL = os.environ.get("DATABASE_URL", "postgres://triage:triage@localhost:5433/triage")

# The floors the agent runs with (agent/src/services/pg-triage-services.ts).
# Policies 0.59, tickets 0.60 — measured separately, and they no longer
# coincide. Keep these in step with that file: a measurement tool reporting
# against a threshold the system does not use is worse than no tool.
POLICY_FLOOR = 0.59
TICKET_FLOOR = 0.60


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


def load_chunks(table: str) -> list[tuple[str, str, list[float]]]:
    key_col = "chunk_key" if table == "policy_chunks" else "ticket_key"
    text_col = "chunk_text" if table == "policy_chunks" else "case_text"
    with psycopg.connect(DATABASE_URL) as conn:
        rows = conn.execute(
            f"select {key_col}, {text_col}, embedding::text from {table} order by id"
        ).fetchall()
    return [
        (key or "(no key)", " ".join(text.split())[:70], json.loads(emb))
        for key, text, emb in rows
    ]


def main() -> None:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("query", help="the query to score, as the agent sent it")
    ap.add_argument("--expect", default=None, help="chunk_key that should have come back")
    ap.add_argument("--k", type=int, default=5, help="k the agent requests (default 5)")
    ap.add_argument(
        "--floor",
        type=float,
        default=None,
        help="similarity floor (defaults to the corpus being probed)",
    )
    ap.add_argument(
        "--tickets",
        action="store_true",
        help="probe resolved_tickets instead of policy_chunks",
    )
    args = ap.parse_args()

    table = "resolved_tickets" if args.tickets else "policy_chunks"
    if args.floor is None:
        args.floor = TICKET_FLOOR if args.tickets else POLICY_FLOOR
    chunks = load_chunks(table)
    if not chunks:
        raise SystemExit(f"{table} is empty — run the rag ingest.")

    qv = embed(args.query)
    scored = sorted(
        ((cosine(qv, v), key, snippet) for key, snippet, v in chunks), reverse=True
    )

    print(f"query: {args.query!r}")
    print(f"{table}: {len(chunks)} rows, floor {args.floor}, k {args.k}\n")

    print(f"{'rank':>4}  {'score':>6}  {'cut':>3}  key")
    for i, (score, key, snippet) in enumerate(scored[:args.k], start=1):
        cut = "yes" if score > args.floor else "NO"
        print(f"{i:>4}  {score:>6.4f}  {cut:>3}  {key}")
        print(f"                    {snippet}")

    if not args.expect:
        return

    print()
    match = next(
        ((i, s, snip) for i, (s, k, snip) in enumerate(scored, start=1) if k == args.expect),
        None,
    )
    if match is None:
        print(f"{args.expect} IS NOT IN {table} — a required key missing from the corpus")
        print("entirely is a different bug from one that scores badly.")
        raise SystemExit(2)

    rank, score, snippet = match
    print(f"{args.expect}: rank {rank} of {len(chunks)}, score {score:.4f}")
    print(f"  {snippet}")
    if score > args.floor and rank <= args.k:
        print("  -> would be returned. If the run says otherwise, the query the agent")
        print("     sent was not this one, or the corpus has changed since.")
    elif score > args.floor:
        print(f"  -> clears the floor but ranks below k={args.k}: {args.k - 1} chunks")
        print("     score higher. A k problem, not a floor problem.")
    elif rank <= args.k:
        print(f"  -> ranks inside k but scores under the floor by {args.floor - score:.4f}.")
        print("     A floor problem: the retriever found it and the threshold dropped it.")
    else:
        print("  -> outside k AND under the floor. The embedding does not associate this")
        print("     chunk with this query, so neither k nor the floor is the lever —")
        print("     the chunk's own text is.")


if __name__ == "__main__":
    main()
