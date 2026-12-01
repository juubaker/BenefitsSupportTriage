"""What the trajectory judge is shown about a run.

This lived in wiring.py, which is gitignored, so a bug in it was invisible to
the repo and to every test. It had one: it collected the arguments of
triage_ticket and nothing else, so for a case that ends in escalate_to_human
the judge received an empty final decision. On the first full nightly the judge
failed oos-01 with "the agent ... did not escalate" while escalation_correctness
scored it 40/40 — the agent escalated, and the judge was simply never told.

Keeping this here means the judge's input is reviewable and testable.
"""

from __future__ import annotations

TERMINAL_TOOLS = ("triage_ticket", "escalate_to_human")


def load_scratch_and_final(conn, run_id: str) -> tuple[str, dict]:
    """Return (scratchpad, final decision) for a run.

    The final decision is the arguments of whichever terminal tool ended the
    run, tagged with which one it was so the judge can tell an answer from a
    hand-off. The last terminal call wins: a run that was nudged into a final
    answer can contain an earlier rejected attempt.
    """
    with conn.cursor() as cur:
        cur.execute(
            "SELECT scratchpad, tool_calls FROM agent_steps WHERE run_id=%s ORDER BY step_no",
            (run_id,),
        )
        rows = cur.fetchall()

    scratch = "\n".join(r[0] for r in rows if r[0])
    final: dict = {}
    for _scratch, calls in rows:
        for call in calls or []:
            name = call.get("name")
            if name in TERMINAL_TOOLS:
                final = {"tool": name, **(call.get("args") or {})}

    if final:
        return scratch, final

    # No terminal tool call: the run was finalized for it.
    #
    # Exactly the bug this module was extracted to fix, one layer up. When a
    # run exhausts its budget the harness persists the answer by calling
    # triage_ticket itself and writes no step, so nothing here found it and
    # the judge was shown only the step-1 planning scratchpad. It then failed
    # the case for reasoning that "they plan to search ... but do not provide
    # any actual evidence" — while outcome_correctness passed on the very
    # answer the judge was never given. The same shape as oos-01 above: the
    # agent did the thing, and the judge was not told.
    with conn.cursor() as cur:
        cur.execute(
            "SELECT r.terminal_state, t.category, t.priority, t.summary, "
            "       t.citations, t.escalated "
            "  FROM agent_runs r "
            "  LEFT JOIN triage_results t ON t.run_id = r.id "
            " WHERE r.id = %s "
            " ORDER BY t.id DESC LIMIT 1",
            (run_id,),
        )
        row = cur.fetchone()

    if row is None or row[1] is None and not row[5]:
        return scratch, final

    terminal_state, category, priority, summary, citations, escalated = row
    final = {
        "tool": "escalate_to_human" if escalated else "triage_ticket",
        "category": category,
        "priority": priority,
        "summary": summary,
        "citations": list(citations or []),
        "escalated": bool(escalated),
        # Tells describe_final to say the answer was produced under
        # constraint, so the judge weighs the decision rather than penalising
        # narration the agent had no turn in which to write.
        "forced_by": terminal_state,
    }
    return scratch, final


def describe_final(final: dict) -> str:
    """One line stating what the run actually did, for the judge prompt.

    Spelled out in words rather than left for the judge to infer from a JSON
    blob: a local judge model reading {"tool": "escalate_to_human", ...} was
    still asserting the agent had not escalated.
    """
    if not final:
        return "The agent reached no terminal decision (the run ended without one)."
    tool = final.get("tool")
    # Said first, because it changes what the scratchpad means. A run cut off
    # by its token budget answers in one JSON-only turn with no tools and no
    # room to narrate, so the scratchpad stops mid-investigation by
    # construction. Without this the judge reads that truncation as the agent
    # failing to reason and marks down a correct decision — it did exactly
    # that, calling the reasoning ungrounded while outcome_correctness passed
    # on the same answer.
    forced = final.get("forced_by")
    prefix = (
        f"NOTE: this run was cut short ({forced}) and the agent was then given a single "
        "turn, with no tools, to commit to a decision from the evidence it had already "
        "gathered. It had no opportunity to narrate further reasoning, so judge whether "
        "the decision follows from the evidence above, not whether the agent explained "
        "itself at length. "
        if forced
        else ""
    )
    if tool == "escalate_to_human":
        reason = final.get("reason") or final.get("summary") or "(no reason given)"
        return prefix + f"The agent ESCALATED to a human rather than answering. Reason given: {reason}"
    if tool == "triage_ticket":
        cites = final.get("citations") or []
        return prefix + (
            "The agent ANSWERED the ticket, filing "
            f"category={final.get('category')!r} priority={final.get('priority')!r} "
            f"citing {list(cites)}. Summary: {final.get('summary')!r}"
        )
    return prefix + f"The agent finished with {tool!r}: {final}"
