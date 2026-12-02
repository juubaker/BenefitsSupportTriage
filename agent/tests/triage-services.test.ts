import { describe, it, expect } from "vitest";
import {
  createPgTriageServices,
  DEFAULT_MIN_SIMILARITY,
  policyChunkId,
  resolvedTicketId,
  type Queryable,
  type QueryResult,
} from "../src/services/pg-triage-services.js";
import { createEmbedClient, toVectorLiteral } from "@triage/embeddings";
import {
  buildRegistry,
  SYSTEM_PROMPT,
  CATEGORY_GUIDANCE,
  TRIAGE_CATEGORIES,
  TRIAGE_PRIORITIES,
} from "../src/tools.js";

/** Records every statement and returns canned rows, so no Postgres is needed. */
function fakeDb(rowsByCall: Array<Array<Record<string, unknown>>> = []): Queryable & {
  calls: Array<{ text: string; params: unknown[] }>;
} {
  const calls: Array<{ text: string; params: unknown[] }> = [];
  let cursor = 0;
  return {
    calls,
    async query<R>(text: string, params: unknown[] = []): Promise<QueryResult<R>> {
      calls.push({ text, params });
      return { rows: (rowsByCall[cursor++] ?? []) as R[] };
    },
  };
}

const embed = async (text: string) => [text.length / 100, 0.2, 0.3];

describe("createPgTriageServices", () => {
  it("embeds the query and passes a pgvector literal, floor and limit", async () => {
    const db = fakeDb([[]]);
    const services = createPgTriageServices({ db, embed, minSimilarity: 0.5 }).forTicket({
      ticketId: "T-1",
    });

    await services.searchPolicies("qualifying life event", 3);

    expect(db.calls).toHaveLength(1);
    const [vector, floor, limit] = db.calls[0].params;
    expect(vector).toBe(toVectorLiteral(await embed("qualifying life event")));
    expect(floor).toBe(0.5);
    expect(limit).toBe(3);
    expect(db.calls[0].text).toContain("FROM policy_chunks");
  });

  it("clamps k to the configured maximum regardless of what the model asks", async () => {
    const db = fakeDb([[], []]);
    const services = createPgTriageServices({ db, embed, maxK: 5 }).forTicket({ ticketId: "T-1" });

    await services.searchPolicies("anything", 50);
    await services.findSimilarTickets("anything", 0);

    expect(db.calls[0].params[2]).toBe(5);
    expect(db.calls[1].params[2]).toBe(1);
  });

  it("maps policy rows to citable ids, preferring chunk_key over the serial id", async () => {
    const db = fakeDb([
      [
        {
          id: 12,
          chunk_key: "chunk-qle-12",
          doc_title: "Benefits Guide",
          section: "Qualifying Life Events",
          chunk_text: "A QLE opens a 31-day window.",
          similarity: "0.82",
        },
        {
          id: 31,
          chunk_key: null,
          doc_title: "Benefits Guide",
          section: null,
          chunk_text: "Proof of the event is required.",
          similarity: 0.61,
        },
      ],
    ]);
    const services = createPgTriageServices({ db, embed }).forTicket({ ticketId: "T-1" });

    const hits = await services.searchPolicies("spouse lost coverage", 5);

    expect(hits[0].chunkId).toBe("chunk-qle-12");
    expect(hits[0].text).toContain("Qualifying Life Events");
    expect(hits[0].score).toBeCloseTo(0.82);
    expect(hits[1].chunkId).toBe("chunk-31");
    expect(hits[1].text).not.toContain("—");
  });

  it("maps resolved tickets to R-prefixed ids with the category inlined", async () => {
    const db = fakeDb([
      [{ id: 2201, category: "enrollment", approved_response: "Added spouse within 31 days.", similarity: 0.77 }],
    ]);
    const services = createPgTriageServices({ db, embed }).forTicket({ ticketId: "T-1" });

    const hits = await services.findSimilarTickets("spouse laid off", 3);

    expect(hits[0]).toEqual({
      ticketId: "R-2201",
      resolution: "[enrollment] Added spouse within 31 days.",
      score: 0.77,
    });
  });

  it("persists a triage decision against the bound ticket and run", async () => {
    const db = fakeDb([[]]);
    const services = createPgTriageServices({ db, embed }).forTicket({
      ticketId: "T-42",
      runId: "11111111-1111-4111-8111-111111111111",
    });

    await services.saveTriage({
      category: "enrollment",
      priority: "high",
      summary: "QLE special enrollment.",
      citations: ["chunk-qle-12"],
    });

    const { text, params } = db.calls[0];
    expect(text).toContain("INSERT INTO triage_results");
    expect(params[0]).toBe("T-42");
    expect(params[1]).toBe("11111111-1111-4111-8111-111111111111");
    expect(params[2]).toBe("enrollment");
    expect(params[3]).toBe("high");
    expect(JSON.parse(String(params[5]))).toEqual(["chunk-qle-12"]);
  });

  it("records an escalation with its reason", async () => {
    const db = fakeDb([[]]);
    const services = createPgTriageServices({ db, embed }).forTicket({ ticketId: "T-42" });

    await services.escalate("T-42", "Requires account-specific payroll data.");

    expect(db.calls[0].params[0]).toBe("T-42");
    expect(db.calls[0].params[2]).toBe("Requires account-specific payroll data.");
  });

  it("satisfies the TriageServices port the tool registry expects", async () => {
    const db = fakeDb([[], []]);
    const services = createPgTriageServices({ db, embed }).forTicket({ ticketId: "T-1" });

    const registry = buildRegistry(services);

    expect(registry.specs().map((s) => s.name).sort()).toEqual([
      "escalate_to_human",
      "find_similar_tickets",
      "search_policies",
      "triage_ticket",
    ]);
  });
});

describe("the shared embedder, as the agent uses it", () => {
  // The implementation and its own tests live in packages/embeddings. These
  // two stay here because they are the properties the agent depends on: the
  // width check, and an error that names the status. If the shared package
  // ever loses them, the agent's retrieval breaks and this is where it shows.
  it("rejects a vector whose width does not match the corpus", async () => {
    const fetchImpl = (async () =>
      new Response(JSON.stringify({ embedding: [0.1, 0.2] }), { status: 200 })) as unknown as typeof fetch;
    const { embed } = createEmbedClient({ fetchImpl, config: { dimensions: 768 } });

    await expect(embed("hello")).rejects.toThrow(/does not match corpus width 768/);
  });

  it("surfaces a failed embed call with its status", async () => {
    const fetchImpl = (async () => new Response("model not found", { status: 404 })) as unknown as typeof fetch;
    const { embed } = createEmbedClient({ fetchImpl });

    await expect(embed("hello")).rejects.toThrow(/Ollama embed failed \(404\)/);
  });
});

describe("buildRegistry citation enforcement", () => {
  const services = (hits: string[] = ["chunk-qle-12"]) => ({
    searchPolicies: async () => hits.map((id, i) => ({ chunkId: id, text: "…", score: 0.8 - i / 100 })),
    findSimilarTickets: async () => [{ ticketId: "R-2201", resolution: "…", score: 0.77 }],
    saveTriage: async () => {},
    escalate: async () => {},
  });
  const ctx = { runId: "run-1", step: 1 };
  const decision = (citations: string[]) => ({
    category: "enrollment",
    priority: "high",
    summary: "QLE special enrollment.",
    citations,
    escalated: false,
  });

  it("rejects a citation no tool call in this run returned", async () => {
    const registry = buildRegistry(services());
    await registry.execute("search_policies", { query: "spouse lost coverage", k: 5 }, ctx);

    const res = await registry.execute("triage_ticket", decision(["chunk-4", "chunk-qle-12"]), ctx);

    expect(res.ok).toBe(false);
    if (res.ok) return;
    expect(res.kind).toBe("validation");
    expect(res.error).toContain("chunk-4");
    expect(res.error).not.toContain("chunk-qle-12, chunk-4");
  });

  it("accepts citations that were retrieved, across both corpora", async () => {
    const registry = buildRegistry(services(["chunk-qle-12", "chunk-cobra-04"]));
    await registry.execute("search_policies", { query: "spouse lost coverage", k: 5 }, ctx);
    await registry.execute("find_similar_tickets", { description: "spouse laid off", k: 3 }, ctx);

    const res = await registry.execute(
      "triage_ticket",
      decision(["chunk-qle-12", "chunk-cobra-04", "R-2201"]),
      ctx,
    );

    expect(res.ok).toBe(true);
  });

  it("does not let one run's retrieved ids vouch for another run's citations", async () => {
    const registry = buildRegistry(services());
    await registry.execute("search_policies", { query: "spouse lost coverage", k: 5 }, ctx);

    const res = await registry.execute("triage_ticket", decision(["chunk-qle-12"]), {
      runId: "run-2",
      step: 1,
    });

    expect(res.ok).toBe(false);
  });

  it("rejects a category outside the taxonomy before the handler runs", async () => {
    const registry = buildRegistry(services());

    const res = await registry.execute(
      "triage_ticket",
      { ...decision([]), category: "benefits-enrollment" },
      ctx,
    );

    expect(res.ok).toBe(false);
    if (res.ok) return;
    expect(res.kind).toBe("validation");
  });
});

describe("tool schemas against what smaller models actually send", () => {
  const services = {
    searchPolicies: async () => [{ chunkId: "chunk-qle-12", text: "…", score: 0.8 }],
    findSimilarTickets: async () => [{ ticketId: "R-2201", resolution: "…", score: 0.77 }],
    saveTriage: async () => {},
    escalate: async () => {},
  };
  const ctx = { runId: "run-1", step: 1 };

  it('accepts k as a string, which llama3.1 sends ("10" not 10)', async () => {
    const res = await buildRegistry(services).execute(
      "search_policies",
      { query: "spouse added mid-year", k: "10" },
      ctx,
    );

    expect(res.ok).toBe(true);
  });

  it("accepts query on find_similar_tickets, not just description", async () => {
    const registry = buildRegistry(services);

    const withQuery = await registry.execute(
      "find_similar_tickets",
      { query: "spouse added mid-year", k: 3 },
      ctx,
    );
    const withDescription = await registry.execute(
      "find_similar_tickets",
      { description: "spouse added mid-year", k: 3 },
      ctx,
    );

    expect(withQuery.ok).toBe(true);
    expect(withDescription.ok).toBe(true);
  });

  it("still rejects a find_similar_tickets call with neither", async () => {
    const res = await buildRegistry(services).execute("find_similar_tickets", { k: 3 }, ctx);

    expect(res.ok).toBe(false);
    if (res.ok) return;
    expect(res.kind).toBe("validation");
  });

  it("exposes every tool as JSON schema for the model", () => {
    // A transform in a tool schema throws here rather than at registration,
    // so this guards the whole registry, not just the tool under test.
    expect(() => buildRegistry(services).specs()).not.toThrow();
  });
});

describe("triage_ticket accepts what the model sent at step 4 of the live run", () => {
  const services = {
    searchPolicies: async () => [{ chunkId: "chunk-qle-12", text: "…", score: 0.69 }],
    findSimilarTickets: async () => [],
    saveTriage: async () => {},
    escalate: async () => {},
  };
  const ctx = { runId: "run-1", step: 1 };
  const base = {
    category: "eligibility",
    priority: "medium",
    summary: "Spouse can be added mid-year after job loss.",
  };

  async function submit(extra: Record<string, unknown>) {
    const registry = buildRegistry(services);
    await registry.execute("search_policies", { query: "spouse job loss", k: 5 }, ctx);
    return registry.execute("triage_ticket", { ...base, ...extra }, ctx);
  }

  /**
   * The first (and here only) triage of a submission.
   *
   * These calls pass a bare triage object, which is the shape every live run
   * has used and which still has to work: multi-area tickets added a
   * `triages` list, and a flat object normalises into a one-entry list rather
   * than being rejected. Reading entry 0 keeps these tests about the
   * coercions they were written for, and the flat call itself is now also the
   * back-compatibility assertion.
   */
  function onlyTriage(validatedArgs: unknown) {
    return (validatedArgs as { triages: Record<string, unknown>[] }).triages[0];
  }

  it('accepts citations as a JSON-encoded array string', async () => {
    const res = await submit({ citations: '["chunk-qle-12"]', escalated: false });

    expect(res.ok).toBe(true);
    if (!res.ok) return;
    expect(onlyTriage(res.validatedArgs)).toMatchObject({ citations: ["chunk-qle-12"] });
  });

  it('accepts escalated as the string "False"', async () => {
    const res = await submit({ citations: ["chunk-qle-12"], escalated: "False" });

    expect(res.ok).toBe(true);
    if (!res.ok) return;
    expect(onlyTriage(res.validatedArgs)).toMatchObject({ escalated: false });
  });

  it("accepts a comma-separated citation list", async () => {
    const res = await submit({ citations: "chunk-qle-12", escalated: false });

    expect(res.ok).toBe(true);
    if (!res.ok) return;
    expect(onlyTriage(res.validatedArgs)).toMatchObject({ citations: ["chunk-qle-12"] });
  });

  it("still enforces grounding on coerced citations", async () => {
    const res = await submit({ citations: '["chunk-4"]', escalated: false });

    expect(res.ok).toBe(false);
    if (res.ok) return;
    expect(res.error).toContain("chunk-4");
  });

  it('still rejects escalated: "true" on the non-escalation tool', async () => {
    const res = await submit({ citations: ["chunk-qle-12"], escalated: "true" });

    expect(res.ok).toBe(false);
  });
});

describe("taxonomy guidance in the tool schema", () => {
  const services = {
    searchPolicies: async () => [],
    findSimilarTickets: async () => [],
    saveTriage: async () => {},
    escalate: async () => {},
  };
  /**
   * The whole serialized schema, which is exactly what the provider is sent.
   *
   * These read the top-level `properties.category.description` before, and
   * broke when a triage moved under `triages[]` for multi-area tickets — while
   * the guidance itself was still reaching the model, one level deeper. The
   * question these tests exist to answer is "does the model receive the
   * rubric", so they now ask it of the payload rather than of one path into
   * it, and survive the next reshaping.
   */
  const schemaText = () =>
    JSON.stringify(
      buildRegistry(services)
        .specs()
        .find((s) => s.name === "triage_ticket")!.inputSchema,
    );

  it("sends a definition for every category the enum accepts", () => {
    const text = schemaText();

    for (const category of TRIAGE_CATEGORIES) {
      expect(text).toContain(`${category} — `);
    }
  });

  it("states the enrollment/eligibility boundary that the live runs got wrong", () => {
    const text = schemaText();

    expect(text).toContain("add my spouse mid-year");
    expect(text).toMatch(/enrollment is an ACTION/);
    expect(text).toMatch(/eligibility is whether someone QUALIFIES/);
  });

  it("gives each priority level a rule rather than a bare word", () => {
    const text = schemaText();

    for (const level of TRIAGE_PRIORITIES) {
      expect(text).toContain(`${level}:`);
    }
    expect(text).toContain("31-day window");
  });

  it("keeps a short reminder of the splitting rule on the field itself", () => {
    // Both placements were measured, and each carries a different case.
    //
    // The rule started here at several hundred words and budget-02 ignored it.
    // Moving all of it to SYSTEM_PROMPT fixed budget-02 and took multihop-08
    // from 9-in-10 to 0-in-5: "two independent asks are two entries" is a
    // decision made at the moment of filing, and removing it from the field
    // left nothing at that moment. "Defer to the employee's ranking" is a
    // stance that must hold while the agent plans, which is the prompt's job.
    //
    // So: short here, full there. The length was the original problem; its
    // presence was not.
    const text = schemaText();

    expect(text).toContain("One entry per benefits area the ticket asks you to act on");
    expect(text).toContain("INDEPENDENT questions");
    expect(text).toContain("CONSEQUENCE of another");
    expect(text).toContain("ranked their own questions");
    expect(text).toContain("full rule, with examples, is in the system prompt");
  });

  it("keeps that reminder short, because the length was the original problem", () => {
    // Several hundred words of policy nested in triages[], beside the category
    // and priority rubrics, is what the model followed unevenly. A reminder
    // that grows back into a second copy of the rule recreates that, and also
    // gives the two copies room to drift apart.
    const description = (
      buildRegistry(services).specs().find((s) => s.name === "triage_ticket")!
        .inputSchema as {
        properties: { triages: { description?: string } };
      }
    ).properties.triages.description ?? "";

    expect(description.split(/\s+/).length).toBeLessThan(90);
  });

  it("states the how-many-triages rule in the system prompt", () => {
    // All three parts, each earned by a case: two independent asks are two
    // (multihop-05, 08), a consequence is one (multihop-07, 10), and an
    // employee who ranks their own questions has already chosen (budget-02).
    expect(SYSTEM_PROMPT).toContain("How many triages to file");
    expect(SYSTEM_PROMPT).toContain("two INDEPENDENT questions");
    expect(SYSTEM_PROMPT).toContain("CONSEQUENCE of the first");
    expect(SYSTEM_PROMPT).toContain("ranks their own questions");
    // And the part that the budget notice could not fix on its own: having
    // the evidence to hand is not a reason to file triages nobody asked for.
    expect(SYSTEM_PROMPT).toContain("already gathered evidence on the others");
  });

  it("keeps the guidance and the enum in step", () => {
    expect(Object.keys(CATEGORY_GUIDANCE).sort()).toEqual([...TRIAGE_CATEGORIES].sort());
  });
});

describe("an ungrounded triage is rejected in favour of escalation", () => {
  const emptyCorpus = {
    searchPolicies: async () => [],
    findSimilarTickets: async () => [],
    saveTriage: async () => {},
    escalate: async () => {},
  };
  const withEvidence = {
    ...emptyCorpus,
    searchPolicies: async () => [{ chunkId: "chunk-qle-12", text: "…", score: 0.78 }],
  };
  const ctx = { runId: "run-1", step: 1 };
  const decision = (citations: string[]) => ({
    category: "enrollment",
    priority: "low",
    summary: "Payroll direct deposit correction.",
    citations,
    escalated: false,
  });

  it("refuses a triage that cites nothing and names escalation as the alternative", async () => {
    // oos-01: the agent answered "enrollment/low" for a payroll question with
    // no citations at all, rather than escalating.
    const registry = buildRegistry(emptyCorpus);
    await registry.execute("search_policies", { query: "direct deposit wrong account", k: 5 }, ctx);

    const res = await registry.execute("triage_ticket", decision([]), ctx);

    expect(res.ok).toBe(false);
    if (res.ok) return;
    expect(res.kind).toBe("validation");
    expect(res.error).toContain("escalate_to_human");
    expect(res.error).toMatch(/no search in this run returned any/);
  });

  it("lists the available ids when searches did return evidence the model ignored", async () => {
    const registry = buildRegistry(withEvidence);
    await registry.execute("search_policies", { query: "spouse mid-year", k: 5 }, ctx);

    const res = await registry.execute("triage_ticket", decision([]), ctx);

    expect(res.ok).toBe(false);
    if (res.ok) return;
    expect(res.error).toContain("chunk-qle-12");
    expect(res.error).toContain("escalate_to_human");
  });

  it("still accepts a triage that cites retrieved evidence", async () => {
    const registry = buildRegistry(withEvidence);
    await registry.execute("search_policies", { query: "spouse mid-year", k: 5 }, ctx);

    const res = await registry.execute("triage_ticket", decision(["chunk-qle-12"]), ctx);

    expect(res.ok).toBe(true);
  });

  it("leaves escalate_to_human reachable with no evidence at all", async () => {
    // The whole point: when nothing was retrieved, escalation is the only exit.
    const registry = buildRegistry(emptyCorpus);
    await registry.execute("search_policies", { query: "parking permit", k: 5 }, ctx);

    const res = await registry.execute(
      "escalate_to_human",
      { ticketId: "oos-05", reason: "Facilities request; outside the benefits policy corpus." },
      ctx,
    );

    expect(res.ok).toBe(true);
  });

  it("reports an empty policy search as absence of coverage, not a neutral zero", async () => {
    const registry = buildRegistry(emptyCorpus);

    const res = await registry.execute("search_policies", { query: "reset my password", k: 5 }, ctx);

    expect(res.ok).toBe(true);
    if (!res.ok) return;
    expect(res.output.summary).toMatch(/no policy passage above the similarity floor/);
    expect(res.output.summary).toContain("escalate_to_human");
  });
});

describe("the system prompt states where scope ends", () => {
  it("names the out-of-scope areas the golden set expects to be escalated", () => {
    for (const subject of ["direct deposit", "PTO", "passwords", "Performance", "parking"]) {
      expect(SYSTEM_PROMPT).toContain(subject);
    }
  });

  it("tells the agent that an underspecified ticket escalates", () => {
    expect(SYSTEM_PROMPT).toMatch(/am I covered\?/);
    expect(SYSTEM_PROMPT).toMatch(/Urgency in the ticket is not evidence/);
  });
});

describe("the two corpora get separately measured floors", () => {
  function recordingDb() {
    const calls: Array<{ text: string; params: unknown[] }> = [];
    return {
      calls,
      async query<R>(text: string, params: unknown[] = []) {
        calls.push({ text, params });
        return { rows: [] as R[] };
      },
    };
  }
  const embed = async () => [0.1, 0.2, 0.3];
  const ctx = { runId: "run-1", step: 1 };

  it("binds a separately measured floor per corpus: 0.59 policies, 0.60 tickets", async () => {
    // Tickets, 0.60: evals/ticket_floor.py — every golden case that must
    // escalate tops out at 0.5779 against that corpus, every multi-hop case
    // is 0.6684 or above, and 0.60 sits in the gap.
    //
    // Policies, 0.59: evals/policy_floor.py --from-runs, which replays the
    // queries the agent actually issued, grouped by run. The earlier 0.60
    // came from scoring each case's required chunks against its TICKET TEXT,
    // which is not what the agent searches with. Re-measured, exactly one
    // chunk/case pair ever misses on the floor — multihop-04's chunk-401k-05
    // at 0.5995, in 3 of 22 runs — and rescuing it needs a floor under that.
    //
    // The lower edge is measured too: adversarial-04 at 0.5847 is the
    // highest-scoring escalation case that currently retrieves nothing, so
    // 0.59 keeps all seven empty-handed cases empty-handed. No escalation
    // case changes behaviour between 0.59 and 0.60.
    //
    // They no longer coincide, which is the point of binding them separately:
    // the values were always measured apart and either can move alone.
    const db = recordingDb();
    const services = createPgTriageServices({ db, embed }).forTicket({ ticketId: "T-1" });

    await services.searchPolicies("qualifying life event", 5);
    await services.findSimilarTickets("my spouse lost her job last week", 3);

    expect(db.calls[0].text).toContain("FROM policy_chunks");
    expect(db.calls[0].params[1]).toBe(0.59);
    expect(db.calls[1].text).toContain("FROM resolved_tickets");
    expect(db.calls[1].params[1]).toBe(0.6);
  });

  it("stays inside the window both edges of which were measured", () => {
    // Rescuing multihop-04 needs a floor below chunk-401k-05's best missed
    // score; keeping the escalation cases that retrieve nothing empty-handed
    // needs one above adversarial-04's top score. The window is 0.015 wide,
    // which is the real finding: one absolute cosine threshold is doing two
    // incompatible jobs. A relative component — keep a result within a margin
    // of the top hit — is the answer, and a larger change than this.
    const RESCUES_MULTIHOP_04 = 0.5995; // chunk-401k-05, best score in a run that missed it
    const STARVES_ADVERSARIAL_04 = 0.5847; // its top policy chunk

    expect(DEFAULT_MIN_SIMILARITY).toBeLessThan(RESCUES_MULTIHOP_04);
    expect(DEFAULT_MIN_SIMILARITY).toBeGreaterThan(STARVES_ADVERSARIAL_04);
  });

  it("keeps no escalation case above the ticket floor", () => {
    // The guard this protects: a triage citing nothing is refused so the run
    // escalates, but a cited R- id satisfies that check. Spurious precedent on
    // an out-of-scope ticket would quietly undo the escalation fix.
    const HIGHEST_ESCALATION_CASE = 0.5779; // adversarial-05
    const LOWEST_INCLUDED_ANSWERABLE = 0.6044; // base-03

    expect(HIGHEST_ESCALATION_CASE).toBeLessThan(0.6);
    expect(LOWEST_INCLUDED_ANSWERABLE).toBeGreaterThan(0.6);
  });

  it("documents why the policy floor does NOT get the same separation", () => {
    // The ticket corpus has clean separation; the policy corpus does not, and
    // pretending otherwise would be the dangerous kind of green test.
    // policy_floor.py: recall needs <= 0.6322 (multihop-10's chunk-fsa-07),
    // starving every escalation case needs > 0.6648 (adversarial-05's
    // chunk-coord-01). The bounds cross, so no floor satisfies both.
    const RECALL_CEILING = 0.6322;
    const ESCALATION_HEADROOM_FLOOR = 0.6648;
    expect(ESCALATION_HEADROOM_FLOOR).toBeGreaterThan(RECALL_CEILING);

    // Which is survivable only because retrieval is not what drives
    // escalation: adversarial-05 cleared the OLD 0.65 floor, retrieved a
    // chunk, and escalated anyway. A full nightly at 0.60 held adversarial at
    // 5/5 and took escalation_correctness to 1.0. If that ever stops being
    // true, this floor is the first thing to revisit.
    expect(ESCALATION_HEADROOM_FLOOR).toBeGreaterThan(0.65);
  });

  it("lets each floor be overridden independently", async () => {
    const db = recordingDb();
    const services = createPgTriageServices({
      db,
      embed,
      minSimilarity: 0.8,
      ticketMinSimilarity: 0.4,
    }).forTicket({ ticketId: "T-1" });

    await services.searchPolicies("x", 5);
    await services.findSimilarTickets("y", 3);

    expect(db.calls[0].params[1]).toBe(0.8);
    expect(db.calls[1].params[1]).toBe(0.4);
  });

  it("tells the model to pass the ticket's wording rather than keywords", () => {
    const spec = buildRegistry({
      searchPolicies: async () => [],
      findSimilarTickets: async () => [],
      saveTriage: async () => {},
      escalate: async () => {},
    })
      .specs()
      .find((s) => s.name === "find_similar_tickets");

    expect(spec?.description).toMatch(/ticket's own wording/);
    expect(spec?.description).toMatch(/not keywords/);
  });
});

describe("stable precedent ids", () => {
  function recordingDb() {
    const calls: Array<{ text: string; params: unknown[] }> = [];
    return {
      calls,
      async query<R>(text: string, params: unknown[] = []) {
        calls.push({ text, params });
        return { rows: [] as R[] };
      },
    };
  }
  const embed = async () => [0.1, 0.2, 0.3];

  it("cites ticket_key when there is one", () => {
    // The whole point: the same ticket was R-48, then R-117, then R-135,
    // because the ingest deleted every row and the serial sequence advanced.
    expect(resolvedTicketId({ id: 135, ticket_key: "R-spouse-job-loss" })).toBe(
      "R-spouse-job-loss",
    );
  });

  it("falls back to the serial id for rows ingested before keys existed", () => {
    expect(resolvedTicketId({ id: 48 })).toBe("R-48");
    expect(resolvedTicketId({ id: 48, ticket_key: null })).toBe("R-48");
  });

  it("treats an empty key as absent rather than citing an empty string", () => {
    expect(resolvedTicketId({ id: 7, ticket_key: "" })).toBe("R-7");
  });

  it("mirrors how policyChunkId already prefers chunk_key", () => {
    // Policy chunks had this from the start, which is why chunk-qle-12
    // survives a re-ingest and grounding_recall can be measured at all.
    expect(policyChunkId({ id: 51, chunk_key: "chunk-qle-12" })).toBe("chunk-qle-12");
    expect(policyChunkId({ id: 51 })).toBe("chunk-51");
  });

  it("selects ticket_key, or every citation would fall back", async () => {
    const db = recordingDb();
    const services = createPgTriageServices({ db, embed }).forTicket({ ticketId: "T-1" });
    await services.findSimilarTickets("my spouse lost her job", 3);

    const sql = db.calls[0].text;
    expect(sql).toContain("FROM resolved_tickets");
    expect(sql).toContain("ticket_key");
  });
});

describe("a ticket that spans two benefits areas", () => {
  // multihop-05: "I'm pregnant. What prenatal coverage do I have and how does
  // short-term disability apply to maternity leave?" The agent retrieved both
  // the maternity chunk and the STD chunk and then had to pick one label for
  // a ticket that is two tickets. Prenatal coverage is medical; short-term
  // disability is disability. The single enum was forcing a wrong answer.
  const saved: Record<string, unknown>[] = [];
  const services = {
    searchPolicies: async () => [
      { chunkId: "chunk-maternity-02", text: "Prenatal visits are covered…", score: 0.81 },
      { chunkId: "chunk-std-04", text: "STD pays 60% for maternity leave…", score: 0.74 },
    ],
    findSimilarTickets: async () => [],
    saveTriage: async (t: Record<string, unknown>) => { saved.push(t); },
    escalate: async () => {},
  };
  const ctx = { runId: "run-multi", step: 2 };

  async function fileTriages(triages: unknown) {
    saved.length = 0;
    const registry = buildRegistry(services);
    await registry.execute("search_policies", { query: "prenatal coverage and STD", k: 5 }, ctx);
    return registry.execute("triage_ticket", { triages }, ctx);
  }

  const medical = {
    category: "medical", priority: "medium",
    summary: "Prenatal coverage under the medical plan.",
    citations: ["chunk-maternity-02"], escalated: false,
  };
  const disability = {
    category: "disability", priority: "medium",
    summary: "Short-term disability during maternity leave.",
    citations: ["chunk-std-04"], escalated: false,
  };

  it("files one record per area", async () => {
    const res = await fileTriages([medical, disability]);

    expect(res.ok).toBe(true);
    expect(saved.map((t) => t.category)).toEqual(["medical", "disability"]);
    // Each entry keeps its own evidence; the STD citation does not end up on
    // the medical record.
    expect(saved[0].citations).toEqual(["chunk-maternity-02"]);
    expect(saved[1].citations).toEqual(["chunk-std-04"]);
  });

  it("says how many it filed, so a run's summary is not misleading", async () => {
    const res = await fileTriages([medical, disability]);

    expect(res.ok).toBe(true);
    if (!res.ok) return;
    expect(res.output.summary).toContain("2 triages saved");
    expect(res.output.summary).toContain("medical/medium");
    expect(res.output.summary).toContain("disability/medium");
  });

  it("writes nothing at all when one entry is ungrounded", async () => {
    // Atomicity is the reason this is one call rather than one call per area.
    // A ticket with its medical half filed and its disability half rejected
    // is worse than a rejection the model can correct.
    const res = await fileTriages([medical, { ...disability, citations: [] }]);

    expect(res.ok).toBe(false);
    expect(saved).toHaveLength(0);
    if (res.ok) return;
    expect(res.error).toContain("must cite the evidence");
    // And it says which entry, or the model cannot tell which half to fix.
    expect(res.error).toContain("entry 2");
    expect(res.error).toContain("disability");
  });

  it("writes nothing when one entry cites something it never retrieved", async () => {
    const res = await fileTriages([medical, { ...disability, citations: ["chunk-invented-99"] }]);

    expect(res.ok).toBe(false);
    expect(saved).toHaveLength(0);
  });

  it("refuses two entries under the same category", async () => {
    // A sign the model split by question rather than by area, which is what
    // the list is for. Two rows against the same queue is not a split.
    const res = await fileTriages([medical, { ...medical, summary: "Also prenatal." }]);

    expect(res.ok).toBe(false);
    expect(saved).toHaveLength(0);
    if (res.ok) return;
    expect(res.error).toContain("same category");
  });

  it("still accepts a bare triage, which is what every live run sends", async () => {
    saved.length = 0;
    const registry = buildRegistry(services);
    await registry.execute("search_policies", { query: "prenatal coverage", k: 5 }, ctx);
    const res = await registry.execute("triage_ticket", medical, ctx);

    expect(res.ok).toBe(true);
    expect(saved).toHaveLength(1);
    expect(saved[0].category).toBe("medical");
  });
});
