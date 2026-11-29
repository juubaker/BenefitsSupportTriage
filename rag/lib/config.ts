/**
 * Central config for the RAG layer.
 *
 * Embedding settings now come from @triage/embeddings, which the agent and the
 * v1 server read too. They are re-exported here so existing imports keep
 * working — and so there is no second place to change the width. EMBED_DIM
 * sizes the vector(...) column in db/schema.ts, so a value that disagrees with
 * what the embedder produces is a corpus that cannot be queried.
 *
 * Changing the model still means changing three things together: the width
 * (DEFAULT_DIMENSIONS in the package, or the EMBED_DIM variable at runtime),
 * the schema's vector(...) column, and a re-ingest so every stored row is
 * re-embedded. db/schema.ts reads the package constant rather than this value,
 * so the schema stays the same whatever the environment says; a disagreement
 * surfaces at embed time rather than as a surprise migration.
 *
 *   nomic-embed-text (Ollama, default) -> 768
 *   mxbai-embed-large (Ollama)         -> 1024
 *   voyage-3 (Voyage AI)               -> 1024
 *   text-embedding-3-small (OpenAI)    -> 1536
 */
import { readEmbedConfig } from "@triage/embeddings";

const embedding = readEmbedConfig();

export const EMBED_DIM = embedding.dimensions;
export const EMBED_PROVIDER = embedding.provider;
export const OLLAMA_URL = embedding.ollamaUrl;
export const OLLAMA_EMBED_MODEL = embedding.ollamaModel;
export const VOYAGE_EMBED_MODEL = embedding.voyageModel;

// Drafting model (Anthropic).
export const DRAFT_MODEL = process.env.DRAFT_MODEL ?? "claude-sonnet-4-6";

// Retrieval knobs.
export const PRECEDENT_K = Number(process.env.PRECEDENT_K ?? 3); // similar past tickets
export const POLICY_K = Number(process.env.POLICY_K ?? 5); // policy passages
export const MIN_SIMILARITY = Number(process.env.MIN_SIMILARITY ?? 0.45); // 0..1 cosine
