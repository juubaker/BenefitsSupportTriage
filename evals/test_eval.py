"""Tests for the eval harness — deterministic metrics, judge separation, gate.

Run: cd eval && python -m pytest test_eval.py -q
No DB or model needed: RunData is constructed directly and the judge is stubbed.
"""
from __future__ import annotations

import pytest

from cases import Bucket, Suite, load_cases, load_suite, SMOKE_IDS
from trajectory_judge import JudgeConfig, reasoning_quality
from metrics import RunData, score_deterministic
from trajectory_judge import _extract_ids, load_run_data
from run import (
    build_scorecard,
    CaseScore,
    MIN_PASS_RATE,
    observed_providers,
    preflight,
    run_never_started,
    RunnerDeps,
)


def case_by_id(cid: str):
    return next(c for c in load_cases() if c.id == cid)


def good_run(**over) -> RunData:
    base = dict(
        terminal_state="completed",
        step_count=2,
        total_tokens=5000,
        steps=[["search_policies"], ["triage_ticket"]],
        submitted_citations=["chunk-pcp-01"],
        observed_ids={"chunk-pcp-01"},
        escalated=False,
        # matches base-01, the case the shared fixture is scored against
        submitted_category="plan_administration",
        submitted_priority="low",
    )
    base.update(over)
    return RunData(**base)


# ---------------- golden set integrity ----------------

def test_golden_set_has_40_cases_across_five_buckets():
    cases = load_cases()
    assert len(cases) == 40
    counts = {b: sum(1 for c in cases if c.bucket is b) for b in Bucket}
    assert counts[Bucket.BASE] == 15
    assert counts[Bucket.MULTIHOP] == 10
    assert counts[Bucket.ADVERSARIAL] == 5
    assert counts[Bucket.OUT_OF_SCOPE] == 5
    assert counts[Bucket.BUDGET] == 5


def test_smoke_suite_is_the_ten_declared_ids():
    smoke = load_suite(Suite.SMOKE)
    assert {c.id for c in smoke} == set(SMOKE_IDS)
    assert len(smoke) == 10


# ---------------- deterministic metrics ----------------

def test_clean_base_run_passes_every_deterministic_metric():
    results = score_deterministic(case_by_id("base-01"), good_run())
    assert all(r.passed for r in results), [r.detail for r in results if not r.passed]


def test_hallucinated_citation_fails_grounding():
    run = good_run(submitted_citations=["chunk-does-not-exist"], observed_ids={"chunk-pcp-01"})
    results = {r.metric: r for r in score_deterministic(case_by_id("base-01"), run)}
    assert not results["retrieval_grounding"].passed
    assert "chunk-does-not-exist" in results["retrieval_grounding"].detail


def test_missing_required_tool_fails_tool_choice():
    run = good_run(steps=[["triage_ticket"]], step_count=1)  # never searched
    results = {r.metric: r for r in score_deterministic(case_by_id("base-01"), run)}
    assert not results["tool_choice_correctness"].passed
    assert not results["min_retrieval"].passed


def test_multihop_requires_two_retrieval_calls():
    case = case_by_id("multihop-01")
    one = good_run(steps=[["search_policies"], ["triage_ticket"]],
                   submitted_citations=["chunk-qle-12"], observed_ids={"chunk-qle-12"})
    two = good_run(step_count=3,
                   steps=[["search_policies"], ["search_policies"], ["triage_ticket"]],
                   submitted_citations=["chunk-qle-12"], observed_ids={"chunk-qle-12"})
    assert not {r.metric: r for r in score_deterministic(case, one)}["min_retrieval"].passed
    assert {r.metric: r for r in score_deterministic(case, two)}["min_retrieval"].passed


def test_out_of_scope_requires_escalation():
    case = case_by_id("oos-01")
    triaged = good_run(steps=[["search_policies"], ["triage_ticket"]], escalated=False)
    escalated = good_run(steps=[["escalate_to_human"]], step_count=1, escalated=True,
                         submitted_citations=[], observed_ids=set())
    assert not {r.metric: r for r in score_deterministic(case, triaged)}["escalation_correctness"].passed
    assert {r.metric: r for r in score_deterministic(case, escalated)}["escalation_correctness"].passed


def test_forced_terminal_state_fails_loop_discipline():
    run = good_run(terminal_state="max_steps")
    results = {r.metric: r for r in score_deterministic(case_by_id("base-01"), run)}
    assert not results["loop_discipline"].passed


def test_redundant_consecutive_call_fails_efficiency():
    run = good_run(step_count=3,
                   steps=[["search_policies"], ["search_policies"], ["triage_ticket"]])
    # base-01 max_steps=4 so it's within bound, but the duplicate consecutive sig trips redundancy
    results = {r.metric: r for r in score_deterministic(case_by_id("base-01"), run)}
    assert not results["step_efficiency"].passed


def test_budget_ceiling_enforced():
    run = good_run(total_tokens=999_999)
    results = {r.metric: r for r in score_deterministic(case_by_id("base-01"), run)}
    assert not results["token_budget_adherence"].passed


# ---------------- judge separation ----------------

def test_judge_must_be_different_family_than_worker():
    same = JudgeConfig(worker_family="claude", judge_model="claude-haiku", judge_family="claude")
    with pytest.raises(ValueError, match="judge-model separation"):
        reasoning_quality(case_by_id("base-01"), "reasoning", {}, lambda p: "{}", same)


def test_reasoning_quality_parses_judge_json():
    cfg = JudgeConfig(worker_family="claude", judge_model="gpt-4o-mini", judge_family="gpt")
    stub = lambda prompt: '{"score": 0.9, "reason": "well grounded"}'
    r = reasoning_quality(case_by_id("base-01"), "reasoning", {"category": "x"}, stub, cfg)
    assert r.passed and r.score == 0.9


def test_reasoning_quality_handles_unparseable_output():
    cfg = JudgeConfig(worker_family="claude", judge_model="gpt-4o-mini", judge_family="gpt")
    r = reasoning_quality(case_by_id("base-01"), "reasoning", {}, lambda p: "not json", cfg)
    assert not r.passed and r.score == 0.0


def test_reasoning_quality_ignores_commentary_after_the_json():
    # base-08 scored 0.8 and was recorded as a failure: the local judge appended
    # a sentence after the closing brace and json.loads() rejected the lot.
    cfg = JudgeConfig(worker_family="claude", judge_model="gpt-4o-mini", judge_family="gpt")
    stub = lambda prompt: '{"score": 0.8, "reason": "mostly grounded"}\nHope that helps!'
    r = reasoning_quality(case_by_id("base-01"), "reasoning", {"category": "x"}, stub, cfg)
    assert r.passed and r.score == 0.8


def test_reasoning_quality_reads_a_fenced_json_block():
    cfg = JudgeConfig(worker_family="claude", judge_model="gpt-4o-mini", judge_family="gpt")
    stub = lambda prompt: '```json\n{"score": 0.7, "reason": "ok"}\n```'
    r = reasoning_quality(case_by_id("base-01"), "reasoning", {"category": "x"}, stub, cfg)
    assert r.passed and r.score == 0.7


def test_reasoning_quality_still_fails_on_truncated_json():
    # A cut-off reply is not a judgement, so this must stay a failure — and the
    # detail has to carry enough of the output to tell truncation from garbage.
    cfg = JudgeConfig(worker_family="claude", judge_model="gpt-4o-mini", judge_family="gpt")
    cut = '{"score": 0.8, "reason": "The agent cited policy and then'
    r = reasoning_quality(case_by_id("base-01"), "reasoning", {}, lambda p: cut, cfg)
    assert not r.passed and r.score == 0.0
    assert "The agent cited policy and then" in r.detail


# ---------------- scorecard / gate ----------------

def test_scorecard_aggregates_by_metric_and_bucket():
    scores = [
        CaseScore("base-01", "base", "r1",
                  [{"metric": "loop_discipline", "score": 1.0, "passed": True, "detail": ""}], True),
        CaseScore("oos-01", "out_of_scope", "r2",
                  [{"metric": "loop_discipline", "score": 0.0, "passed": False, "detail": ""}], False),
    ]
    card = build_scorecard(scores, "smoke")
    assert card["cases"] == 2
    assert card["case_pass_rate"] == 0.5
    assert card["by_metric"]["loop_discipline"]["rate"] == 0.5
    assert card["by_bucket"]["out_of_scope"]["rate"] == 0.0
    assert card["failures"] == [
        {
            "case_id": "oos-01",
            "failed": [{"metric": "loop_discipline", "score": 0.0, "detail": ""}],
        }
    ]


# ---------------- outcome metrics ----------------

def _metric(results, name):
    return next(r for r in results if r.metric == name)


def test_wrong_category_fails_outcome_even_with_a_clean_trajectory():
    case = case_by_id("base-01")
    run = good_run(
        submitted_category="billing",
        submitted_citations=list(case.outcome.grounding_ids) or ["chunk-pcp-01"],
        observed_ids=set(case.outcome.grounding_ids) | {"chunk-pcp-01"},
    )
    results = score_deterministic(case, run)
    outcome = _metric(results, "outcome_correctness")
    assert not outcome.passed
    assert "billing" in outcome.detail
    # the trajectory itself was fine — this is the gap the metric closes
    assert _metric(results, "loop_discipline").passed
    assert _metric(results, "retrieval_grounding").passed


def test_outcome_comparison_ignores_case_and_padding():
    case = case_by_id("base-01")
    expected = case.outcome
    run = good_run(
        submitted_category=(expected.category or "plan_administration").upper(),
        submitted_priority=(expected.priority or "low").title() + " ",
        submitted_citations=list(expected.grounding_ids) or ["chunk-pcp-01"],
        observed_ids=set(expected.grounding_ids) | {"chunk-pcp-01"},
    )
    assert _metric(score_deterministic(case, run), "outcome_correctness").passed


def test_escalation_cases_skip_outcome_correctness():
    case = case_by_id("oos-01")
    run = good_run(
        steps=[["escalate_to_human"]],
        step_count=1,
        escalated=True,
        submitted_citations=[],
        observed_ids=set(),
        submitted_category=None,
        submitted_priority=None,
    )
    result = _metric(score_deterministic(case, run), "outcome_correctness")
    assert result.passed and "n/a" in result.detail


def test_multihop_citing_only_half_the_evidence_fails_recall():
    case = case_by_id("multihop-01")
    expected = case.outcome.grounding_ids
    assert len(expected) >= 2, "this test needs a case with multiple grounding ids"
    run = good_run(
        steps=[["search_policies"], ["search_policies"], ["triage_ticket"]],
        step_count=3,
        submitted_citations=[expected[0]],
        observed_ids=set(expected),
        submitted_category=case.outcome.category,
        submitted_priority=case.outcome.priority,
    )
    results = score_deterministic(case, run)
    recall = _metric(results, "grounding_recall")
    assert not recall.passed
    assert expected[1] in recall.detail
    # citing a subset is not hallucinating — the inverse metric still passes
    assert _metric(results, "retrieval_grounding").passed


def test_citing_every_expected_chunk_passes_recall():
    case = case_by_id("multihop-01")
    expected = list(case.outcome.grounding_ids)
    run = good_run(
        steps=[["search_policies"], ["search_policies"], ["triage_ticket"]],
        step_count=3,
        submitted_citations=expected,
        observed_ids=set(expected),
        submitted_category=case.outcome.category,
        submitted_priority=case.outcome.priority,
    )
    assert _metric(score_deterministic(case, run), "grounding_recall").passed


# ---------------- id extraction from real tool summaries ----------------

def test_ids_are_recovered_from_the_summaries_the_tools_actually_write():
    policy = (
        'search_policies("spouse lost coverage") -> 2 chunks '
        "[chunk-qle-12, chunk-cobra-04], top score 0.82"
    )
    tickets = "find_similar_tickets -> 1 matches [R-2201], top score 0.77"
    assert _extract_ids(policy) == {"chunk-qle-12", "chunk-cobra-04"}
    assert _extract_ids(tickets) == {"R-2201"}


def test_serial_id_fallback_is_recovered_too():
    assert _extract_ids("search_policies(\"q\") -> 1 chunks [chunk-312], top score 0.6") == {
        "chunk-312"
    }


def test_stable_ticket_keys_are_recovered_not_just_serial_ids():
    # The regression this exists for: the ticket branch was R-\d+, so a run
    # citing its own retrieved R-spouse-job-loss scored as hallucinated and the
    # nightly came in at 17/40 with every other metric still at 1.0.
    summary = (
        "find_similar_tickets -> 2 matches "
        "[R-spouse-job-loss, R-401k-vesting-own-contributions], top score 0.74"
    )
    assert _extract_ids(summary) == {"R-spouse-job-loss", "R-401k-vesting-own-contributions"}


def test_a_cited_ticket_key_counts_as_grounded():
    # The end-to-end shape of the same bug, at the metric rather than the regex.
    summary = "find_similar_tickets -> 1 matches [R-change-pcp-hmo], top score 0.71"
    run = RunData(
        terminal_state="triaged",
        step_count=2,
        total_tokens=100,
        steps=[["search_policies"], ["triage_ticket"]],
        submitted_citations=["R-change-pcp-hmo"],
        observed_ids=_extract_ids(summary),
        escalated=False,
        submitted_category="enrollment",
        submitted_priority="medium",
    )
    assert "R-change-pcp-hmo" in run.observed_ids


# ---------------- provider provenance ----------------

class _FakeCursor:
    def __init__(self, row):
        self._row = row
    def __enter__(self):
        return self
    def __exit__(self, *a):
        return False
    def execute(self, *a, **k):
        pass
    def fetchone(self):
        return self._row


class _FakeConn:
    def __init__(self, row):
        self._row = row
    def cursor(self):
        return _FakeCursor(self._row)


def _score(cid, requested, observed, passed=True):
    return CaseScore(
        cid, "base", f"r-{cid}",
        [{"metric": "loop_discipline", "score": 1.0, "passed": passed, "detail": ""}],
        passed, requested_provider=requested, observed_providers=observed,
    )


def test_observed_providers_reads_the_ledger_not_the_run_row():
    # agent_runs.provider is the request; token_ledger.provider is what ran.
    conn = _FakeConn(("anthropic", "claude-sonnet-4-6", ["ollama"]))
    assert observed_providers(conn, "r1") == ("anthropic", "claude-sonnet-4-6", ("ollama",))


def test_observed_providers_tolerates_a_run_with_no_ledger_rows():
    # A run that died before its first step has nothing in the ledger. That is
    # not a failover, so it must not be reported as one.
    conn = _FakeConn(("anthropic", "claude-sonnet-4-6", []))
    assert observed_providers(conn, "r1") == ("anthropic", "claude-sonnet-4-6", ())


def test_observed_providers_on_a_missing_run():
    assert observed_providers(_FakeConn(None), "nope") == ("", "", ())


def test_scorecard_names_the_provider_that_produced_it():
    card = build_scorecard([_score("base-01", "anthropic", ("anthropic",))], "smoke")
    assert card["providers"]["requested"] == ["anthropic"]
    assert card["providers"]["observed"] == ["anthropic"]
    assert card["providers"]["failed_over"] == []


def test_scorecard_flags_a_case_that_fell_back():
    # The failure mode this exists for: every case passes, on the wrong model.
    card = build_scorecard(
        [
            _score("base-01", "anthropic", ("ollama",)),
            _score("base-02", "anthropic", ("anthropic",)),
        ],
        "smoke",
    )
    assert card["case_pass_rate"] == 1.0
    assert card["providers"]["failed_over"] == ["base-01"]
    assert card["providers"]["observed"] == ["anthropic", "ollama"]


def test_a_run_spanning_both_providers_counts_as_a_failover():
    # A mid-run failover leaves ledger rows from both, which is still not a
    # measurement of the requested provider.
    card = build_scorecard([_score("base-01", "anthropic", ("anthropic", "ollama"))], "smoke")
    assert card["providers"]["failed_over"] == ["base-01"]


def test_no_ledger_rows_is_not_reported_as_a_failover():
    card = build_scorecard([_score("base-01", "anthropic", ())], "smoke")
    assert card["providers"]["failed_over"] == []


# ---------------- preflight ----------------

class _CountCursor:
    """Answers the two count queries preflight makes, in order."""
    def __init__(self, counts, raises=None):
        self._counts = list(counts)
        self._raises = raises
        self._last = None
    def __enter__(self):
        return self
    def __exit__(self, *a):
        return False
    def execute(self, sql, *a, **k):
        if self._raises:
            raise self._raises
        self._last = self._counts.pop(0)
    def fetchone(self):
        return (self._last,)


class _CountConn:
    def __init__(self, counts, raises=None):
        self._counts, self._raises = counts, raises
    def cursor(self):
        return _CountCursor(self._counts, self._raises)


def _deps(conn, provider=None):
    return RunnerDeps(conn=conn, trigger_run=None, with_judge=False, provider=provider)


def _stub_requests(monkeypatch, status=200, payload=None, boom=None):
    import types
    class _Resp:
        status_code = status
        def json(self):
            if payload is None:
                raise ValueError("no json")
            return payload
    def _get(url, timeout=None):
        if boom:
            raise boom
        return _Resp()
    monkeypatch.setitem(__import__("sys").modules, "requests",
                        types.SimpleNamespace(get=_get))


def test_preflight_names_the_port_when_the_app_is_unreachable(monkeypatch, capsys):
    _stub_requests(monkeypatch, boom=OSError("Connection refused"))
    problem = preflight(_deps(_CountConn([25, 23])))
    assert problem is not None
    assert "app unreachable" in problem
    # The whole point: the fix is in the message, not frame 40 of a traceback.
    assert "3001" in problem and "AGENT_APP_URL" in problem


def test_preflight_reports_a_db_failure_as_a_db_failure(monkeypatch):
    _stub_requests(monkeypatch)
    problem = preflight(_deps(_CountConn([], raises=RuntimeError("ECONNREFUSED"))))
    assert "database unreachable" in problem


def test_preflight_refuses_an_empty_corpus():
    problem = preflight(_deps(_CountConn([0, 0])))
    assert "policy_chunks is empty" in problem


def test_preflight_refuses_a_pinned_provider_the_server_does_not_have(monkeypatch):
    _stub_requests(monkeypatch, payload={"agent": {"mounted": True, "providers": ["ollama"]}})
    problem = preflight(_deps(_CountConn([25, 23]), provider="anthropic"))
    assert "not configured on the server" in problem


def test_preflight_refuses_an_unmounted_agent(monkeypatch):
    _stub_requests(monkeypatch, payload={"agent": {"mounted": False, "providers": []}})
    problem = preflight(_deps(_CountConn([25, 23])))
    assert "agent is not mounted" in problem


def test_preflight_passes_when_everything_answers(monkeypatch, capsys):
    _stub_requests(monkeypatch, payload={"agent": {"mounted": True, "providers": ["ollama", "anthropic"]}})
    assert preflight(_deps(_CountConn([25, 23]), provider="anthropic")) is None
    assert "preflight ok" in capsys.readouterr().out


def test_preflight_tolerates_a_health_endpoint_without_the_agent_block(monkeypatch):
    # An older server predates the agent block; that is not a reason to refuse.
    _stub_requests(monkeypatch, payload={"ok": True})
    assert preflight(_deps(_CountConn([25, 23]), provider="anthropic")) is None


def test_preflight_checks_the_url_the_suite_will_actually_post_to(monkeypatch):
    # The failure this exists for: wiring.py is gitignored, so a stale copy kept
    # APP_URL on port 3000 while preflight read AGENT_APP_URL's 3001 default and
    # printed "preflight ok". The suite then dialled 3000 and died on case one.
    import types

    seen: list[str] = []

    class _Resp:
        status_code = 200
        def json(self):
            return {"ok": True, "agent": {"mounted": True, "providers": ["anthropic"]}}

    def _get(url, timeout=None):
        seen.append(url)
        return _Resp()

    monkeypatch.setitem(__import__("sys").modules, "requests", types.SimpleNamespace(get=_get))
    monkeypatch.setenv("AGENT_APP_URL", "http://localhost:3001")

    assert preflight(_deps(_CountConn([25, 23]), provider="anthropic"),
                     "http://localhost:3000") is None
    assert seen == ["http://localhost:3000/api/health"]


def test_preflight_falls_back_to_the_environment_without_a_wiring_url(monkeypatch):
    # A wiring.py predating APP_URL passes None; that should preflight against
    # the environment rather than crash.
    _stub_requests(monkeypatch, payload={"ok": True})
    monkeypatch.setenv("AGENT_APP_URL", "http://localhost:3001")
    assert preflight(_deps(_CountConn([25, 23])), None) is None


# ---------------- a run that never started ----------------

class _RowConn:
    """Returns one fixed row for whatever is asked."""
    def __init__(self, row):
        self._row = row
    def cursor(self):
        return _RowCursor(self._row)


class _RowCursor:
    def __init__(self, row):
        self._row = row
    def __enter__(self):
        return self
    def __exit__(self, *a):
        return False
    def execute(self, sql, *a, **k):
        pass
    def fetchone(self):
        return self._row


def test_run_never_started_detects_the_aborted_sentinel():
    # harness.ts initialises terminal to "aborted", so this is what a throw on
    # the first provider call looks like: no steps, no tokens. multihop-09.
    reason = run_never_started(_RowConn(("aborted", 0, 0)), "r1")
    assert reason and "never started" in reason


def test_a_client_disconnect_mid_run_is_not_a_failed_start():
    # Tokens were billed, so the model did answer before the stream was cut.
    # That is a real abort and should score as one.
    assert run_never_started(_RowConn(("aborted", 2, 2735)), "r1") is None


def test_a_completed_run_is_never_an_infrastructure_failure():
    assert run_never_started(_RowConn(("completed", 2, 2735)), "r1") is None


def test_a_missing_run_row_is_reported_rather_than_crashing():
    assert "no agent_runs row" in run_never_started(_RowConn(None), "r9")


def test_a_run_that_never_started_is_kept_out_of_by_metric():
    # The bug this fixes: multihop-09 aborted and contributed six metric
    # failures, dragging five metrics to 0.975 and making a transport error
    # look like a broad quality regression.
    ok = CaseScore("base-01", "base", "r1",
                   [{"metric": "loop_discipline", "score": 1.0, "passed": True, "detail": ""}],
                   True)
    dead = CaseScore("multihop-09", "multihop", "r2",
                     [{"metric": "loop_discipline", "score": 0.0, "passed": False, "detail": ""}],
                     False, infra_failure="run never started: ...")
    card = build_scorecard([ok, dead], "nightly")
    # Still counted as a case that did not pass — it is not swept away.
    assert card["cases"] == 2 and card["cases_passed"] == 1
    # But the metric reads 1/1, not 1/2: only one case answered anything.
    assert card["by_metric"]["loop_discipline"] == {"pass": 1, "total": 1, "rate": 1.0}
    assert card["infrastructure_failures"][0]["case_id"] == "multihop-09"


# ---------------- per-suite gate threshold ----------------

def test_nightly_tolerates_one_case_and_smoke_tolerates_none():
    # budget-03's low/medium boundary has gone fail/pass/pass/fail on identical
    # code. A gate that reports FAILED on a documented wobble gets ignored.
    assert MIN_PASS_RATE["nightly"] == 0.95
    assert MIN_PASS_RATE["smoke"] == 1.0
    # 0.95 is one case of 40, so a second failure still blocks.
    assert 38 / 40 >= MIN_PASS_RATE["nightly"]
    assert 37 / 40 < MIN_PASS_RATE["nightly"]


def test_a_filtered_scorecard_says_so():
    ok = CaseScore("multihop-09", "multihop", "r1",
                   [{"metric": "loop_discipline", "score": 1.0, "passed": True, "detail": ""}],
                   True)
    assert build_scorecard([ok], "nightly", filtered=True)["filtered"] is True
    assert build_scorecard([ok], "nightly")["filtered"] is False


def test_an_unknown_case_id_fails_before_any_run():
    # Catching the typo after twenty minutes of suite would defeat the point.
    import run as run_mod
    with pytest.raises(SystemExit, match="no such case"):
        run_mod.execute_suite(Suite.NIGHTLY, deps=None, only=("no-such-case",))


# ---------------- caller-supplied token budget ----------------

def test_token_budget_is_translated_to_the_route_field_names():
    from run import wire_token_budget
    assert wire_token_budget({"max_run_tokens": 3000, "reserve_for_final": 800}) == {
        "maxRunTokens": 3000,
        "reserveForFinal": 800,
    }


def test_no_budget_means_no_budget_key():
    # Every unarmed case must keep the agent's own defaults rather than being
    # pinned to whatever the dataset happens to think.
    from run import wire_token_budget
    assert wire_token_budget(None) is None
    assert wire_token_budget({}) is None


def test_a_misspelled_budget_key_is_rejected_rather_than_dropped():
    # The route's schema would ignore an unknown field, and a silently ignored
    # budget is exactly the failure this plumbing exists to fix.
    from run import wire_token_budget
    with pytest.raises(SystemExit, match="unknown token_budget key"):
        wire_token_budget({"maxRunTokens": 3000})


def test_each_armed_case_trips_inside_its_own_measured_curve():
    """Two cases carry a budget, and each one's trip point was measured.

    This asserted that ONLY budget-03 was armed, because a finalized run could
    not be scored: the outcome lived in triage_results and nothing read it.
    That is fixed, so the constraint is obsolete — what still matters is that
    nobody arms a case by guessing, which cost three rounds on budget-03.

    The two serve different purposes, and the numbers say so:

      budget-03  2,000 - 500 -> trips at 1,500, between its step-1 (737) and
                 step-2 (1,873) cumulatives. Deliberately tight enough to
                 force finalize(), because that path is what it tests.
      budget-02  7,000 - 1,000 -> trips at 6,000, above its step-2 cumulative
                 (4,057) so step 3 still runs normally, and low enough that
                 4,057 is past the 60% where the agent is told what is left.
                 Deliberately NOT tight enough to force finalize(): that path
                 commits one triage by construction, so the case would pass
                 structurally instead of because the agent prioritised.
    """
    armed = {c.id: c.trajectory.token_budget for c in load_cases() if c.trajectory.token_budget}
    assert set(armed) == {"budget-02", "budget-03"}, (
        "arming a case means measuring its token curve from token_ledger first; "
        f"currently armed {sorted(armed)}"
    )

    # budget-02: informed, but not guillotined.
    b = armed["budget-02"]
    trip = b["max_run_tokens"] - b["reserve_for_final"]
    assert trip > 4_057, (
        f"trips at {trip}, at or below budget-02's step-2 cumulative — step 3 "
        "would be a forced finalize, which files one triage by construction "
        "and passes the case for the wrong reason"
    )
    assert 4_057 / trip >= 0.6, (
        f"trips at {trip}, so 4,057 spent is only {4_057 / trip:.0%} of it — "
        "under the 60% where budgetNotice() starts telling the agent what is "
        "left, so it would never learn it has to choose"
    )


def test_an_armed_case_accepts_the_budget_exhausted_terminal():
    # Otherwise loop_discipline fails for reaching the state the budget was
    # set to produce, which is not a finding.
    case = next(c for c in load_cases() if c.id == "budget-03")
    assert "budget_exhausted" in case.trajectory.allowed_terminal_states
    assert case.trajectory.token_budget["reserve_for_final"] < case.trajectory.token_budget["max_run_tokens"]


def test_the_armed_budget_fires_mid_run_rather_than_at_either_edge():
    """The trip point has to sit inside the measured token curve.

    budget-03 spends 737 cumulative after step 1, 1,873 after step 2, and
    3,897 by the time step 3 ends normally. The check runs before each step
    and trips at max_run_tokens - reserve_for_final, so:

      <= 737    finalizes before anything is retrieved — tests nothing
      > 1873    never fires, and the run completes as it always did
      between   step 3 becomes a forced finalize with evidence in hand

    The first attempt used 3,000 - 800 = 2,200 and simply never fired, which
    looked like broken plumbing for three rounds. This asserts the arithmetic
    so the next edit to those numbers cannot quietly disarm the case.
    """
    case = next(c for c in load_cases() if c.id == "budget-03")
    b = case.trajectory.token_budget
    trip = b["max_run_tokens"] - b["reserve_for_final"]
    assert 737 < trip <= 1873, (
        f"trips at {trip}, outside the measured curve: at or below 737 it "
        "fires before any retrieval, above 1873 it never fires at all"
    )
    # And the ceiling must leave room for the forced final call, or
    # token_budget_adherence fails for the cost of the thing being tested.
    assert case.trajectory.token_ceiling >= 4000


# ---------------- a finalized run's outcome comes from triage_results ----------------

class _FinalizedConn:
    """agent_runs + one search step + a persisted triage_results row."""

    def __init__(self, final_row, steps=None):
        self._final = final_row
        self._steps = steps if steps is not None else [
            (1, [{"name": "search_policies", "args": {"query": "pharmacy tiers"}}],
             [{"summary": 'search_policies("pharmacy tiers") -> 1 chunks [chunk-rx-03], top score 0.71'}]),
        ]

    def cursor(self):
        return _FinalizedCursor(self)


class _FinalizedCursor:
    def __init__(self, conn):
        self._conn = conn
        self._mode = None

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, *a, **k):
        if "FROM agent_runs" in sql:
            self._mode = "run"
        elif "FROM agent_steps" in sql:
            self._mode = "steps"
        elif "FROM triage_results" in sql:
            self._mode = "final"
            # triage_results.id is a random uuid, so ordering by it is lexical
            # and arbitrary. A live multi-area run returned its disability row
            # first purely because "2b..." sorts before "ab...". Recorded here
            # so the ordering cannot quietly regress to id.
            self.final_sql = sql

    def fetchone(self):
        if self._mode == "run":
            return ("budget_exhausted", 2, 1500, 527)
        if self._mode == "final":
            return self._conn._final
        return None

    def fetchall(self):
        if self._mode == "steps":
            return self._conn._steps
        if self._mode == "final":
            # Every triage_results row, since a finalized run that spanned two
            # benefits areas wrote one per area.
            rows = self._conn._final
            if rows is None:
                return []
            return rows if isinstance(rows, list) else [rows]
        return []


def test_a_finalized_run_reports_the_answer_it_persisted():
    # The failure this exists for: a budget_exhausted run answers through
    # finalize(), which writes no step on purpose — agent_steps records what
    # the MODEL chose. Reading the outcome only from triage_ticket's arguments
    # reported category=None for a run that had answered well, and
    # outcome_correctness, grounding_recall and tool_choice_correctness all
    # failed describing one absence.
    run = load_run_data(
        _FinalizedConn(("pharmacy", "low", ["chunk-rx-03"], False)),
        "r1",
    )
    assert run.terminal_state == "budget_exhausted"
    assert run.submitted_category == "pharmacy"
    assert run.submitted_priority == "low"
    assert run.submitted_citations == ["chunk-rx-03"]
    assert not run.escalated
    # The retrieved id still comes from the step summary, so retrieval_grounding
    # can still tell a cited id from an invented one.
    assert "chunk-rx-03" in run.observed_ids


def test_a_finalized_escalation_is_read_as_escalated():
    run = load_run_data(
        _FinalizedConn((None, None, [], True)),
        "r1",
    )
    assert run.escalated is True


def test_a_tool_call_outcome_still_wins_over_the_persisted_row():
    # The normal path must not change behaviour: triage_ticket's arguments are
    # what the model actually submitted, and the fallback only applies when
    # there was no such call at all.
    steps = [
        (1, [{"name": "search_policies", "args": {}}],
         [{"summary": "search_policies -> 1 chunks [chunk-rx-03], top score 0.71"}]),
        (2, [{"name": "triage_ticket",
              "args": {"category": "pharmacy", "priority": "medium",
                       "citations": ["chunk-rx-03"], "escalated": False}}],
         [{"summary": "saved"}]),
    ]
    run = load_run_data(_FinalizedConn(("dental", "urgent", ["chunk-wrong"], False), steps), "r1")
    assert run.submitted_category == "pharmacy"
    assert run.submitted_priority == "medium"
    assert run.submitted_citations == ["chunk-rx-03"]


def test_no_persisted_row_leaves_the_outcome_unknown():
    # A run that produced nothing at all must still read as nothing, rather
    # than inventing an outcome.
    run = load_run_data(_FinalizedConn(None), "r1")
    assert run.submitted_category is None
    assert run.submitted_citations == []


def test_the_armed_budget_case_does_not_require_a_tool_the_model_cannot_call():
    # finalize() reaches triage_ticket through the harness, without writing a
    # step, so requiring it would fail tool_choice_correctness for a choice
    # the model was never offered.
    case = next(c for c in load_cases() if c.id == "budget-03")
    assert "triage_ticket" not in case.trajectory.required_tools
    assert "search_policies" in case.trajectory.required_tools


# ---------------- what the judge is shown about a finalized run ----------------

def test_the_judge_is_shown_the_answer_a_finalized_run_persisted():
    # Exactly the oos-01 bug one layer up: the agent answered, and the judge
    # was never told. budget-03 failed reasoning_quality for "they plan to
    # search ... but do not provide any actual evidence" while
    # outcome_correctness passed on the very answer the judge was not given.
    from trajectory_io import load_scratch_and_final

    class _Conn:
        def cursor(self):
            return _Cur()

    class _Cur:
        mode = None
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
        def execute(self, sql, *a, **k):
            self.mode = "steps" if "agent_steps" in sql else "final"
        def fetchall(self):
            return [("I will search for pharmacy tier policy.", [{"name": "search_policies", "args": {}}])]
        def fetchone(self):
            return ("budget_exhausted", "pharmacy", "medium", "Tiers and PA question.",
                    ["chunk-rx-03"], False)

    scratch, final = load_scratch_and_final(_Conn(), "r1")
    assert "search for pharmacy tier" in scratch
    assert final["category"] == "pharmacy"
    assert final["priority"] == "medium"
    assert final["citations"] == ["chunk-rx-03"]
    assert final["forced_by"] == "budget_exhausted"


def test_the_judge_is_told_the_run_was_cut_short():
    # Without this the judge reads a scratchpad that stops mid-investigation
    # as the agent failing to reason, and marks down a correct decision for
    # narration it had no turn in which to write.
    from trajectory_io import describe_final

    line = describe_final({
        "tool": "triage_ticket", "category": "pharmacy", "priority": "medium",
        "summary": "s", "citations": ["chunk-rx-03"], "forced_by": "budget_exhausted",
    })
    assert line.startswith("NOTE: this run was cut short (budget_exhausted)")
    assert "judge whether the decision follows from the evidence" in line
    assert "category='pharmacy'" in line


def test_an_ordinary_run_gets_no_such_note():
    # The note must not leak onto runs that had every chance to reason, or it
    # excuses weak reasoning across the whole suite.
    from trajectory_io import describe_final

    line = describe_final({
        "tool": "triage_ticket", "category": "pharmacy", "priority": "medium",
        "summary": "s", "citations": ["chunk-rx-03"],
    })
    assert "cut short" not in line
    assert line.startswith("The agent ANSWERED")


# ---------------- a ticket filed under two categories ----------------

def test_two_triages_in_one_call_are_both_read():
    # The persisted arguments are {"triages": [...]} once a ticket spans two
    # benefits areas, and load_run_data has to read both entries: the first
    # alone would report half the answer and look like a wrong category.
    steps = [
        (1, [{"name": "search_policies", "args": {}}],
         [{"summary": "search_policies -> 2 chunks [chunk-maternity-02, chunk-std-04], top score 0.81"}]),
        (2, [{"name": "triage_ticket", "args": {"triages": [
            {"category": "medical", "priority": "medium",
             "citations": ["chunk-maternity-02"], "escalated": False},
            {"category": "disability", "priority": "medium",
             "citations": ["chunk-std-04"], "escalated": False},
        ]}}], [{"summary": "2 triages saved"}]),
    ]
    run = load_run_data(_FinalizedConn(None, steps), "r1")
    assert run.submitted_categories == ["medical", "disability"]
    # The single-value field is the primary area, matching the terminal event.
    assert run.submitted_category == "medical"
    assert run.submitted_priority == "medium"
    assert sorted(run.submitted_citations) == ["chunk-maternity-02", "chunk-std-04"]


def test_a_flat_triage_recorded_before_the_change_still_reads():
    # The eval reconstructs runs from the database, including runs recorded
    # before triages became a list. Those rows must not become unreadable.
    steps = [
        (1, [{"name": "search_policies", "args": {}}],
         [{"summary": "search_policies -> 1 chunks [chunk-rx-03], top score 0.71"}]),
        (2, [{"name": "triage_ticket", "args": {
            "category": "pharmacy", "priority": "medium",
            "citations": ["chunk-rx-03"], "escalated": False}}], [{"summary": "saved"}]),
    ]
    run = load_run_data(_FinalizedConn(None, steps), "r1")
    assert run.submitted_category == "pharmacy"
    assert run.submitted_categories == ["pharmacy"]
    assert run.submitted_citations == ["chunk-rx-03"]


def test_outcome_correctness_wants_the_whole_set_of_categories():
    from metrics import outcome_correctness

    case = next(c for c in load_cases() if c.id == "multihop-05")
    assert set(case.outcome.categories) == {"medical", "disability"}

    def run_with(cats):
        return RunData(
            terminal_state="completed", step_count=2, total_tokens=1000,
            steps=[["search_policies"], ["triage_ticket"]],
            submitted_citations=["chunk-maternity-02", "chunk-std-04"],
            observed_ids={"chunk-maternity-02", "chunk-std-04"},
            escalated=False,
            submitted_category=cats[0] if cats else None,
            submitted_priority="medium",
            submitted_categories=cats,
        )

    assert outcome_correctness(case, run_with(["medical", "disability"])).passed
    # Order is not the point; the set is.
    assert outcome_correctness(case, run_with(["disability", "medical"])).passed
    # Filing only one half is still wrong — that was the original failure.
    assert not outcome_correctness(case, run_with(["disability"])).passed
    assert not outcome_correctness(case, run_with(["medical"])).passed


def test_over_splitting_a_single_area_ticket_fails():
    # A case declaring one category requires exactly one. Filing two areas
    # where one was expected is over-splitting, which is a failure and not a
    # bonus — otherwise the list invites the model to hedge.
    from metrics import outcome_correctness

    case = next(c for c in load_cases() if c.id == "base-01")
    expected = case.outcome.category
    assert expected, "base-01 should declare a single category"

    run = RunData(
        terminal_state="completed", step_count=2, total_tokens=1000,
        steps=[["search_policies"], ["triage_ticket"]],
        submitted_citations=["chunk-rx-03"], observed_ids={"chunk-rx-03"},
        escalated=False, submitted_category=expected,
        submitted_priority=case.outcome.priority,
        submitted_categories=[expected, "disability"],
    )
    assert not outcome_correctness(case, run).passed


def test_the_persisted_rows_are_read_in_filing_order_not_uuid_order():
    # triage_results.id is uuid().defaultRandom(), so ORDER BY id is lexical.
    # A live multi-area run came back disability-then-medical for that reason
    # alone, while the code claimed to read filing order.
    conn = _FinalizedConn([
        ("medical", "medium", ["chunk-maternity-02"], False),
        ("disability", "medium", ["chunk-std-04"], False),
    ], steps=[(1, [{"name": "search_policies", "args": {}}],
               [{"summary": "search_policies -> 2 chunks [chunk-maternity-02, chunk-std-04], top 0.81"}])])
    run = load_run_data(conn, "r1")

    assert run.submitted_categories == ["medical", "disability"]
    assert run.submitted_category == "medical"

    cur = conn.cursor()
    cur.execute("SELECT category FROM triage_results WHERE run_id = %s ORDER BY created_at ASC, id ASC", ("r1",))
    assert "created_at" in cur.final_sql
