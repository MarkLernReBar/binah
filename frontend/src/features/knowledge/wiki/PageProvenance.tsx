/**
 * PageProvenance — who owns a page, where its text came from and when, read from
 * one server answer for authored articles and accepted Brain pages alike.
 */
import { useQuery } from '@tanstack/react-query';
import { requestJson } from '@/data/apiClient';
import { formatPersonDisplayName } from '@/data/personDisplayName';
import { humanize } from '../knowledgeFormat';
import { type ReaderDocument } from './companyBrainReaderState';

type Provenance = { owner: string; source: string; saved_at: string };

const DICT_KIND_LABELS: Record<string, string> = {
  master_prompt: 'Master prompt',
  v2_source: 'Imported knowledge',
  transcript: 'Call transcript',
  public_post: 'Public post',
  sender_identity: 'Sender profile',
  migration: 'Imported knowledge',
};

const COLON_PREFIX_LABELS: Record<string, string> = {
  system: 'Company Brain',
  'add-knowledge': 'Added in Knowledge',
  'aria-chat': 'Aria conversation',
  dreaming: 'Nightly review',
  brain_page_unlinked: 'Company Brain',
  brain_page_edits: 'Company Brain',
  master_prompt: 'Master prompt',
  migration: 'Imported knowledge',
};

/**
 * Operator-facing provenance source label: converts raw Python/JSON dict reprs
 * and internal colon-delimited source references into plain English while
 * preserving already-human labels untouched.
 */
export function formatProvenanceSource(raw: string): string {
  const trimmed = raw.trim();
  if (!trimmed) return 'Company Brain';
  if (trimmed.startsWith('{') && trimmed.endsWith('}')) {
    const kindMatch = /['"]kind['"]\s*:\s*['"]([^'"]+)['"]/.exec(trimmed);
    const kind = kindMatch?.[1]?.trim().toLowerCase();
    if (kind) {
      return DICT_KIND_LABELS[kind] ?? humanize(kind);
    }
    return 'Company Brain';
  }
  const colonIndex = trimmed.indexOf(':');
  if (colonIndex > 0 && !trimmed.slice(colonIndex + 1).startsWith(' ')) {
    const prefix = trimmed.slice(0, colonIndex).toLowerCase();
    if (COLON_PREFIX_LABELS[prefix]) return COLON_PREFIX_LABELS[prefix];
    if (!/\s/.test(trimmed) && /^[a-z0-9_-]+$/i.test(prefix)) return 'Company Brain';
  }
  return trimmed;
}

async function readProvenance(pageKey: string): Promise<Provenance | null> {
  const raw = await requestJson<Record<string, unknown>>(
    `/organization-knowledge/page-provenance/?page_key=${encodeURIComponent(pageKey)}`
  );
  const { owner, source, saved_at } = raw;
  if (typeof owner !== 'string' || typeof source !== 'string' || typeof saved_at !== 'string') {
    return null;
  }
  return { owner, source, saved_at };
}

export function PageProvenance({ document }: { document: ReaderDocument | null }) {
  const page = document?.page;
  const kind = page?.content.kind;
  const key = page?.entry.page_key ?? null;
  const query = useQuery({
    queryKey: ['knowledge-page-provenance', key, kind],
    queryFn: () => readProvenance(key!),
    enabled: Boolean(key && (kind === 'authored_article' || kind === 'native_brain')),
    retry: false,
  });
  if (!query.data) return null;
  const owner = formatPersonDisplayName(query.data.owner) || query.data.owner;
  const source = formatProvenanceSource(query.data.source);
  return (
    <p className="rb-type-meta" data-testid="page-provenance">
      Owner: {owner} · Source: {source} · Date: {query.data.saved_at.slice(0, 10)}
    </p>
  );
}
