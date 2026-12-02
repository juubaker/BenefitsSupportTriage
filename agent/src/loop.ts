import { ContextBudgeter } from "./budgeter.js";
import type { ToolRegistry } from "./registry.js";
import { finalResultSchema, FINALIZE_SYSTEM_PROMPT } from "./tools.js";
import {
  type AgentEvent,
  type ChatRequest,
  type ContentBlock,
  DEFAULT_BUDGET,
  type ModelMessage,
  type ProviderAdapter,
  type RunOptions,
  type StepRecord,
  type TerminalState,
  type TokenBudget,
  type TriageRequest,
  type TriageResult,
} from "./types.js";

export interface LoopDeps {
  provider: ProviderAdapter;
  registry: ToolRegistry;
  runId: string;
  systemPrompt: string;
  /** Injected by the harness; defaults to a summarizer-less budgeter. */
  budgeter?: ContextBudgeter;
}

export interface LoopOutcome {
  state: TerminalState;
  result?: TriageResult;
  stepCount: number;
  totals: { inputTokens: number; outputTokens: number };
}

const DEFAULT_MAX_STEPS = 8;
const MAX_VALIDATION_RETRIES = 3;
/** A tool name written as prose, e.g. "triage_ticket()" or "call search_policies(...)". */
const NARRATED_CALL = /\b(triage_ticket|escalate_to_human|search_policies|find_similar_tickets)\s*\(/;
const DEFAULT_TIMEOUT_MS = 90_000;
const TEMPERATURE = 0.2;

/**
 * How much of its budget the run may spend before the agent is told about it.
 *
 * Nothing used to tell the model its budget — not the system prompt, not any
 * step message. So it worked until it was cut off, and both token and step
 * exhaustion route to finalize(), which commits whatever it has. That makes
 * "prioritise under constraint" untestable and, worse, unavailable: an agent
 * that cannot see a constraint cannot spend what is left on the part the
 * employee said mattered.
 *
 * The notice appears only once a run is actually short, so an ordinary run
 * sees exactly the prompt it saw before. That is deliberate: 35 of the 40
 * golden cases never approach a limit, and changing their prompt to fix one
 * case would be the wrong trade.
 */
const BUDGET_NOTICE_AT = 0.6;

/**
 * A line appended to the system prompt once the run is running short.
 *
 * Returns "" while there is room, so the prompt is byte-identical to before
 * for any run that never gets tight.
 */
export function budgetNotice(
  step: number,
  maxSteps: number,
  totals: { inputTokens: number; outputTokens: number },
  budget: TokenBudget,
): string {
  const spent = totals.inputTokens + totals.outputTokens;
  const spendable = Math.max(1, budget.maxRunTokens - budget.reserveForFinal);
  const tokenFraction = spent / spendable;
  const stepFraction = (step - 1) / maxSteps;
  if (Math.max(tokenFraction, stepFraction) < BUDGET_NOTICE_AT) return "";

  const stepsLeft = Math.max(0, maxSteps - step + 1);
  const tokensLeft = Math.max(0, spendable - spent);
  return (
    `\n\nBUDGET: this run has about ${tokensLeft} tokens and ${stepsLeft} ` +
    `step${stepsLeft === 1 ? "" : "s"} left before it is cut off and whatever you have ` +
    `is committed. Spend what remains on the part of the ticket that matters most — ` +
    `what the employee flagged as urgent, or the item with a deadline — and call ` +
    `triage_ticket for that rather than starting research you cannot finish. A ` +
    `triage of the one thing that matters beats four half-answers.`
  );
}
/** Deterministic key for loop detection: same tool + semantically identical args. */
export function stableStringify(value: unknown): string {
  if (value === null || typeof value !== "object") return JSON.stringify(value);
  if (Array.isArray(value)) return `[${value.map(stableStringify).join(",")}]`;
  const obj = value as Record<string, unknown>;
  return `{${Object.keys(obj)
    .sort()
    .map((k) => `${JSON.stringify(k)}:${stableStringify(obj[k])}`)
    .join(",")}}`;
}

export async function* runLoop(
  deps: LoopDeps,
  req: TriageRequest,
  opts: RunOptions = {},
): AsyncGenerator<AgentEvent, LoopOutcome> {
  const { provider, registry, runId, systemPrompt } = deps;
  const maxSteps = opts.maxSteps ?? DEFAULT_MAX_STEPS;
  const timeoutMs = opts.timeoutMs ?? DEFAULT_TIMEOUT_MS;
  const budget: TokenBudget = { ...DEFAULT_BUDGET, ...opts.tokenBudget };
  const budgeter = deps.budgeter ?? new ContextBudgeter(budget);
  const startedAt = Date.now();

  const messages: ModelMessage[] = [
    {
      role: "user",
      content: [
        {
          type: "text",
          text: `Triage this benefits support ticket.\n\nTicket ID: ${req.ticketId}\nSubject: ${req.subject}\n\n${req.body}`,
        },
      ],
    },
  ];

  const resultSummaries = new Map<string, string>(); // toolUseId -> summary
  const callCounts = new Map<string, number>(); // loop-detection guard
  const totals = { inputTokens: 0, outputTokens: 0 };
  let bareEndTurns = 0;
  // One self-correction per step, not one per run: a wrong argument at step 1
  // should not leave a different tool at step 3 with no slack. A step that
  // fails validation twice is still unrecoverable, and MAX_VALIDATION_RETRIES
  // caps the run so a model that keeps guessing argument names cannot burn
  // every step one correction at a time.
  let validationRetriesThisStep = 0;
  let validationRetriesTotal = 0;

  const finalize = async function* (
    reason: Exclude<TerminalState, "completed" | "aborted">,
  ): AsyncGenerator<AgentEvent, LoopOutcome> {
    // One last call, tools disabled, JSON-only best-effort answer (spec §4).
    const finalReq: ChatRequest = {
      // Replaces the run's system prompt rather than appending to it: see
      // FINALIZE_SYSTEM_PROMPT. Appending left SYSTEM_PROMPT's "state in one
      // short paragraph whether the evidence is sufficient, then call
      // triage_ticket" in force, and with no tools to call the model wrote
      // the paragraph and stopped.
      system: FINALIZE_SYSTEM_PROMPT,
      messages,
      tools: [],
      temperature: 0,
      maxTokens: budget.reserveForFinal,
      signal: opts.signal,
    };
    let result: TriageResult | undefined;
    // The chat call and the parsing are separated so their failures are
    // distinguishable. Previously both lived in one try with a bare
    // `catch { result = undefined }`, which discarded the reason entirely: a
    // run terminated with no result and nothing said whether the provider
    // errored, the model answered in prose, or the JSON was cut off
    // mid-string. A probe at reserveForFinal 400 produced exactly that —
    // {"type":"terminal","state":"budget_exhausted"} with no result and no
    // guard — and the cause could not be read off anything the run emitted.
    // Same mistake as the provider failover that hid behind a tracing flag.
    let turn: Awaited<ReturnType<typeof provider.chat>> | undefined;
    try {
      turn = await provider.chat(finalReq);
      totals.inputTokens += turn.usage.inputTokens;
      totals.outputTokens += turn.usage.outputTokens;
    } catch (err) {
      yield {
        type: "loop_guard",
        step: currentStep,
        tool: "triage_ticket",
        action: "final_unparseable",
        detail: `provider failed on the final call: ${
          err instanceof Error ? err.message.split("\n")[0] : String(err)
        }`,
      };
    }

    if (turn) {
      // Validate like a real tool call: this path bypasses the tool schema, so
      // without it a finalized run can return a category outside the taxonomy
      // or `escalated` as the string "false". Anything the schema rejects is
      // not a decision worth recording.
      let raw: unknown;
      try {
        raw = JSON.parse(turn.text.trim());
      } catch {
        // stopReason is the whole diagnosis here. max_tokens means the budget
        // left room to start the answer but not to finish it, which is a
        // budget problem; end_turn with unparseable text means the model
        // answered in prose, which is a prompt problem. Guessing between
        // those two cost a round trip.
        yield {
          type: "loop_guard",
          step: currentStep,
          tool: "triage_ticket",
          action: "final_unparseable",
          detail:
            turn.stopReason === "max_tokens"
              ? `final answer truncated at reserveForFinal=${budget.reserveForFinal} tokens: ${JSON.stringify(turn.text.slice(-120))}`
              : `final answer was not JSON (stopReason=${turn.stopReason}): ${JSON.stringify(turn.text.slice(0, 200))}`,
        };
      }
      if (raw !== undefined) {
        const parsed = finalResultSchema.safeParse(raw);
        result = parsed.success ? (parsed.data as TriageResult) : undefined;
        if (!parsed.success) {
          yield {
            type: "loop_guard",
            step: currentStep,
            tool: "triage_ticket",
            action: "final_rejected",
            detail: parsed.error.issues
              .map((i) => `${i.path.join(".") || "(root)"}: ${i.message}`)
              .join("; "),
          };
        }
      }
    }
    // Persist it, exactly as a terminal tool call would.
    //
    // This path used to stream a validated result to the caller and write
    // nothing: triage_results had no row, so a run that exhausted its budget
    // answered the user and left no record — nothing in the UI's history, no
    // audit row, nothing for get_eval_metrics to count. It surfaced as three
    // red eval metrics reporting category=None, which looks like the agent
    // answering badly under constraint when in fact its answer was simply
    // never written down.
    //
    // Routed through registry.execute so the schema check and the service
    // call are the same ones the normal path uses, rather than a second copy
    // of saveTriage that can drift. Deliberately NOT recorded as a step: the
    // model did not choose this tool, the harness did, and agent_steps is the
    // record of what the model decided. A forced call written there would
    // make tool_choice_correctness pass for a choice nobody made.
    //
    // Always triage_ticket, never escalate_to_human: triageResultSchema pins
    // `escalated` to the literal false, so a finalized result cannot be an
    // escalation by construction. (That is arguably a gap — a run that runs
    // out of budget before it can judge whether a ticket is in scope has no
    // way to say so — but it is a separate question from persisting what the
    // path does produce, and inventing an escalation here would be worse.)
    if (result) {
      const persisted = await registry.execute(
        "triage_ticket",
        result,
        { runId, step: currentStep, signal: opts.signal },
      );
      if (!persisted.ok) {
        // The answer still goes to the caller — losing the stream because the
        // write failed would be worse than an unrecorded run. Surfaced so it
        // is visible rather than swallowed, which is the mistake that hid the
        // provider failover for weeks.
        yield {
          type: "loop_guard",
          step: currentStep,
          tool: "triage_ticket",
          action: "final_persist_failed",
        };
      }
    }
    yield { type: "terminal", state: reason, result };
    return { state: reason, result, stepCount: currentStep, totals };
  };

  let currentStep = 0;

  for (let step = 1; step <= maxSteps; step++) {
    currentStep = step;

    if (opts.signal?.aborted) {
      yield { type: "terminal", state: "aborted" };
      return { state: "aborted", stepCount: step - 1, totals };
    }
    if (Date.now() - startedAt > timeoutMs) {
      return yield* finalize("max_steps");
    }
    if (totals.inputTokens + totals.outputTokens >= budget.maxRunTokens - budget.reserveForFinal) {
      return yield* finalize("budget_exhausted");
    }

    yield { type: "step_started", step };
    validationRetriesThisStep = 0;

    // Assemble context via the budgeter (spec §6 assembly order).
    const assembly = await budgeter.assemble(messages, resultSummaries);
    const assembled = assembly.messages;
    if (assembly.droppedApproxTokens > 0) {
      yield { type: "compaction", step, droppedApproxTokens: assembly.droppedApproxTokens };
    }

    const deltas: string[] = [];
    let turn;
    try {
      turn = await provider.chat(
        {
          system: systemPrompt + budgetNotice(step, maxSteps, totals, budget),
          messages: assembled,
          tools: registry.specs(),
          temperature: TEMPERATURE,
          maxTokens: 2_000,
          signal: opts.signal,
        },
        (t) => deltas.push(t),
      );
    } catch (err) {
      if (opts.signal?.aborted) {
        yield { type: "terminal", state: "aborted" };
        return { state: "aborted", stepCount: step - 1, totals };
      }
      throw err; // provider failover lives in the harness/provider layer
    }
    for (const t of deltas) yield { type: "model_delta", text: t };

    totals.inputTokens += turn.usage.inputTokens;
    totals.outputTokens += turn.usage.outputTokens;

    const record: StepRecord = {
      runId,
      stepNo: step,
      modelStopReason: turn.stopReason,
      // Raw model arguments for now; replaced below with the validated form
      // for every call that passed. The eval reads citations from this field,
      // and smaller models send them as a JSON string that coercion fixes — so
      // persisting the raw text scores a correct answer as a fabricated one.
      // A call that FAILED validation keeps its raw args: that is the whole
      // diagnostic for why it failed.
      toolCalls: turn.toolCalls.map((c) => ({ name: c.name, args: c.input })),
      toolResultsSummary: [],
      scratchpad: turn.text,
      usage: turn.usage,
    };

    // ----- No tool calls: the model answered in prose -----
    if (turn.toolCalls.length === 0) {
      bareEndTurns++;
      // Smaller models often WRITE the call ("triage_ticket()") instead of
      // emitting one. Naming that specifically corrects it far more reliably
      // than the generic "do not answer in prose" nudge.
      const narrated = NARRATED_CALL.exec(turn.text)?.[1];
      if (bareEndTurns >= 2) {
        yield { type: "step_completed", record };
        return yield* finalize("no_terminal_tool");
      }
      messages.push(
        { role: "assistant", content: [{ type: "text", text: turn.text }] },
        {
          role: "user",
          content: [
            {
              type: "text",
              text: narrated
                ? `You wrote "${narrated}()" as text. That is not a tool call and nothing ran. ` +
                  `Emit an actual ${narrated} tool call with its arguments now.`
                : "Do not answer in prose. Finish by calling triage_ticket (or escalate_to_human if this is out of scope).",
            },
          ],
        },
      );
      yield { type: "step_completed", record };
      continue;
    }

    // ----- Loop-detection guard (spec §5, stop condition 4) -----
    let forceFinal = false;
    let nudge = false;
    for (const call of turn.toolCalls) {
      const key = `${call.name}:${stableStringify(call.input)}`;
      const count = (callCounts.get(key) ?? 0) + 1;
      callCounts.set(key, count);
      if (count === 2) {
        nudge = true;
        yield { type: "loop_guard", step, tool: call.name, action: "nudged" };
      } else if (count > 2) {
        forceFinal = true;
        yield { type: "loop_guard", step, tool: call.name, action: "forcing_final" };
      }
    }
    if (forceFinal) {
      yield { type: "step_completed", record };
      return yield* finalize("max_steps");
    }

    // ----- Execute tools (read-only tools run in parallel) -----
    const assistantBlocks: ContentBlock[] = [];
    if (turn.text) assistantBlocks.push({ type: "text", text: turn.text });
    for (const c of turn.toolCalls) {
      assistantBlocks.push({ type: "tool_use", id: c.id, name: c.name, input: c.input });
    }
    messages.push({ role: "assistant", content: assistantBlocks });

    for (const c of turn.toolCalls) {
      yield { type: "tool_call", step, name: c.name, args: c.input };
    }

    // At most one terminal call per turn, decided BEFORE execution.
    //
    // A turn can carry several tool calls and they run in parallel here, so
    // two triage_ticket calls in one turn both wrote their rows before any
    // result was inspected. Each validated on its own, so neither the
    // three-entry cap nor the duplicate-category guard saw the other: a live
    // budget-02 run filed seven categories with duplicates
    // (enrollment, spending_accounts, dental, retirement, then three of them
    // again) against a schema that caps at three and refuses repeats.
    //
    // The hole predates multi-area triages — two single-category calls each
    // wrote a row, and the eval took the first with `or`, so it was invisible.
    // Comparing the whole set exposed it.
    //
    // Skipped rather than failed-as-a-batch: the first terminal call is a
    // complete decision, and discarding it because the model also emitted a
    // second would throw away a good answer. The skip is surfaced, not
    // swallowed.
    let terminalTaken = false;
    const planned = turn.toolCalls.map((c) => {
      if (!registry.isTerminal(c.name)) return { call: c, skipped: false };
      if (terminalTaken) return { call: c, skipped: true };
      terminalTaken = true;
      return { call: c, skipped: false };
    });

    for (const { call, skipped } of planned) {
      if (skipped) {
        yield {
          type: "loop_guard",
          step,
          tool: call.name,
          action: "extra_terminal_skipped",
          detail:
            "a terminal tool was already called in this turn; file one triage_ticket " +
            "call with one entry per benefits area, not several calls",
        };
      }
    }

    const executions = await Promise.all(
      planned.map(({ call: c, skipped }) =>
        skipped
          ? Promise.resolve({
              call: c,
              res: {
                ok: false as const,
                kind: "validation" as const,
                error:
                  "Ignored: a terminal tool was already called in this turn. Submit one " +
                  "triage_ticket call whose `triages` holds one entry per benefits area.",
              },
            })
          : registry
              .execute(c.name, c.input, { runId, step, signal: opts.signal })
              .then((res) => ({ call: c, res })),
      ),
    );

    const resultBlocks: ContentBlock[] = [];
    let unrecoverable = false;
    let terminalResult: TriageResult | undefined;
    let terminalResults: TriageResult[] | undefined;

    for (const { call, res } of executions) {
      if (res.ok) {
        const content = JSON.stringify(res.output.data);
        resultSummaries.set(call.id, res.output.summary);
        resultBlocks.push({ type: "tool_result", toolUseId: call.id, content });
        record.toolResultsSummary.push({
          name: call.name,
          summary: res.output.summary,
          isError: false,
        });
        yield {
          type: "tool_result",
          step,
          name: call.name,
          summary: res.output.summary,
          isError: false,
        };
        const idx = turn.toolCalls.indexOf(call);
        if (idx >= 0) record.toolCalls[idx].args = res.validatedArgs;
        if (registry.isTerminal(call.name)) {
          // triage_ticket's validated arguments are a submission — a list of
          // triages, since a ticket can span two benefits areas. Casting the
          // whole thing to TriageResult, as this did, put {triages:[...]} on
          // the terminal event, so anything reading result.category got
          // undefined. The loop's own tests did not catch it because their
          // fake registry still declared the flat schema; it now uses the
          // real one.
          const args = res.validatedArgs as { triages?: TriageResult[] };
          if (Array.isArray(args.triages)) {
            terminalResults = args.triages;
            terminalResult = args.triages[0];
          } else {
            terminalResult = res.validatedArgs as TriageResult;
          }
        }
      } else {
        record.toolResultsSummary.push({
          name: call.name,
          summary: res.error,
          isError: true,
        });
        yield { type: "tool_result", step, name: call.name, summary: res.error, isError: true };
        if (res.kind === "validation") {
          // Surface once for self-correction; second validation failure is unrecoverable.
          validationRetriesThisStep++;
          validationRetriesTotal++;
          if (validationRetriesThisStep > 1 || validationRetriesTotal > MAX_VALIDATION_RETRIES) {
            unrecoverable = true;
          }
          resultBlocks.push({
            type: "tool_result",
            toolUseId: call.id,
            content: `Error: ${res.error}. Correct the arguments and call the tool again.`,
            isError: true,
          });
        } else {
          unrecoverable = true;
          resultBlocks.push({
            type: "tool_result",
            toolUseId: call.id,
            content: `Error: ${res.error}`,
            isError: true,
          });
        }
      }
    }

    messages.push({ role: "user", content: resultBlocks });

    if (nudge) {
      messages.push({
        role: "user",
        content: [
          {
            type: "text",
            text: "You already called that tool with the same arguments. Refine the query or proceed to a final triage with the evidence you have.",
          },
        ],
      });
    }

    yield { type: "step_completed", record };

    if (terminalResult) {
      yield {
        type: "terminal",
        state: "completed",
        result: terminalResult,
        ...(terminalResults ? { results: terminalResults } : {}),
      };
      return { state: "completed", result: terminalResult, stepCount: step, totals };
    }
    if (unrecoverable) {
      yield { type: "terminal", state: "tool_failure" };
      return { state: "tool_failure", stepCount: step, totals };
    }
  }

  return yield* finalize("max_steps");
}
