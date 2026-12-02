import { describe, expect, it, vi } from "vitest";
import { z } from "zod";
import { AgentHarness, MemoryRunStore } from "../src/harness.js";
import { ToolRegistry } from "../src/registry.js";
import { FakeProvider, type ScriptedTurn } from "../src/testing/fake-provider.js";
import { buildRegistry, SYSTEM_PROMPT, triageResultSchema, triageSubmissionSchema } from "../src/tools.js";
import { budgetNotice } from "../src/loop.js";
import type { AgentEvent, TriageRequest } from "../src/types.js";

const TICKET: TriageRequest = {
  ticketId: "T-100",
  subject: "Adding spouse after job loss",
  body: "My spouse lost her job last week. Can I add her to my plan mid-year?",
};

const FINAL = {
  category: "enrollment",
  priority: "high",
  summary: "QLE: spousal loss of coverage; special enrollment applies.",
  citations: ["chunk-qle-12"],
  escalated: false,
};

function buildTestRegistry() {
  const registry = new ToolRegistry();
  const calls: Array<{ name: string; args: unknown }> = [];
  registry.register({
    name: "search_policies",
    description: "search",
    // Mirrors the real tool: coercion is part of what these tests exercise.
    schema: z.object({ query: z.string().min(3), k: z.coerce.number().int().default(5) }),
    handler: async (args) => {
      calls.push({ name: "search_policies", args });
      return {
        data: [{ chunkId: "chunk-qle-12", text: "QLE special enrollment...", score: 0.91 }],
        summary: "1 chunk, top 0.91",
      };
    },
  });
  registry.register({
    name: "triage_ticket",
    description: "terminal",
    // The real schema, not triageResultSchema. While this declared the flat
    // shape, the loop could cast a submission straight to TriageResult and
    // put {triages:[...]} on the terminal event with every loop test still
    // green. A fake whose contract is looser than the real one hides exactly
    // the bugs these tests exist to catch.
    schema: triageSubmissionSchema,
    terminal: true,
    handler: async (args) => {
      calls.push({ name: "triage_ticket", args });
      return { data: { saved: true }, summary: "saved" };
    },
  });
  return { registry, calls };
}

async function collect(turns: ScriptedTurn[], opts: Parameters<AgentHarness["run"]>[1] = {}) {
  const { registry, calls } = buildTestRegistry();
  const provider = new FakeProvider(turns);
  const store = new MemoryRunStore();
  const harness = new AgentHarness({
    providers: { ollama: provider },
    defaultProvider: "ollama",
    registryFor: () => registry,
    store,
    systemPrompt: "test system prompt",
  });
  const events: AgentEvent[] = [];
  for await (const e of harness.run(TICKET, opts)) events.push(e);
  const terminal = events.find((e) => e.type === "terminal");
  return { events, terminal, store, calls, provider };
}

describe("agent loop", () => {
  it("completes cleanly when the model gathers evidence then calls triage_ticket", async () => {
    const { terminal, store, calls } = await collect([
      { text: "Searching policies.", toolCalls: [{ name: "search_policies", input: { query: "spouse loss of coverage QLE", k: 5 } }] },
      { text: "Evidence sufficient.", toolCalls: [{ name: "triage_ticket", input: FINAL }] },
    ]);
    expect(terminal).toMatchObject({ state: "completed", result: FINAL });
    expect(calls.map((c) => c.name)).toEqual(["search_policies", "triage_ticket"]);
    expect(store.steps).toHaveLength(2);
    expect(store.ledger).toHaveLength(2);
    const run = [...store.runs.values()][0];
    expect(run).toMatchObject({ terminalState: "completed", stepCount: 2 });
  });

  it("hits max_steps and forces a best-effort finalization with tools disabled", async () => {
    const searchTurn = (i: number): ScriptedTurn => ({
      toolCalls: [{ name: "search_policies", input: { query: `angle ${i} on the ticket`, k: 5 } }],
    });
    const { terminal, provider } = await collect(
      [
        searchTurn(1),
        searchTurn(2),
        { text: `{"category":"enrollment","priority":"high","summary":"best effort","citations":["chunk-qle-12"],"escalated":false}` },
      ],
      { maxSteps: 2 },
    );
    expect(terminal).toMatchObject({ state: "max_steps" });
    expect((terminal as Extract<AgentEvent, { type: "terminal" }>).result?.summary).toBe("best effort");
    const finalReq = provider.requests.at(-1)!;
    expect(finalReq.tools).toHaveLength(0);
    expect(finalReq.system).toContain("finalized");
  });

  it("nudges on a repeated identical tool call, then forces finalization on the third", async () => {
    const same = { name: "search_policies", input: { k: 5, query: "spouse coverage" } };
    const sameReordered = { name: "search_policies", input: { query: "spouse coverage", k: 5 } };
    const { events, terminal } = await collect([
      { toolCalls: [same] },
      { toolCalls: [sameReordered] }, // key order differs; stableStringify must still match
      { toolCalls: [same] },
      { text: `{"category":"enrollment","priority":"high","summary":"forced","citations":[],"escalated":false}` },
    ]);
    const guards = events.filter((e) => e.type === "loop_guard");
    expect(guards.map((g) => (g as { action: string }).action)).toEqual(["nudged", "forcing_final"]);
    expect(terminal).toMatchObject({ state: "max_steps" });
  });

  it("surfaces a validation error for self-correction, then completes", async () => {
    const { events, terminal } = await collect([
      { toolCalls: [{ name: "search_policies", input: { query: "ab" } }] }, // too short -> Zod fail
      { toolCalls: [{ name: "search_policies", input: { query: "spouse loss of coverage", k: 5 } }] },
      { toolCalls: [{ name: "triage_ticket", input: FINAL }] },
    ]);
    const errorResult = events.find((e) => e.type === "tool_result" && e.isError);
    expect(errorResult).toBeDefined();
    expect(terminal).toMatchObject({ state: "completed" });
  });

  it("stops with budget_exhausted before starting a step it cannot afford", async () => {
    const { terminal, store } = await collect(
      [
        { toolCalls: [{ name: "search_policies", input: { query: "spouse coverage rules" } }], usage: { inputTokens: 45_000, outputTokens: 15_000 } },
        { text: `{"category":"enrollment","priority":"high","summary":"budget","citations":[],"escalated":false}` },
      ],
      { tokenBudget: { maxRunTokens: 60_000, reserveForFinal: 3_000 } },
    );
    expect(terminal).toMatchObject({ state: "budget_exhausted" });
    const run = [...store.runs.values()][0];
    expect(run.terminalState).toBe("budget_exhausted");
  });

  it("nudges once when the model answers in prose, finalizes on the second bare answer", async () => {
    const { terminal, provider } = await collect([
      { text: "The answer is that a QLE applies." },
      { text: "As I said, a QLE applies." },
      { text: `{"category":"enrollment","priority":"high","summary":"no terminal tool","citations":[],"escalated":false}` },
    ]);
    expect(terminal).toMatchObject({ state: "no_terminal_tool" });
    // The nudge landed in the message history of the second request.
    const secondReq = provider.requests[1];
    const flat = JSON.stringify(secondReq.messages);
    expect(flat).toContain("Do not answer in prose");
  });

  it("aborts when the client disconnects", async () => {
    const abort = new AbortController();
    abort.abort();
    const { terminal, store } = await collect(
      [{ toolCalls: [{ name: "search_policies", input: { query: "spouse coverage" } }] }],
      { signal: abort.signal },
    );
    expect(terminal).toMatchObject({ state: "aborted" });
    expect([...store.runs.values()][0].terminalState).toBe("aborted");
  });
});

describe("run totals when the consumer stops at terminal", () => {
  it("records the step count too, which step_efficiency scores against", async () => {
    const { registry } = buildTestRegistry();
    const store = new MemoryRunStore();
    const harness = new AgentHarness({
      providers: {
        ollama: new FakeProvider([
          { text: "Searching.", toolCalls: [{ name: "search_policies", input: { query: "spouse loss of coverage", k: 5 } }] },
          { text: "Searching again.", toolCalls: [{ name: "search_policies", input: { query: "qualifying life event", k: 5 } }] },
          { text: "Done.", toolCalls: [{ name: "triage_ticket", input: FINAL }] },
        ]),
      },
      defaultProvider: "ollama",
      registryFor: () => registry,
      store,
      systemPrompt: "test system prompt",
    });

    for await (const event of harness.run(TICKET)) {
      if (event.type === "terminal") break;
    }

    const run = [...store.runs.values()][0] as Record<string, unknown>;
    expect(run.stepCount).toBe(3);
  });

  it("records token usage even if the generator is disposed early", async () => {
    // The SSE route breaks out of the for-await on the terminal event, which
    // disposes the loop generator before its return value — the authoritative
    // totals — is ever observed. The run row must still be right.
    const { registry } = buildTestRegistry();
    const store = new MemoryRunStore();
    const harness = new AgentHarness({
      providers: {
        ollama: new FakeProvider([
          { text: "Searching.", toolCalls: [{ name: "search_policies", input: { query: "spouse loss of coverage", k: 5 } }] },
          { text: "Done.", toolCalls: [{ name: "triage_ticket", input: FINAL }] },
        ]),
      },
      defaultProvider: "ollama",
      registryFor: () => registry,
      store,
      systemPrompt: "test system prompt",
    });

    for await (const event of harness.run(TICKET)) {
      if (event.type === "terminal") break;
    }

    const run = [...store.runs.values()][0] as Record<string, number | string>;
    expect(run.terminalState).toBe("completed");
    expect(run.totalInputTokens).toBeGreaterThan(0);
    expect(run.totalOutputTokens).toBeGreaterThan(0);
  });
});

describe("validation retry budget", () => {
  it("gives each step its own correction, so an early slip doesn't doom a later one", async () => {
    // The live run spent its single retry on a bad `k` at step 1, leaving none
    // for a different tool's wrong argument name at step 3, which ended the
    // run in tool_failure.
    const { terminal, calls } = await collect([
      { text: "Searching.", toolCalls: [{ name: "search_policies", input: { query: "spouse loss of coverage", k: "oops" } }] },
      { text: "Retrying.", toolCalls: [{ name: "search_policies", input: { query: "spouse loss of coverage", k: 5 } }] },
      { text: "Searching again.", toolCalls: [{ name: "search_policies", input: { q: "wrong field name" } }] },
      { text: "Retrying.", toolCalls: [{ name: "search_policies", input: { query: "qualifying life event", k: 5 } }] },
      { text: "Done.", toolCalls: [{ name: "triage_ticket", input: FINAL }] },
    ]);

    expect(terminal).toMatchObject({ state: "completed" });
    expect(calls.map((c) => c.name).filter((n) => n === "search_policies")).toHaveLength(2);
  });

  it("still gives up when the same step fails validation twice", async () => {
    const { terminal } = await collect([
      { text: "Searching.", toolCalls: [{ name: "search_policies", input: { q: "wrong" } }] },
      { text: "Retrying.", toolCalls: [{ name: "search_policies", input: { query: "ok now", k: 5 } }] },
      { text: "Done.", toolCalls: [{ name: "triage_ticket", input: FINAL }] },
    ]);

    expect(terminal).toMatchObject({ state: "completed" });
  });

  it("caps corrections across the run so a confused model can't burn every step", async () => {
    // Distinct wrong arguments each time, so this exercises the validation cap
    // rather than the repeated-call loop guard (which fires on identical calls).
    const guessing = (field: string) => ({
      text: "Guessing.",
      toolCalls: [{ name: "search_policies", input: { [field]: "spouse coverage" } }],
    });
    const { terminal } = await collect([
      guessing("q"),
      guessing("search"),
      guessing("text"),
      guessing("term"),
      { text: JSON.stringify(FINAL) }, // finalize()'s tools-disabled best-effort call
    ]);

    expect(terminal).toMatchObject({ state: "tool_failure" });
  });
});

describe("narrated tool calls and finalize validation", () => {
  it("names the narrated call in the nudge, and the model can recover from it", async () => {
    // llama3.1 wrote "triage_ticket()" as prose instead of emitting a call.
    const { terminal, calls, provider } = await collect([
      { text: "Searching.", toolCalls: [{ name: "search_policies", input: { query: "spouse loss of coverage", k: 5 } }] },
      { text: "Evidence is sufficient.\n\ntriage_ticket()" },
      { text: "Calling it properly.", toolCalls: [{ name: "triage_ticket", input: FINAL }] },
    ]);

    const sent = JSON.stringify(provider.requests);
    expect(sent).toContain("You wrote");
    expect(sent).toContain("triage_ticket()");
    expect(sent).toContain("That is not a tool call and nothing ran");
    expect(terminal).toMatchObject({ state: "completed" });
    expect(calls.map((c) => c.name)).toEqual(["search_policies", "triage_ticket"]);
  });

  it("falls back to the generic nudge when the model just wrote prose", async () => {
    const { provider } = await collect([
      { text: "Searching.", toolCalls: [{ name: "search_policies", input: { query: "spouse loss of coverage", k: 5 } }] },
      { text: "The spouse may enroll within 31 days." },
      { text: "Right.", toolCalls: [{ name: "triage_ticket", input: FINAL }] },
    ]);

    expect(JSON.stringify(provider.requests)).toContain("Do not answer in prose");
  });

  it("coerces the loose JSON a finalized run returns", async () => {
    // The live run finalized with escalated as the string "false".
    const { terminal } = await collect([
      { text: "Prose." },
      { text: "More prose." },
      { text: JSON.stringify({ ...FINAL, escalated: "false", category: " Enrollment " }) },
    ]);

    expect(terminal).toMatchObject({
      state: "no_terminal_tool",
      result: { escalated: false, category: "enrollment" },
    });
  });

  it("discards a finalized result whose category is outside the taxonomy", async () => {
    // The live run finalized with category "benefits", which does not exist.
    const { terminal, events } = await collect([
      { text: "Prose." },
      { text: "More prose." },
      { text: JSON.stringify({ ...FINAL, category: "benefits" }) },
    ]);

    expect(terminal).toMatchObject({ state: "no_terminal_tool" });
    expect((terminal as { result?: unknown }).result).toBeUndefined();
    expect(events.some((e) => e.type === "loop_guard" && e.action === "final_rejected")).toBe(true);
  });
});

describe("cost accounting", () => {
  // FakeProvider reports model "fake-model"; price it like a hosted model in
  // one case and like local inference in the other.
  const PAID = { "fake-model": { inputPerMTok: 3, outputPerMTok: 15 } };
  const FREE = { "fake-model": { inputPerMTok: 0, outputPerMTok: 0 } };

  async function runWith(
    providers: Record<string, FakeProvider>,
    defaultProvider: string,
    pricing: Record<string, { inputPerMTok: number; outputPerMTok: number }>,
  ) {
    const { registry } = buildTestRegistry();
    const store = new MemoryRunStore();
    const harness = new AgentHarness({
      providers: providers as never,
      defaultProvider: defaultProvider as never,
      registryFor: () => registry,
      store,
      systemPrompt: "test system prompt",
      pricing,
    });
    for await (const event of harness.run(TICKET)) {
      if (event.type === "terminal") break;
    }
    return [...store.runs.values()][0] as Record<string, number>;
  }

  it("prices a priced model instead of recording zero", async () => {
    const run = await runWith(
      {
        anthropic: new FakeProvider(
          [
            { text: "Searching.", toolCalls: [{ name: "search_policies", input: { query: "spouse loss of coverage", k: 5 } }] },
            { text: "Done.", toolCalls: [{ name: "triage_ticket", input: FINAL }] },
          ],
          "anthropic",
        ),
      },
      "anthropic",
      PAID,
    );

    expect(run.totalInputTokens).toBeGreaterThan(0);
    expect(run.totalCostUsd).toBeGreaterThan(0);
  });

  it("records zero for a local model, which genuinely costs nothing", async () => {
    const run = await runWith(
      {
        ollama: new FakeProvider([
          { text: "Searching.", toolCalls: [{ name: "search_policies", input: { query: "spouse loss of coverage", k: 5 } }] },
          { text: "Done.", toolCalls: [{ name: "triage_ticket", input: FINAL }] },
        ]),
      },
      "ollama",
      FREE,
    );

    expect(run.totalInputTokens).toBeGreaterThan(0);
    expect(run.totalCostUsd).toBe(0);
  });
});

describe("persisted tool arguments", () => {
  it("stores the validated form, so the eval reads ids and not raw JSON text", async () => {
    // llama3.1 sends citations as a JSON string; coercion fixes the call, but
    // the eval reads agent_steps.tool_calls, so persisting the raw text scored
    // a correct answer as a fabricated citation.
    const { store } = await collect([
      { text: "Searching.", toolCalls: [{ name: "search_policies", input: { query: "spouse loss of coverage", k: "5" } }] },
      { text: "Done.", toolCalls: [{ name: "triage_ticket", input: { ...FINAL, citations: '["chunk-qle-12"]' } }] },
    ]);

    const steps = [...store.steps];
    // Nested under triages[] since a ticket can file one entry per benefits
    // area. This is the shape evals/load_run_data() reads, so the two have to
    // agree: that reader handles both the submission and the older flat form.
    const triage = steps.flatMap((s) => s.toolCalls).find((c) => c.name === "triage_ticket");
    const filed = (triage?.args as { triages: { citations: string[] }[] }).triages;
    expect(filed).toHaveLength(1);
    expect(filed[0].citations).toEqual(["chunk-qle-12"]);

    const search = steps.flatMap((s) => s.toolCalls).find((c) => c.name === "search_policies");
    expect((search?.args as { k: number }).k).toBe(5);
  });

  it("keeps the raw arguments when validation failed, which is the diagnostic", async () => {
    const { store } = await collect([
      { text: "Guessing.", toolCalls: [{ name: "search_policies", input: { q: "wrong field" } }] },
      { text: "Retrying.", toolCalls: [{ name: "search_policies", input: { query: "spouse loss of coverage", k: 5 } }] },
      { text: "Done.", toolCalls: [{ name: "triage_ticket", input: FINAL }] },
    ]);

    const failed = [...store.steps][0].toolCalls[0];
    expect(failed.args).toEqual({ q: "wrong field" });
  });
});

describe("escalation after an ungrounded triage is refused", () => {
  /**
   * The loop-level counterpart to the registry tests: a rejected triage has to
   * lead the model somewhere, and the only honest exit when nothing was
   * retrieved is escalate_to_human. Built against the real buildRegistry so
   * the grounding check under test is the production one.
   */
  async function runOutOfScope(turns: ScriptedTurn[]) {
    const escalations: Array<{ ticketId: string; reason: string }> = [];
    const registry = buildRegistry({
      searchPolicies: async () => [],
      findSimilarTickets: async () => [],
      saveTriage: async () => {
        throw new Error("saveTriage must not be reached for an out-of-scope ticket");
      },
      escalate: async (ticketId: string, reason: string) => {
        escalations.push({ ticketId, reason });
      },
    });
    const store = new MemoryRunStore();
    const harness = new AgentHarness({
      providers: { ollama: new FakeProvider(turns) },
      defaultProvider: "ollama",
      registryFor: () => registry,
      store,
      systemPrompt: SYSTEM_PROMPT,
    });
    const events: AgentEvent[] = [];
    for await (const e of harness.run({
      ticketId: "oos-01",
      subject: "Payroll direct deposit",
      body: "My paycheck went to the wrong bank account. Can you fix my direct deposit?",
    })) {
      events.push(e);
    }
    return { events, terminal: events.find((e) => e.type === "terminal"), escalations };
  }

  it("turns a no-evidence triage attempt into an escalation", async () => {
    const { terminal, escalations } = await runOutOfScope([
      {
        text: "Searching.",
        toolCalls: [{ name: "search_policies", input: { query: "direct deposit wrong account", k: 5 } }],
      },
      {
        text: "Nothing found, but I will categorise it anyway.",
        toolCalls: [
          {
            name: "triage_ticket",
            input: {
              category: "plan_administration",
              priority: "low",
              summary: "Direct deposit correction.",
              citations: [],
              escalated: false,
            },
          },
        ],
      },
      {
        text: "Understood — out of scope.",
        toolCalls: [
          {
            name: "escalate_to_human",
            input: { ticketId: "oos-01", reason: "Payroll request; outside the benefits policy corpus." },
          },
        ],
      },
    ]);

    // "completed" means the loop terminated through a terminal tool; which
    // one it was lives in the tool calls and in triage_results.escalated.
    expect(terminal).toMatchObject({ state: "completed" });
    expect(escalations).toHaveLength(1);
    expect(escalations[0].reason).toContain("Payroll");
  });

  it("lets the agent escalate directly off an empty search, with no refusal needed", async () => {
    const { terminal, escalations } = await runOutOfScope([
      {
        text: "Searching.",
        toolCalls: [{ name: "search_policies", input: { query: "parking permit garage", k: 5 } }],
      },
      {
        text: "The corpus does not cover this.",
        toolCalls: [
          {
            name: "escalate_to_human",
            input: { ticketId: "oos-01", reason: "Facilities request; no policy evidence exists." },
          },
        ],
      },
    ]);

    expect(terminal).toMatchObject({ state: "completed" });
    expect(escalations).toHaveLength(1);
  });
});

describe("provider failover visibility", () => {
  /** Runs with anthropic failing on its first turn and ollama healthy. */
  async function failover(
    err: Error,
    opts: Parameters<AgentHarness["run"]>[1] = {},
  ): Promise<{ events: AgentEvent[]; logs: string[] }> {
    const { registry } = buildTestRegistry();
    const harness = new AgentHarness({
      providers: {
        anthropic: new FakeProvider([{ throwError: err }], "anthropic"),
        ollama: new FakeProvider(
          [
            { text: "Searching.", toolCalls: [{ name: "search_policies", input: { query: "spouse loss of coverage", k: 5 } }] },
            { text: "Done.", toolCalls: [{ name: "triage_ticket", input: FINAL }] },
          ],
          "ollama",
        ),
      },
      defaultProvider: "anthropic",
      registryFor: () => registry,
      store: new MemoryRunStore(),
      systemPrompt: "test system prompt",
    });

    // The harness logs the provider error deliberately; capture it rather than
    // letting a passing test print a scary line on every run.
    const logs: string[] = [];
    const spy = vi.spyOn(console, "error").mockImplementation((...args: unknown[]) => {
      logs.push(args.map(String).join(" "));
    });
    const events: AgentEvent[] = [];
    try {
      for await (const event of harness.run(TICKET, opts)) {
        events.push(event);
        if (event.type === "terminal") break;
      }
    } finally {
      spy.mockRestore();
    }
    return { events, logs };
  }

  it("emits provider_failover carrying the reason, before the fallback starts", async () => {
    // Every live run has dropped from Claude to llama3.1 with no explanation,
    // because the reason went only to a tracing event that is off by default.
    const err = Object.assign(new Error("404 model not found"), { status: 404 });
    const { events } = await failover(err);

    const failoverIdx = events.findIndex((e) => e.type === "provider_failover");
    expect(failoverIdx).toBeGreaterThanOrEqual(0);
    expect(events[failoverIdx]).toMatchObject({
      type: "provider_failover",
      from: "anthropic",
      to: "ollama",
    });
    const reason = (events[failoverIdx] as { reason: string }).reason;
    expect(reason).toContain("404 model not found");
    expect(reason).toContain("status=404");

    // Ordering matters: a client reading the stream in order must see why the
    // provider changed before it sees the new one start.
    const secondStart = events.findIndex(
      (e, i) => i > failoverIdx && e.type === "run_started",
    );
    expect(secondStart).toBeGreaterThan(failoverIdx);
    expect(events[secondStart]).toMatchObject({ provider: "ollama" });
  });

  it("unwraps the cause chain, so a transport failure names itself", async () => {
    const err = new Error("fetch failed");
    (err as { cause?: unknown }).cause = Object.assign(new Error("connect ECONNREFUSED 127.0.0.1:443"), {
      code: "ECONNREFUSED",
    });
    const { events } = await failover(err);
    const reason = (events.find((e) => e.type === "provider_failover") as { reason: string }).reason;
    expect(reason).toContain("code=ECONNREFUSED");
    expect(reason).toContain("cause=connect ECONNREFUSED 127.0.0.1:443");
  });

  it("logs the failure server-side, naming the provider and model", async () => {
    const { logs } = await failover(Object.assign(new Error("401 invalid x-api-key"), { status: 401 }));
    expect(logs).toHaveLength(1);
    expect(logs[0]).toContain("provider anthropic (fake-model) failed");
    expect(logs[0]).toContain("status=401");
  });

  it("still logs when the provider is pinned and the error is rethrown", async () => {
    // A pinned provider does not fail over, so the thrown error is all the
    // caller gets — and the harness is the only place that saw the cause.
    const { registry } = buildTestRegistry();
    const harness = new AgentHarness({
      providers: {
        anthropic: new FakeProvider([{ throwError: new Error("529 overloaded") }], "anthropic"),
        ollama: new FakeProvider([], "ollama"),
      },
      defaultProvider: "ollama",
      registryFor: () => registry,
      store: new MemoryRunStore(),
      systemPrompt: "test system prompt",
    });

    const logs: string[] = [];
    const spy = vi.spyOn(console, "error").mockImplementation((...args: unknown[]) => {
      logs.push(args.map(String).join(" "));
    });
    await expect(async () => {
      for await (const _ of harness.run(TICKET, { provider: "anthropic" })) {
        // drain
      }
    }).rejects.toThrow("529 overloaded");
    spy.mockRestore();

    expect(logs.some((l) => l.includes("provider anthropic") && l.includes("529 overloaded"))).toBe(true);
  });
});

describe("a finalized run records its answer", () => {
  it("persists through the terminal tool, so triage_results gets a row", async () => {
    // The bug: finalize() streamed a validated result and wrote nothing.
    // triage_results had no row for a budget_exhausted run, so the answer
    // reached the caller and left no record — no history, no audit, nothing
    // for get_eval_metrics. It surfaced as three red eval metrics reporting
    // category=None, which reads as the agent answering badly under
    // constraint when its answer was simply never written down.
    const { terminal, calls } = await collect(
      [
        {
          toolCalls: [{ name: "search_policies", input: { query: "spouse loss of coverage" } }],
          usage: { inputTokens: 1_400, outputTokens: 200 },
        },
        { text: JSON.stringify(FINAL) },
      ],
      { tokenBudget: { maxRunTokens: 2_000, reserveForFinal: 500 } },
    );

    expect(terminal).toMatchObject({ state: "budget_exhausted", result: FINAL });
    // The finalized result went through the same tool the normal path uses,
    // rather than a second copy of saveTriage that could drift from it.
    expect(calls.map((c) => c.name)).toEqual(["search_policies", "triage_ticket"]);
    const filed = (calls.at(-1)!.args as { triages: Record<string, unknown>[] }).triages;
    expect(filed).toHaveLength(1);
    expect(filed[0]).toMatchObject({ category: FINAL.category, citations: FINAL.citations });
  });

  it("does not write a step for the forced call, because the model did not choose it", async () => {
    // agent_steps is the record of what the MODEL decided. A forced call
    // written there would make tool_choice_correctness pass for a choice
    // nobody made — the provenance problem this project keeps hitting.
    const { store } = await collect(
      [
        {
          toolCalls: [{ name: "search_policies", input: { query: "spouse loss of coverage" } }],
          usage: { inputTokens: 1_400, outputTokens: 200 },
        },
        { text: JSON.stringify(FINAL) },
      ],
      { tokenBudget: { maxRunTokens: 2_000, reserveForFinal: 500 } },
    );

    expect(store.steps).toHaveLength(1);
    const recorded = store.steps.flatMap((s) => (s.toolCalls as { name: string }[]).map((c) => c.name));
    expect(recorded).toEqual(["search_policies"]);
  });

  it("still returns the answer when the write is refused, and says the record is missing", async () => {
    // Losing the stream over a failed write would be worse than an unrecorded
    // run, so the caller keeps its answer — but the failure is surfaced
    // rather than swallowed, which is how the provider failover stayed
    // invisible for weeks.
    //
    // A bespoke registry because buildTestRegistry's triage_ticket always
    // succeeds: the first version of this test asserted the guard against
    // that stub and failed for the right reason.
    const registry = new ToolRegistry();
    registry.register({
      name: "search_policies",
      description: "search",
      schema: z.object({ query: z.string().min(3), k: z.coerce.number().int().default(5) }),
      handler: async () => ({
        data: [{ chunkId: "chunk-qle-12", text: "QLE...", score: 0.91 }],
        summary: "1 chunk, top 0.91",
      }),
    });
    registry.register({
      name: "triage_ticket",
      description: "terminal",
      schema: triageResultSchema,
      terminal: true,
      handler: async () => {
        throw new Error("triage_results insert failed");
      },
    });

    const provider = new FakeProvider([
      {
        toolCalls: [{ name: "search_policies", input: { query: "spouse loss of coverage" } }],
        usage: { inputTokens: 1_400, outputTokens: 200 },
      },
      { text: JSON.stringify(FINAL) },
    ]);
    const harness = new AgentHarness({
      providers: { ollama: provider },
      defaultProvider: "ollama",
      registryFor: () => registry,
      store: new MemoryRunStore(),
      systemPrompt: "test system prompt",
    });

    const events: AgentEvent[] = [];
    for await (const e of harness.run(TICKET, {
      tokenBudget: { maxRunTokens: 2_000, reserveForFinal: 500 },
    })) {
      events.push(e);
    }

    // The answer still reaches the caller.
    expect(events.find((e) => e.type === "terminal")).toMatchObject({
      state: "budget_exhausted",
      result: FINAL,
    });
    // And the missing record is visible.
    const guards = events.filter((e) => e.type === "loop_guard") as { action: string }[];
    expect(guards.map((g) => g.action)).toContain("final_persist_failed");
  });
});

describe("why a finalized run had no answer", () => {
  async function finalizeWith(finalTurn: ScriptedTurn) {
    const { registry } = buildTestRegistry();
    const provider = new FakeProvider([
      {
        toolCalls: [{ name: "search_policies", input: { query: "spouse loss of coverage" } }],
        usage: { inputTokens: 1_400, outputTokens: 200 },
      },
      finalTurn,
    ]);
    const harness = new AgentHarness({
      providers: { ollama: provider },
      defaultProvider: "ollama",
      registryFor: () => registry,
      store: new MemoryRunStore(),
      systemPrompt: "test system prompt",
    });
    const events: AgentEvent[] = [];
    for await (const e of harness.run(TICKET, {
      tokenBudget: { maxRunTokens: 2_000, reserveForFinal: 500 },
    })) {
      events.push(e);
    }
    return {
      events,
      guards: events.filter((e) => e.type === "loop_guard") as { action: string; detail?: string }[],
      terminal: events.find((e) => e.type === "terminal"),
    };
  }

  it("names truncation when the budget cut the answer off", async () => {
    // The failure this exists for: a probe at reserveForFinal=400 returned
    // {"type":"terminal","state":"budget_exhausted"} with no result and no
    // guard at all. A bare `catch { result = undefined }` had discarded the
    // reason, so there was no way to tell a cut-off answer from prose.
    const { guards, terminal } = await finalizeWith({
      text: '{"category":"enrollment","priority":"high","summary":"QLE: spousal loss of cove',
      stopReason: "max_tokens",
    });

    expect(terminal).toMatchObject({ state: "budget_exhausted" });
    const g = guards.find((x) => x.action === "final_unparseable");
    expect(g).toBeDefined();
    expect(g!.detail).toContain("truncated");
    // The number matters: it says which knob to turn.
    expect(g!.detail).toContain("reserveForFinal=500");
  });

  it("names prose when the model did not answer in JSON", async () => {
    // A different fix entirely — this one is the prompt, not the budget.
    const { guards } = await finalizeWith({
      text: "Based on the policy I found, this looks like a qualifying life event.",
      stopReason: "end_turn",
    });

    const g = guards.find((x) => x.action === "final_unparseable");
    expect(g).toBeDefined();
    expect(g!.detail).toContain("not JSON");
    expect(g!.detail).toContain("end_turn");
  });

  it("says which field the schema rejected, not just that it rejected something", async () => {
    const { guards } = await finalizeWith({
      text: '{"category":"benefits","priority":"high","summary":"a summary long enough","citations":["chunk-qle-12"],"escalated":false}',
      stopReason: "end_turn",
    });

    const g = guards.find((x) => x.action === "final_rejected");
    expect(g).toBeDefined();
    expect(g!.detail).toContain("category");
  });
});

describe("the finalize call's own system prompt", () => {
  async function finalRequest() {
    const { registry } = buildTestRegistry();
    const provider = new FakeProvider([
      {
        toolCalls: [{ name: "search_policies", input: { query: "spouse loss of coverage" } }],
        usage: { inputTokens: 1_400, outputTokens: 200 },
      },
      { text: JSON.stringify(FINAL) },
    ]);
    const harness = new AgentHarness({
      providers: { ollama: provider },
      defaultProvider: "ollama",
      registryFor: () => registry,
      store: new MemoryRunStore(),
      systemPrompt: SYSTEM_PROMPT,
    });
    for await (const _ of harness.run(TICKET, {
      tokenBudget: { maxRunTokens: 2_000, reserveForFinal: 500 },
    })) {
      // drain
    }
    return provider.requests.at(-1)!;
  }

  it("drops the instruction that made the model answer in prose", async () => {
    // The failure this exists for: finalize() appended its JSON instruction to
    // SYSTEM_PROMPT, which says "Before finishing, state in one short
    // paragraph whether the evidence is sufficient. Then call triage_ticket."
    // With no tools to call, the model wrote that paragraph and stopped —
    // a live probe returned stopReason=end_turn and text beginning
    // "**Evidence assessment:**". A later "No prose" does not revoke an
    // earlier, more specific instruction.
    const req = await finalRequest();
    expect(req.system).not.toContain("state in one short paragraph");
    expect(req.system).not.toContain("Never end with a prose answer");
    // And the run's prompt is replaced, not extended.
    expect(req.system).not.toContain("Gather evidence with search_policies");
  });

  it("carries the category and priority rubrics, which tools: [] otherwise strips", async () => {
    // Those rubrics live in triageResultSchema's .describe() text, which the
    // provider only ever sees as a tool definition. This call passes
    // tools: [], so the one turn that must choose a category and priority
    // unaided was the only one doing it with no rubric in front of it.
    const req = await finalRequest();
    expect(req.system).toContain("enrollment");
    expect(req.system).toContain("pharmacy");
    // A distinctive line from PRIORITY_GUIDANCE: if the rubric is reaching
    // this call at all, the open-enrollment rule is in it.
    expect(req.system).toContain("Open enrollment is a scheduled window");
  });

  it("still asks for JSON only, and still disables tools", async () => {
    const req = await finalRequest();
    expect(req.tools).toHaveLength(0);
    expect(req.system).toContain("ONE JSON object");
    expect(req.system).toContain("finalized");
  });
});

describe("two terminal calls in one turn", () => {
  it("honours the first and does not execute the second", async () => {
    // A turn can carry several tool calls and they run in parallel, so both
    // triage_ticket calls used to write their rows before any result was
    // inspected. Each validated alone, so neither the three-entry cap nor the
    // duplicate-category guard saw the other: a live budget-02 run filed
    // seven categories with duplicates against a schema capping at three.
    const second = { ...FINAL, category: "dental", summary: "Also dental coverage here." };
    const { terminal, calls, events } = await collect([
      {
        toolCalls: [
          { name: "search_policies", input: { query: "spouse loss of coverage" } },
        ],
      },
      {
        toolCalls: [
          { name: "triage_ticket", input: FINAL },
          { name: "triage_ticket", input: second },
        ],
      },
    ]);

    // Only one reached the registry.
    expect(calls.filter((c) => c.name === "triage_ticket")).toHaveLength(1);
    // And it was the first.
    const filed = (calls.at(-1)!.args as { triages: { category: string }[] }).triages;
    expect(filed.map((t) => t.category)).toEqual([FINAL.category]);
    expect(terminal).toMatchObject({ state: "completed" });

    // Surfaced, not swallowed.
    const guards = events.filter((e) => e.type === "loop_guard") as { action: string; detail?: string }[];
    expect(guards.map((g) => g.action)).toContain("extra_terminal_skipped");
    expect(guards.find((g) => g.action === "extra_terminal_skipped")!.detail).toContain("one entry per benefits area");
  });

  it("still runs the read-only calls that shared the turn", async () => {
    // Skipping must apply to the extra terminal call only; dropping a search
    // that shared the turn would lose evidence the triage may cite.
    const { calls } = await collect([
      {
        toolCalls: [
          { name: "search_policies", input: { query: "spouse loss of coverage" } },
          { name: "triage_ticket", input: FINAL },
          { name: "triage_ticket", input: { ...FINAL, category: "dental" } },
        ],
      },
    ]);

    expect(calls.map((c) => c.name)).toEqual(["search_policies", "triage_ticket"]);
  });
});

describe("telling the agent its budget", () => {
  const budget = { maxRunTokens: 10_000, maxStepInput: 12_000, reserveForFinal: 1_000 };
  const zero = { inputTokens: 0, outputTokens: 0 };

  it("says nothing while the run has room", () => {
    // 35 of the 40 golden cases never approach a limit. Changing their prompt
    // to fix one constrained case would be the wrong trade, so the notice has
    // to be byte-absent until a run is actually short.
    expect(budgetNotice(1, 8, zero, budget)).toBe("");
    expect(budgetNotice(2, 8, { inputTokens: 2_000, outputTokens: 500 }, budget)).toBe("");
  });

  it("appears once most of the tokens are gone", () => {
    const notice = budgetNotice(2, 8, { inputTokens: 6_000, outputTokens: 500 }, budget);
    expect(notice).toContain("BUDGET:");
    expect(notice).toContain("tokens and 7 steps left");
    // And it says what to do, not merely that the budget is short — an agent
    // told only "you are running out" has no action available to it.
    expect(notice).toContain("flagged as urgent");
    expect(notice).toContain("rather than starting research you cannot finish");
  });

  it("appears on steps alone, even with tokens to spare", () => {
    // A long ticket can exhaust steps on cheap calls; the agent should still
    // know to commit rather than open a new line of research.
    expect(budgetNotice(6, 8, zero, budget)).toContain("BUDGET:");
  });

  it("never promises tokens it does not have", () => {
    const notice = budgetNotice(8, 8, { inputTokens: 9_500, outputTokens: 400 }, budget);
    expect(notice).toContain("0 tokens");
    expect(notice).toContain("1 step left");
  });

  it("reaches the model, and only when the budget is tight", async () => {
    const tight = await collect(
      [
        { toolCalls: [{ name: "search_policies", input: { query: "spouse loss of coverage" } }],
          usage: { inputTokens: 1_500, outputTokens: 200 } },
        { toolCalls: [{ name: "triage_ticket", input: FINAL }] },
      ],
      { tokenBudget: { maxRunTokens: 2_500, reserveForFinal: 500 } },
    );
    // Second call: 1,700 spent of 2,000 spendable, so the notice is in.
    expect(tight.provider.requests.at(-1)!.system).toContain("BUDGET:");
    // First call saw an untouched prompt.
    expect(tight.provider.requests[0].system).not.toContain("BUDGET:");

    const roomy = await collect([
      { toolCalls: [{ name: "search_policies", input: { query: "spouse loss of coverage" } }],
        usage: { inputTokens: 1_500, outputTokens: 200 } },
      { toolCalls: [{ name: "triage_ticket", input: FINAL }] },
    ]);
    for (const req of roomy.provider.requests) {
      expect(req.system).not.toContain("BUDGET:");
    }
  });
});
