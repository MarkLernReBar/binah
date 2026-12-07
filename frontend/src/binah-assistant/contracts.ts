/**
 * The wire contracts of the assistant Knowledge API, validated at the boundary.
 *
 * Why parse instead of cast: these payloads decide whether a page may be cited and
 * how much search a conversation has left. A cast would let a renamed field turn
 * "the Brain has nothing recorded" into "the request failed", or an empty budget
 * into "unlimited". Each schema below is the shape the Django app returns
 * (`backend/knowledge_assistant`), and a mismatch is reported as a broken contract
 * rather than rendered as data.
 */
import { z } from 'zod';

export const citationSchema = z.object({
  ref: z.string(),
  page_id: z.string().min(1),
  slug: z.string(),
  title: z.string(),
  page_type: z.string(),
  path: z.string().min(1),
  snippet: z.string(),
  as_of: z.string(),
  stale: z.boolean(),
  owner: z.string(),
  claim_ids: z.array(z.string()),
  source_refs: z.array(z.string()),
  citation: z.string().min(1),
  authority: z.literal('accepted'),
  evidence_kind: z.enum(['claim', 'document']).optional(),
  facts: z.array(z.object({ id: z.string(), text: z.string(), source_ref: z.string() })).optional(),
});

export type AssistantCitation = z.infer<typeof citationSchema>;

export const allowanceSchema = z.object({
  limit: z.number().int().nonnegative(),
  used: z.number().int().nonnegative(),
  remaining: z.number().int().nonnegative(),
});

export type SearchAllowance = z.infer<typeof allowanceSchema>;

export const answerSchema = z.object({
  status: z.enum(['grounded', 'entry_points', 'empty']),
  citations: z.array(citationSchema),
  citation_lines: z.array(z.string()),
  empty_content: z.string(),
  scan_bounded: z.boolean(),
  lens_refusal: z.string().nullable(),
  latency_ms: z.number(),
  allowance: allowanceSchema.nullable(),
  proves: z.array(z.string()),
  does_not_prove: z.array(z.string()),
  replayed: z.boolean().optional(),
});

export type GroundedAnswer = z.infer<typeof answerSchema>;

export const receiptSchema = z.object({
  view: z.enum(['historical_record', 'current_evidence']).optional(),
  recorded_status: z.string().optional(),
  receipt_id: z.string().min(1),
  kind: z.enum(['answer', 'finder', 'followup', 'proposal']),
  operation: z.string(),
  status: z.string(),
  conversation_id: z.string(),
  actor_id: z.string(),
  purpose: z.string(),
  question_hash: z.string(),
  served_page_ids: z.array(z.string()),
  citations: z.array(citationSchema.partial({ citation: true, authority: true })),
  knowledge_receipt_id: z.string().nullable(),
  budget: z.record(z.string(), z.unknown()),
  consumption: z.record(z.string(), z.unknown()),
  proves: z.array(z.string()),
  does_not_prove: z.array(z.string()),
  detail: z.record(z.string(), z.unknown()),
  latency_ms: z.number(),
  object_count: z.number(),
  created_at: z.string(),
});

export type AssistantReceipt = z.infer<typeof receiptSchema>;

export const queryResponseSchema = z.object({
  answer: answerSchema,
  receipt: receiptSchema,
  replayed: z.boolean().optional(),
});

export type QueryResponse = z.infer<typeof queryResponseSchema>;

export const finderResponseSchema = z.object({
  finder: z.object({
    status: z.enum(['grounded', 'entry_points', 'empty']),
    entries: z.array(z.object({
      subject_key: z.string(), kind: z.string(), title: z.string(),
      reader_path: z.string().startsWith('/knowledge?page='),
      why_snippet: z.string(), epistemic_status: z.string(),
      citation: citationSchema.nullable(),
    })),
    judge: z.object({ status: z.string(), skip_reason: z.string() }),
    recall: z.object({ complete: z.boolean(), stopped: z.string() }),
    native_pages: z.string(),
    allowance: allowanceSchema.nullable(),
  }),
  receipt: receiptSchema,
});
export type FinderResponse = z.infer<typeof finderResponseSchema>;

export const followedPageSchema = z.object({
  evidence_kind: z.enum(['claim', 'document']).optional(),
  id: z.string(),
  slug: z.string(),
  title: z.string(),
  page_type: z.string(),
  body: z.string().optional(),
  claims: z.array(z.record(z.string(), z.unknown())).optional(),
  as_of: z.string().optional(),
  owner: z.string().optional(),
});

export type FollowedPage = z.infer<typeof followedPageSchema>;

export const followUpResponseSchema = z.object({
  status: z.enum(['succeeded', 'entry_points', 'empty']),
  followup: z.union([z.literal('challenge'), z.literal('provenance'), z.literal('')]),
  reply: z.string(),
  citations: z.array(citationSchema),
  pages: z.array(followedPageSchema),
  receipt: receiptSchema,
});

export type FollowUpResponse = z.infer<typeof followUpResponseSchema>;

export const proposalSchema = z.object({
  status: z.literal('proposed'),
  activates_knowledge: z.literal(false),
  page_id: z.string(),
  slug: z.string(),
  page_type: z.string(),
  title: z.string(),
  review_url: z.string(),
  next_step: z.string(),
  replayed: z.boolean().optional(),
});

export type SubmittedProposal = z.infer<typeof proposalSchema>;

export const proposalResponseSchema = z.object({
  proposal: proposalSchema,
  readable_as_accepted: z.boolean().optional(),
  receipt: receiptSchema,
  replayed: z.boolean().optional(),
});

export type ProposalResponse = z.infer<typeof proposalResponseSchema>;

export const scopeResponseSchema = z.object({
  reader: z.object({
    actor_id: z.string(),
    access_grants_count: z.number(),
  }),
  finder: z.object({
    admitted: z.boolean(),
    reason: z.string(),
  }),
  mounts: z.object({
    tools: z.record(
      z.string(),
      z.object({ tool: z.string(), admitted: z.boolean(), reason: z.string() })
    ),
    admitted: z.array(z.string()),
  }),
  limits: z.object({
    max_question_chars: z.number(),
    searches_per_conversation: z.number(),
    proposals_per_conversation: z.number(),
    citations_per_query: z.number(),
    followup_pages: z.number(),
    max_previous_answer_chars: z.number(),
  }),
  routes: z.object({
    knowledge_page: z.string(),
    review_queue: z.string(),
  }),
});

export type AssistantScope = z.infer<typeof scopeResponseSchema>;

export const receiptListSchema = z.object({
  receipts: z.array(receiptSchema),
  count: z.number(),
});

export type ReceiptList = z.infer<typeof receiptListSchema>;

/** A typed refusal: the code the server chose, and the sentence it wrote for it. */
export type AssistantErrorBody = {
  error: { code: string; message: string; fields?: Record<string, unknown> };
  allowance?: SearchAllowance;
};

export const errorBodySchema = z.object({
  error: z.object({
    code: z.string(),
    message: z.string(),
    fields: z.record(z.string(), z.unknown()).optional(),
  }),
  allowance: allowanceSchema.optional(),
});
