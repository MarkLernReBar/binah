/**
 * The assistant Knowledge client: four calls, typed by the contracts beside it.
 *
 * Same-origin, session-cookie authenticated, CSRF on every POST — all of that is the
 * project's own `requestJson`, so this module adds no second transport and no token
 * handling. What it adds is the one thing a caller needs and `fetch` does not give:
 * a refusal keeps the server's error CODE, so the screen can say "this conversation
 * has used its searches" instead of "something went wrong".
 */
import { requestJson } from '@/data/apiClient';
import {
  errorBodySchema,
  followUpResponseSchema,
  finderResponseSchema,
  proposalResponseSchema,
  queryResponseSchema,
  receiptListSchema,
  receiptSchema,
  scopeResponseSchema,
  type FollowUpResponse,
  type ProposalResponse,
  type QueryResponse,
  type ReceiptList,
  type AssistantReceipt,
  type AssistantScope,
  type SearchAllowance,
} from './contracts';

/** The assistant routes' root. `requestJson` prepends `/api`, not `/api/v1`. */
const BASE = '/api';
const PREFIX = '/assistant';

export class AssistantApiError extends Error {
  /** The server's own code, or `contract_mismatch` / `network_error` from this layer. */
  readonly code: string;
  readonly status: number;
  readonly allowance: SearchAllowance | null;

  constructor(message: string, options: { code: string; status: number; allowance?: SearchAllowance | null }) {
    super(message);
    this.name = 'AssistantApiError';
    this.code = options.code;
    this.status = options.status;
    this.allowance = options.allowance ?? null;
  }
}

async function call<T>(
  path: string,
  options: { method?: 'GET' | 'POST'; body?: unknown; parse: (value: unknown) => T; query?: Record<string, string | number> }
): Promise<T> {
  const query = options.query
    ? `?${new URLSearchParams(
        Object.entries(options.query).map(([key, value]) => [key, String(value)])
      ).toString()}`
    : '';
  let raw: unknown;
  try {
    raw = await requestJson<unknown>(`${PREFIX}${path}${query}`, {
      baseUrl: BASE,
      method: options.method ?? 'GET',
      ...(options.body === undefined ? {} : { body: JSON.stringify(options.body) }),
    });
  } catch (error) {
    throw toAssistantError(error);
  }
  try {
    return options.parse(raw);
  } catch {
    throw new AssistantApiError(
      'The server answered in a shape this screen does not understand.',
      { code: 'contract_mismatch', status: 0 }
    );
  }
}

/**
 * Turn a rejected request into an `AssistantApiError`.
 *
 * `requestJson` rejects with whatever it could read: a parsed error body on a
 * non-2xx, or a transport error. Both are mapped here, once, so no caller has to
 * know which layer refused.
 */
function toAssistantError(error: unknown): AssistantApiError {
  if (error instanceof AssistantApiError) {
    return error;
  }
  const candidate = error as { status?: number; body?: unknown; message?: string; payload?: unknown };
  const status = typeof candidate?.status === 'number' ? candidate.status : 0;
  const body = errorBodySchema.safeParse(candidate?.body ?? candidate?.payload);
  if (body.success) {
    return new AssistantApiError(body.data.error.message, {
      code: body.data.error.code,
      status,
      allowance: body.data.allowance ?? null,
    });
  }
  return new AssistantApiError(
    candidate?.message || 'The assistant could not reach the Knowledge service.',
    { code: 'network_error', status }
  );
}

export async function fetchScope(): Promise<AssistantScope> {
  return call('/scope/', { parse: (value) => scopeResponseSchema.parse(value) });
}

export type AskQuestionInput = {
  question: string;
  conversationId: string;
  limit?: number;
};

export async function askQuestion(input: AskQuestionInput): Promise<QueryResponse> {
  return call('/query/', {
    method: 'POST',
    body: {
      question: input.question,
      conversation_id: input.conversationId,
      ...(input.limit === undefined ? {} : { limit: input.limit }),
    },
    parse: (value) => queryResponseSchema.parse(value),
  });
}

export function findRelatedPages(input: AskQuestionInput) {
  return call('/finder/', {
    method: 'POST',
    body: { question: input.question, conversation_id: input.conversationId },
    parse: value => finderResponseSchema.parse(value),
  });
}

export type FollowUpInput = {
  conversationId: string;
  pageId?: string;
  previousAnswer?: string;
  message?: string;
};

export async function followUp(input: FollowUpInput): Promise<FollowUpResponse> {
  return call('/follow-up/', {
    method: 'POST',
    body: {
      conversation_id: input.conversationId,
      ...(input.pageId ? { page_id: input.pageId } : {}),
      ...(input.previousAnswer ? { previous_answer: input.previousAnswer } : {}),
      ...(input.message ? { message: input.message } : {}),
    },
    parse: (value) => followUpResponseSchema.parse(value),
  });
}

export type SubmitProposalInput = {
  conversationId: string;
  title: string;
  statement: string;
  body?: string;
  sourceNote?: string;
};

export async function submitProposal(input: SubmitProposalInput): Promise<ProposalResponse> {
  return call('/proposals/', {
    method: 'POST',
    body: {
      conversation_id: input.conversationId,
      title: input.title,
      statement: input.statement,
      ...(input.body ? { body: input.body } : {}),
      ...(input.sourceNote ? { source_note: input.sourceNote } : {}),
    },
    parse: (value) => proposalResponseSchema.parse(value),
  });
}

export async function listReceipts(
  conversationId: string,
  kind?: 'answer' | 'followup' | 'proposal'
): Promise<ReceiptList> {
  return call('/receipts/', {
    parse: (value) => receiptListSchema.parse(value),
    query: { conversation_id: conversationId, ...(kind ? { kind } : {}) },
  });
}

export async function readReceipt(receiptId: string): Promise<AssistantReceipt> {
  return call(`/receipts/${receiptId}/`, { parse: (value) => receiptSchema.parse(value) });
}
