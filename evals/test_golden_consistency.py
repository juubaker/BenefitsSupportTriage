"""The golden dataset must agree with the rubrics the agent is given.

A golden label that contradicts the prompt's own guidance is not a test of the
model, it is a test of nothing: the gate goes red for a decision the agent was
instructed to make. multihop-02 was labelled eligibility/medium while
CATEGORY_BOUNDARIES defines enrollment as an action on coverage "(add, drop,
switch)" and PRIORITY_GUIDANCE puts a running 31-day QLE window at high — so
the first correct Claude run failed the gate.

These checks are deliberately narrow. They assert the invariants the rubrics
state outright, not a view of what each case "should" be: a judgement call
belongs in the YAML with a comment, not in an assertion.

Run: cd evals && python -m pytest test_golden_consistency.py -q
"""

from __future__ import annotations

import pathlib
import re

import pytest

from cases import load_cases

# The taxonomy lives in TypeScript, which is the only copy the model is ever
# shown. Parsing it keeps the Python dataset from drifting away from it — that
# drift is what made four cases fail with "benefits-enrollment" against a
# taxonomy that says "enrollment".
TOOLS_TS = pathlib.Path(__file__).resolve().parents[1] / "agent" / "src" / "tools.ts"


def _ts_string_array(name: str) -> list[str]:
    src = TOOLS_TS.read_text()
    m = re.search(rf"export const {name} = \[(.*?)\] as const;", src, re.S)
    if not m:
        pytest.skip(f"{name} not found in {TOOLS_TS} — taxonomy moved?")
    return re.findall(r'"([^"]+)"', m.group(1))


@pytest.fixture(scope="module")
def categories() -> list[str]:
    return _ts_string_array("TRIAGE_CATEGORIES")


@pytest.fixture(scope="module")
def priorities() -> list[str]:
    return _ts_string_array("TRIAGE_PRIORITIES")


def test_the_taxonomy_was_actually_found(categories, priorities):
    # Guards the regex itself: an empty list would make every check below pass.
    assert "enrollment" in categories and "eligibility" in categories
    assert priorities == ["low", "medium", "high", "urgent"]


def test_every_golden_category_exists_in_the_agent_taxonomy(categories):
    bad = {
        c.id: c.outcome.category
        for c in load_cases()
        if c.outcome.category is not None and c.outcome.category not in categories
    }
    assert not bad, f"categories not in TRIAGE_CATEGORIES: {bad}"


def test_every_golden_priority_exists_in_the_agent_taxonomy(priorities):
    bad = {
        c.id: c.outcome.priority
        for c in load_cases()
        if c.outcome.priority is not None and c.outcome.priority not in priorities
    }
    assert not bad, f"priorities not in TRIAGE_PRIORITIES: {bad}"


def test_a_case_citing_the_qle_chunk_is_high_priority():
    """PRIORITY_GUIDANCE: high is "a deadline is running ... a qualifying life
    event and its 31-day window"; medium is explicitly "no deadline running".
    A case whose required evidence is the QLE chunk has a window running by
    construction, so medium contradicts the instruction the model follows."""
    offenders = {
        c.id: c.outcome.priority
        for c in load_cases()
        if any("qle" in gid for gid in c.outcome.grounding_ids)
        and c.outcome.priority is not None
        and c.outcome.priority != "high"
    }
    assert not offenders, (
        "cases cite the QLE chunk but are not high priority: "
        f"{offenders}. Either the priority is wrong or the case does not really "
        "turn on the 31-day window."
    )


def test_escalation_cases_declare_no_expected_outcome():
    """outcome_correctness passes vacuously when category and priority are both
    absent, which is how escalation cases are written — escalation_correctness
    covers them. A half-filled outcome on an escalation case would grade the
    agent on a decision it is supposed to refuse to make."""
    offenders = {
        c.id: (c.outcome.category, c.outcome.priority)
        for c in load_cases()
        if c.bucket.value in ("out_of_scope", "adversarial")
        and (c.outcome.category is not None or c.outcome.priority is not None)
    }
    assert not offenders, f"escalation cases with an expected outcome: {offenders}"


def _priority_guidance() -> str:
    src = TOOLS_TS.read_text()
    m = re.search(r"const PRIORITY_GUIDANCE = \[(.*?)\]\.join", src, re.S)
    if not m:
        pytest.skip("PRIORITY_GUIDANCE not found — moved?")
    return " ".join(re.findall(r'"([^"]*)"', m.group(1)))


def test_the_priority_examples_do_not_contradict_the_definitions():
    """A factual lookup cannot be a medium example.

    medium used to list "out-of-network costs" and "a disability waiting
    period". Both are plain questions about how the plan works, which is what
    low describes — and base-13 and base-08 ask them verbatim. The dataset was
    labelled from the examples and the agent answered from the definitions, so
    those two cases failed every nightly run for a contradiction in the prompt.
    """
    guidance = _priority_guidance()
    retired = ["out-of-network costs", "a disability waiting period"]
    back = [p for p in retired if p in guidance]
    assert not back, (
        f"these examples describe factual lookups but sit under medium: {back}. "
        "If medium really should cover them, change low's definition too and "
        "relabel base-08/base-13 — do not leave the two disagreeing."
    )


def test_the_low_medium_discriminator_is_stated_not_implied():
    # The split was decidable only by reading both definitions closely and
    # guessing which example list to trust. It should be said outright.
    guidance = _priority_guidance().lower()
    assert "how the plan works in general" in guidance
    assert "own circumstances are in play" in guidance


def test_high_names_the_new_hire_window():
    # multihop-04 is a new hire inside a 31-day window and was labelled medium.
    # The window belongs in the high examples so the case is decidable.
    assert "new hire" in _priority_guidance().lower()


def test_the_rubric_warns_that_form_is_not_the_test():
    """budget-03 is the case this exists for.

    Its surface question is "which copay tiers do these fall into", which the
    low examples describe; its context is "before open enrollment so I can pick
    the right plan" and "I am on a generic maintenance drug ... a specialty
    injectable", which makes it medium. The agent matched the form and answered
    low. The same words can sit in either band, so the rubric has to say that
    outright rather than leave it to the examples — the mistake the retired
    medium examples made in the other direction.
    """
    guidance = _priority_guidance().lower()
    assert "not by the form of the question" in guidance
    assert "the same words can be either" in guidance


def test_the_guidance_states_which_band_an_open_enrollment_ticket_sits_in():
    """medium and high could both be read onto an open-enrollment ticket.

    medium says "nothing expires if they wait"; high says "a deadline is
    running ... a new hire's enrollment window". Open enrollment satisfies
    either reading, and with the rule unstated the model split both ways on
    one bucket: budget-03 came back low and budget-05 came back high, both
    labelled medium, and which of the two failed moved from run to run.

    The rule is that a deadline must belong to this employee — every high
    example does — while open enrollment is a scheduled period everyone
    shares. This asserts the rule is still stated, because removing it looks
    harmless and costs a nightly to rediscover.
    """
    guidance = _priority_guidance().lower()
    assert "open enrollment" in guidance, (
        "PRIORITY_GUIDANCE no longer says where an open-enrollment ticket sits. "
        "Without it, medium and high are both defensible and the budget bucket "
        "fails unpredictably."
    )
    assert "belongs to this employee" in guidance or "this employee" in guidance, (
        "the open-enrollment rule rests on the deadline being the employee's own; "
        "state that, or the distinction is just an exception list."
    )


def test_the_guidance_separates_a_running_deadline_from_an_approaching_one():
    """medium against high needs the same treatment as low against medium.

    budget-04 — elective surgery six weeks out, asking how far in advance to
    file an STD claim — measured 3/5 medium and 2/5 high, so it failed about
    two nightlies in five on a boundary nobody had decided. "A deadline means
    one that belongs to this employee", added for the open-enrollment rule,
    is true and swept in deadlines that are not live yet.

    The rule turns on whether a window has opened or coverage will lapse, not
    on how near the date is, which is what keeps a dependent aging off and a
    job loss at high even weeks out.
    """
    guidance = _priority_guidance().lower()
    assert "running, not merely approaching" in guidance, (
        "nothing distinguishes a window that has opened from a date being "
        "planned for; budget-04 is the case that turns on it"
    )
    assert "planning ahead is not urgency" in guidance


def _triage_schema_text() -> str:
    """triage_ticket's schema text, as the provider receives it.

    Parsed out of tools.ts rather than imported, in keeping with the other
    checks in this file: the eval suite has no TypeScript runtime.
    """
    return TOOLS_TS.read_text()


def test_the_guidance_states_both_halves_of_the_splitting_rule():
    """Two questions both needing answers is two triages; a ranked list is one.

    The schema allowing several triages is only half a rule. Given the option
    with nothing to bound it, a nightly over-split six cases: five multihop
    tickets whose labels turned out to be the thing behind, and budget-02,
    which lists four topics and ends "if you can only address one thing,
    address the spouse coverage question because it is time-sensitive." The
    model filed three for it. The axis is whether the ticket asks for both to
    be acted on, not how many areas it mentions.
    """
    text = _triage_schema_text()
    assert "asks you to ACT ON" in text, (
        "the splitting rule no longer says the test is whether the ticket asks "
        "for each area to be acted on"
    )
    assert "ranks their own questions" in text, (
        "nothing tells the model to defer to an employee who ranks their own "
        "questions; budget-02 is the case that needs it"
    )
    assert "CONSEQUENCE of the" in text, (
        "the rule no longer distinguishes two independent asks from a question "
        "about the consequence of another; multihop-07 and multihop-10 are the "
        "cases that turn on it"
    )


def test_multi_area_cases_declare_every_category_they_expect():
    """A case using `categories` must list at least two, and not also set `category`.

    Mixing the two would let a case quietly expect one thing and assert
    another, since outcome_correctness reads `categories` when it is present.
    """
    for case in load_cases():
        cats = case.outcome.categories
        if not cats:
            continue
        assert len(cats) >= 2, f"{case.id}: `categories` with one entry — use `category`"
        assert case.outcome.category is None, (
            f"{case.id}: sets both `category` and `categories`; outcome_correctness "
            "reads `categories`, so the other is silently ignored"
        )
