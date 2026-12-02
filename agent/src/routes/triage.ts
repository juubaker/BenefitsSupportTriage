import { Router, type Request, type Response } from "express";
import { z } from "zod";
import type { AgentHarness } from "../harness.js";
import { describeError } from "../describe-error.js";

/**
 * A caller-supplied budget, for exercising the constrained paths on purpose.
 *
 * RunOptions.tokenBudget has always existed on the harness, but nothing could
 * reach it over HTTP — so the eval suite's "budget" bucket set a token_ceiling
 * the agent never saw. Those five cases run at ~3,900 tokens against the
 * agent's 60,000 default, so token_budget_adherence could not fail and
 * budget_exhausted -> finalize() was never once executed by the suite.
 *
 * Bounded below because a budget under the reserve finalizes on step one,
 * before any retrieval, which tests nothing either.
 */
const tokenBudgetSchema = z
  .object({
    maxRunTokens: z.number().int().min(500).optional(),
    maxStepInput: z.number().int().min(500).optional(),
    reserveForFinal: z.number().int().min(200).optional(),
  })
  .refine(
    (b) =>
      b.maxRunTokens === undefined ||
      b.reserveForFinal === undefined ||
      b.reserveForFinal < b.maxRunTokens,
    { message: "reserveForFinal must be less than maxRunTokens" },
  );

const bodySchema = z.object({
  ticketId: z.string().min(1),
  subject: z.string().min(1),
  body: z.string().min(1),
  provider: z.enum(["anthropic", "ollama"]).optional(),
  tokenBudget: tokenBudgetSchema.optional(),
});

/**
 * POST /api/triage — runs the agent and streams AgentEvents over SSE.
 * Client disconnect (response close before a clean end) aborts the run via
 * AbortController -> terminal "aborted".
 */
export type HarnessSource = AgentHarness | ((ticketId: string) => AgentHarness);

export function triageRouter(source: HarnessSource): Router {
  const router = Router();
  // A factory is the normal case: the terminal tools are bound per ticket, so
  // the registry (and therefore the harness) is built per request.
  const resolve = (ticketId: string): AgentHarness =>
    typeof source === "function" ? source(ticketId) : source;

  router.post("/api/triage", async (req: Request, res: Response) => {
    const parsed = bodySchema.safeParse(req.body);
    if (!parsed.success) {
      res.status(400).json({ error: parsed.error.flatten() });
      return;
    }
    const { provider, tokenBudget, ...ticket } = parsed.data;

    res.writeHead(200, {
      "Content-Type": "text/event-stream",
      "Cache-Control": "no-cache, no-transform",
      Connection: "keep-alive",
      "X-Accel-Buffering": "no",
    });
    res.flushHeaders?.();

    const abort = new AbortController();
    // res "close" means the connection actually went away. The
    // writableEnded guard keeps a clean finish from counting as a disconnect:
    // res.end() in the finally block also fires "close", and aborting there
    // races the final finishRun write.
    res.on("close", () => {
      if (!res.writableEnded) abort.abort();
    });
    const heartbeat = setInterval(() => res.write(": keep-alive\n\n"), 15_000);

    const send = (event: string, data: unknown) => {
      res.write(`event: ${event}\ndata: ${JSON.stringify(data)}\n\n`);
    };

    try {
      const harness = resolve(ticket.ticketId);
      for await (const event of harness.run(ticket, {
        provider,
        signal: abort.signal,
        // Omitted rather than passed as undefined: the harness merges a
        // partial budget over DEFAULT_BUDGET, and an explicit undefined key
        // would blank the default it is meant to leave alone.
        ...(tokenBudget ? { tokenBudget } : {}),
      })) {
        // step_completed carries the full persisted record; the client only needs the lean stream.
        if (event.type === "step_completed") continue;
        send(event.type, event);
        if (event.type === "terminal") break;

      }
    } catch (err) {
      // Surface the underlying cause, not just the wrapper. Drizzle's
      // DrizzleQueryError and Node's fetch both carry the real failure in
      // `cause` — a dropped cause has twice turned a one-line diagnosis
      // ("ECONNREFUSED", "relation does not exist") into a long hunt, since
      // the client saw only "Failed query: insert into ..." or "fetch failed".
      const detail = describeError(err);
      // Also log it: the stream reaches whoever made the request, but an
      // operator reading the server log had nothing at all.
      console.error(`[triage] run failed: ${detail.message}`, detail.cause ?? "");
      send("error", detail);
    } finally {
      clearInterval(heartbeat);
      res.end();
    }
  });

  return router;
}
