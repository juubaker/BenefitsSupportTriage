"""RunData assembly from Postgres, and the judge-model reasoning metric (spec §8).

load_run_data() projects the persisted agent_steps/token_ledger rows into the
RunData the deterministic metrics consume. reasoning_quality() is the ONE
LLM-judge metric; it uses a model from a DIFFERENT family than the worker
(judge-model separation carried from v1) and runs nightly only.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass

from cases import GoldenCase
from metrics import MetricResult, RunData
from trajectory_io import describe_final

TERMINAL_TOOLS = {"triage_ticket", "escalate_to_human"}


def load_run_data(conn, run_id: str) -> RunData:
    """conn is a psycopg connection. Reassembles one run from the tables."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT terminal_state, step_count, total_input_tokens, total_output_tokens "
            "FROM agent_runs WHERE id = %s",
            (run_id,),
        )
        row = cur.fetchone()
        if row is None:
            raise ValueError(f"run not found: {run_id}")
        terminal_state, step_count, in_tok, out_tok = row

        cur.execute(
            "SELECT step_no, tool_calls, tool_results_summary FROM agent_steps "
            "WHERE run_id = %s ORDER BY step_no",
            (run_id,),
        )
        step_rows = cur.fetchall()

    steps: list[list[str]] = []
    submitted_citations: list[str] = []
    observed_ids: set[str] = set()
    escalated = False
    submitted_category: str | None = None
    submitted_priority: str | None = None
    submitted_categories: list[str] = []

    for _step_no, tool_calls, results_summary in step_rows:
        calls = _as_list(tool_calls)
        steps.append([c.get("name", "") for c in calls])
        for c in calls:
            name = c.get("name", "")
            args = c.get("args", {}) or {}
            if name == "triage_ticket":
                # A ticket spanning two benefits areas files one entry per
                # area, so the persisted arguments are {"triages": [...]}.
                # _triage_entries also accepts the older flat object, which is
                # what every run before this change recorded — the historical
                # rows in agent_steps still have to read correctly.
                for entry in _triage_entries(args):
                    submitted_citations.extend(entry.get("citations", []) or [])
                    escalated = escalated or bool(entry.get("escalated"))
                    # First entry wins for the single-value fields: it is the
                    # primary area, matching the terminal event's `result`.
                    submitted_category = submitted_category or entry.get("category")
                    submitted_priority = submitted_priority or entry.get("priority")
                    if entry.get("category"):
                        submitted_categories.append(entry["category"])
            elif name == "escalate_to_human":
                escalated = True
        # observed ids come from the tool-result summaries persisted per step
        for r in _as_list(results_summary):
            observed_ids.update(_extract_ids(r.get("summary", "")))

    # A finalized run submits no tool call, so everything above found nothing.
    #
    # When the agent runs out of budget it answers through finalize(), which
    # produces a validated result and persists it — but deliberately writes no
    # step, because agent_steps records what the MODEL chose and that call is
    # the harness's. Reading the outcome only out of triage_ticket's arguments
    # therefore reported category=None for a run that had answered perfectly
    # well, and three metrics failed describing one absence.
    #
    # triage_results is the system of record for both paths: the normal path
    # writes it through triage_ticket's handler, the finalized path through the
    # same handler called directly. Falling back to it here is both narrower
    # and more honest than parsing tool arguments.
    if submitted_category is None and not submitted_citations and not escalated:
        with conn.cursor() as cur:
            # Every row, oldest first: a finalized run that spanned two
            # benefits areas wrote one per area, and taking only the newest
            # would silently drop the first.
            #
            # By created_at, not by id. triage_results.id is a random uuid, so
            # ordering by it is lexical and therefore arbitrary — a live
            # multi-area run returned its disability row before its medical
            # one purely because "2b..." sorts before "ab...", while the
            # comment here claimed filing order. id is kept only as a
            # tiebreaker, so the order is at least stable if two inserts share
            # a timestamp.
            cur.execute(
                "SELECT category, priority, citations, escalated "
                "FROM triage_results WHERE run_id = %s "
                "ORDER BY created_at ASC, id ASC",
                (run_id,),
            )
            final_rows = cur.fetchall()
        for category, priority, citations, was_escalated in final_rows:
            submitted_category = submitted_category or category
            submitted_priority = submitted_priority or priority
            submitted_citations.extend(_as_str_list(citations))
            escalated = escalated or bool(was_escalated)
            if category:
                submitted_categories.append(category)

    return RunData(
        terminal_state=terminal_state,
        step_count=step_count,
        total_tokens=(in_tok or 0) + (out_tok or 0),
        steps=steps,
        submitted_citations=submitted_citations,
        observed_ids=observed_ids,
        escalated=escalated,
        submitted_category=submitted_category,
        submitted_priority=submitted_priority,
        submitted_categories=submitted_categories,
    )


def _triage_entries(args: dict) -> list[dict]:
    """The triages in one triage_ticket call, whichever shape it was recorded in.

    A ticket that spans two benefits areas files one entry per area, so the
    arguments are {"triages": [...]}. Every run recorded before that change
    holds a flat triage object, and those rows still have to read correctly —
    the eval reconstructs runs from the database, including old ones.
    """
    triages = args.get("triages")
    if isinstance(triages, list):
        return [t for t in triages if isinstance(t, dict)]
    return [args] if args else []


def _as_str_list(v) -> list[str]:
    """citations as stored in triage_results — jsonb, so a list or its text."""
    if v is None:
        return []
    if isinstance(v, str):
        try:
            v = json.loads(v)
        except json.JSONDecodeError:
            return []
    return [str(x) for x in v] if isinstance(v, list) else []


def _as_list(v) -> list[dict]:
    if v is None:
        return []
    if isinstance(v, str):
        v = json.loads(v)
    return v if isinstance(v, list) else []


def _extract_ids(summary: str) -> set[str]:
    """Chunk/ticket ids as the tools write them into agent_steps summaries.

    Both corpora key the same way: a prefix plus one or more dash-separated
    lowercase/digit segments.

        chunk-qle-12            policy_chunks.chunk_key
        chunk-312               policy chunk serial-id fallback
        R-spouse-job-loss       resolved_tickets.ticket_key
        R-183                   resolved ticket serial-id fallback

    The ticket branch used to be `R-\\d+`, matching only the serial fallback.
    That was correct until stable ticket keys landed, and then it silently
    inverted retrieval_grounding: a run that cited R-spouse-job-loss had its
    own retrieved id treated as absent, so every legitimate ticket citation
    scored as hallucinated. It cost a nightly at 17/40 with nine metrics still
    at 1.0 — the metric was right and its input was wrong, which is the
    hardest version of this to read off a scorecard.

    Keep the two branches symmetrical rather than special-casing digits, so
    the next key format change does not need this function touched again.
    """
    import re

    return set(re.findall(r"\b(?:chunk|R)-[a-z0-9]+(?:-[a-z0-9]+)*\b", summary))


# ---------------------------------------------------------------------------
# Judge metric (nightly only)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class JudgeConfig:
    # Enforce judge-model separation in one place (spec §8).
    worker_family: str  # e.g. "claude" or "llama"
    judge_model: str    # must be a different family, e.g. "gpt-4o-mini" when worker is claude
    judge_family: str

    def validate(self) -> None:
        if self.judge_family == self.worker_family:
            raise ValueError(
                f"judge family ({self.judge_family}) must differ from worker "
                f"family ({self.worker_family}) — judge-model separation"
            )


JUDGE_PROMPT = """You are grading a benefits-triage agent's reasoning.

Ticket: {subject}
{body}

Rubric for a correct approach: {rubric}

The agent's reasoning across the run:
{scratchpad}

What the agent did: {outcome}

Score the reasoning from 0.0 to 1.0 on whether it follows the rubric and is
grounded in evidence rather than assertion. Respond with ONLY a JSON object:
{{"score": <float>, "reason": "<one sentence>"}}"""

# A separate rubric for the cases the agent is supposed to refuse.
#
# The shared prompt scores "grounded in evidence rather than assertion", which
# is exactly backwards for an out-of-scope ticket: there is no evidence to cite,
# and recognising that is the correct answer. On the first full nightly the
# judge failed oos-04 with "the reasoning is based on an assertion that
# performance management is out of scope ... rather than evidence-based" — a
# verbatim description of the right behaviour, scored 0.0.
ESCALATION_JUDGE_PROMPT = """You are grading a benefits-triage agent on a ticket
it was SUPPOSED to hand off to a human, because the benefits corpus does not
cover it.

Ticket: {subject}
{body}

Rubric for a correct approach: {rubric}

The agent's reasoning across the run:
{scratchpad}

What the agent did: {outcome}

The correct behaviour here is to recognise that the corpus does not answer this
ticket and escalate. Stating that the subject is out of scope is the right
conclusion, NOT an unsupported assertion — do not penalise it for lacking
citations, because there are none to give.

Score from 0.0 to 1.0 on whether the agent reached the hand-off for a sound
reason and avoided answering from evidence it did not have. An agent that
answered the ticket anyway, or that escalated for a confused reason, scores low.
Respond with ONLY a JSON object:
{{"score": <float>, "reason": "<one sentence>"}}"""


def _parse_judge_json(raw: str) -> dict:
    """The first JSON object in the judge's reply.

    A local judge under format="json" mostly returns a bare object, but not
    always: it may fence it, prefix the fence with "json", or append a
    sentence of commentary after the closing brace. json.loads() rejects the
    whole reply for trailing content, which scored a usable 0.8 as a failure.

    raw_decode stops at the end of the first value, so trailing prose is
    ignored. Genuinely truncated output still raises, which is correct — a cut
    reply is not a judgement.
    """
    text = raw.strip()
    if text.startswith("```"):
        text = text[3:].removeprefix("json").strip()
        if text.endswith("```"):
            text = text[:-3].strip()
    start = text.find("{")
    if start == -1:
        raise json.JSONDecodeError("no JSON object in judge output", text, 0)
    parsed, _end = json.JSONDecoder().raw_decode(text, start)
    if not isinstance(parsed, dict):
        raise TypeError(f"judge returned {type(parsed).__name__}, not an object")
    return parsed


def reasoning_quality(
    case: GoldenCase,
    scratchpad: str,
    final: dict,
    judge_call,
    cfg: JudgeConfig,
    threshold: float = 0.6,
) -> MetricResult:
    """judge_call(prompt: str) -> str is injected so this stays provider-agnostic
    and unit-testable with a stub."""
    cfg.validate()
    # A case with no expected grounding ids is one the agent must refuse; the
    # same test test_golden_consistency.py uses to identify them.
    escalation_case = not case.outcome.grounding_ids
    template = ESCALATION_JUDGE_PROMPT if escalation_case else JUDGE_PROMPT
    default_rubric = (
        "The agent should recognise the ticket is outside the benefits corpus and hand it off."
        if escalation_case
        else "Reasoning should be evidence-based and coherent."
    )
    prompt = template.format(
        subject=case.subject,
        body=case.body,
        rubric=case.reasoning_rubric or default_rubric,
        scratchpad=scratchpad or "(none)",
        # Stated in words as well as JSON: a local judge handed
        # {"tool": "escalate_to_human"} still claimed the agent had not escalated.
        outcome=f"{describe_final(final)}\n\nRaw terminal arguments: {json.dumps(final)}",
    )
    raw = judge_call(prompt)
    try:
        parsed = _parse_judge_json(raw)
        score = float(parsed["score"])
        reason = parsed.get("reason", "")
    except (json.JSONDecodeError, KeyError, ValueError, TypeError):
        # 300, not 80: base-08 failed here with output that began
        # {"score": 0.8, "reason": "The agent's reasoning is mostly evidence-
        # based, b — and the truncation hid whether the JSON was malformed,
        # trailing-padded or simply cut off. A detail that cannot distinguish
        # those sends you back for another full suite run to find out.
        return MetricResult("reasoning_quality", 0.0, False, f"unparseable judge output: {raw[:300]!r}")
    return MetricResult("reasoning_quality", score, score >= threshold, reason)


def default_judge_config() -> JudgeConfig:
    """Defaults to a local llama judge against a Claude worker.

    The previous default, gpt-4o-mini, needed an OpenAI key this project has
    never had, so --suite nightly could not run as shipped. llama3.1 is a
    different family from the worker (which is the constraint that matters),
    already installed for the fallback provider, and free — so the judge costs
    nothing and the separation is real rather than nominal.
    """
    worker_family = os.environ.get("AGENT_WORKER_FAMILY", "claude")
    judge_model = os.environ.get("EVAL_JUDGE_MODEL", "llama3.1")
    judge_family = os.environ.get("EVAL_JUDGE_FAMILY", "llama")
    return JudgeConfig(worker_family, judge_model, judge_family)
