/**
 * The screen's state, in one place.
 *
 * Three rules this hook keeps, because the UI cannot:
 *
 * - the conversation id is minted once per mount. The server's search allowance is
 *   per conversation, so a re-render must not look like a new conversation and a
 *   new conversation must not silently inherit an exhausted one;
 * - a refusal keeps its code and its allowance. The screen renders a sentence from
 *   the server, and the remaining search count when the server sent one;
 * - a result is never quietly replaced. Asking again appends a turn, so the citation
 *   a follow-up names is still on screen when the follow-up comes back.
 */
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  AssistantApiError,
  askQuestion,
  fetchScope,
  findRelatedPages,
  followUp,
  listReceipts,
  submitProposal,
} from './knowledgeAssistantClient';
import type {
  AssistantCitation,
  AssistantReceipt,
  AssistantScope,
  FollowUpResponse,
  FinderResponse,
  GroundedAnswer,
  SubmittedProposal,
} from './contracts';

export type Turn = {
  id: number;
  question: string;
  answer: GroundedAnswer;
  receipt: AssistantReceipt;
  followUp: FollowUpResponse | null;
};

export type Refusal = {
  code: string;
  message: string;
  remaining: number | null;
  limit: number | null;
};

function newConversationId(): string {
  const random = globalThis.crypto?.randomUUID?.();
  return random ? `assistant-${random}` : `assistant-${Date.now()}-${Math.random().toString(16).slice(2)}`;
}

function toRefusal(error: unknown): Refusal {
  if (error instanceof AssistantApiError) {
    return {
      code: error.code,
      message: error.message,
      remaining: error.allowance?.remaining ?? null,
      limit: error.allowance?.limit ?? null,
    };
  }
  return {
    code: 'network_error',
    message: 'The assistant could not reach the Knowledge service.',
    remaining: null,
    limit: null,
  };
}

export function useKnowledgeAssistant() {
  const conversationId = useMemo(() => newConversationId(), []);
  const [scope, setScope] = useState<AssistantScope | null>(null);
  const [scopeError, setScopeError] = useState<Refusal | null>(null);
  const [found, setFound] = useState<Array<{ question: string; result: FinderResponse }>>([]);
  const [turns, setTurns] = useState<Turn[]>([]);
  const [receipts, setReceipts] = useState<AssistantReceipt[]>([]);
  const [proposal, setProposal] = useState<SubmittedProposal | null>(null);
  const [refusal, setRefusal] = useState<Refusal | null>(null);
  const [pending, setPending] = useState<'scope' | 'query' | 'finder' | 'followup' | 'proposal' | null>('scope');
  const [announcement, setAnnouncement] = useState('');
  const nextTurnId = useRef(1);

  const refreshReceipts = useCallback(async () => {
    try {
      const list = await listReceipts(conversationId);
      setReceipts(list.receipts);
    } catch {
      // The receipt list is supporting evidence. A failure here must not replace a
      // result the operator can already read.
      setReceipts([]);
    }
  }, [conversationId]);

  useEffect(() => {
    let live = true;
    fetchScope()
      .then((value) => {
        if (live) {
          setScope(value);
          setScopeError(null);
        }
      })
      .catch((error) => {
        if (live) {
          setScopeError(toRefusal(error));
        }
      })
      .finally(() => {
        if (live) {
          setPending(null);
        }
      });
    return () => {
      live = false;
    };
  }, []);

  const ask = useCallback(
    async (question: string) => {
      const trimmed = question.trim();
      if (!trimmed) {
        return null;
      }
      setPending('query');
      setRefusal(null);
      try {
        const response = await askQuestion({ question: trimmed, conversationId });
        const turn: Turn = {
          id: nextTurnId.current,
          question: trimmed,
          answer: response.answer,
          receipt: response.receipt,
          followUp: null,
        };
        nextTurnId.current += 1;
        setTurns((current) => [...current, turn]);
        const factualCount = response.answer.citations.filter(
          c => c.evidence_kind !== 'document' && c.claim_ids.length && c.source_refs.length
        ).length;
        setAnnouncement(
          response.answer.citations.length === 0
            ? `Nothing recorded for “${trimmed}”. ${response.answer.empty_content}`
            : factualCount === 0 ? 'Matching documents found. No current sourced claims.'
            : `${factualCount} accepted ${
                factualCount === 1 ? 'page' : 'pages'
              } cited for “${trimmed}”.`
        );
        void refreshReceipts();
        return turn;
      } catch (error) {
        const refused = toRefusal(error);
        setRefusal(refused);
        setAnnouncement(refused.message);
        return null;
      } finally {
        setPending(null);
      }
    },
    [conversationId, refreshReceipts]
  );

  const find = async (question: string) => {
    if (!question.trim()) return;
    setPending('finder');
    setRefusal(null);
    try {
      const result = await findRelatedPages({ question, conversationId });
      setFound(previous => [...previous, { question, result }]);
      setAnnouncement(`Found ${result.finder.entries.length} related pages.`);
      await refreshReceipts();
    } catch (error) {
      const failure = toRefusal(error);
      setRefusal(failure);
      setAnnouncement(failure.message);
    } finally {
      setPending(null);
    }
  };

  const readAgain = useCallback(
    async (turnId: number, pageId: string, message = '') => {
      setPending('followup');
      setRefusal(null);
      try {
        const response = await followUp({
          conversationId,
          pageId,
          ...(message ? { message } : {}),
        });
        setTurns((current) =>
          current.map((turn) => (turn.id === turnId ? { ...turn, followUp: response } : turn))
        );
        setAnnouncement(
          response.reply
            ? 'The answer about that page is ready.'
            : response.pages.length
              ? 'The page was read again.'
              : 'That page could not be opened again. Nothing was retracted.'
        );
        void refreshReceipts();
        return response;
      } catch (error) {
        const refused = toRefusal(error);
        setRefusal(refused);
        setAnnouncement(refused.message);
        return null;
      } finally {
        setPending(null);
      }
    },
    [conversationId, refreshReceipts]
  );

  const askAboutLastAnswer = useCallback(
    async (turn: Turn, message: string) => {
      setPending('followup');
      setRefusal(null);
      try {
        const response = await followUp({
          conversationId,
          previousAnswer: turn.answer.citation_lines.join(' | '),
          message,
        });
        setTurns((current) =>
          current.map((item) => (item.id === turn.id ? { ...item, followUp: response } : item))
        );
        setAnnouncement(response.reply ? 'Answered from the page the last answer cited.' : '');
        void refreshReceipts();
        return response;
      } catch (error) {
        const refused = toRefusal(error);
        setRefusal(refused);
        setAnnouncement(refused.message);
        return null;
      } finally {
        setPending(null);
      }
    },
    [conversationId, refreshReceipts]
  );

  const propose = useCallback(
    async (input: { title: string; statement: string; body?: string; sourceNote?: string }) => {
      setPending('proposal');
      setRefusal(null);
      try {
        const response = await submitProposal({ ...input, conversationId });
        setProposal(response.proposal);
        setAnnouncement(
          `Proposed “${response.proposal.title}”. It waits for an administrator; nothing in the Brain changed.`
        );
        void refreshReceipts();
        return response.proposal;
      } catch (error) {
        const refused = toRefusal(error);
        setRefusal(refused);
        setAnnouncement(refused.message);
        return null;
      } finally {
        setPending(null);
      }
    },
    [conversationId, refreshReceipts]
  );

  return {
    conversationId,
    scope,
    scopeError,
    turns,
    receipts,
    proposal,
    refusal,
    pending,
    announcement,
    ask,
    find,
    found,
    readAgain,
    askAboutLastAnswer,
    propose,
  };
}

export type KnowledgeAssistantState = ReturnType<typeof useKnowledgeAssistant>;

/** The citation a follow-up names: the first one an answer printed. */
export function firstCitation(answer: GroundedAnswer): AssistantCitation | null {
  return answer.citations[0] ?? null;
}
