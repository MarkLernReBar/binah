import { requestJson } from '@/data/apiClient';

export type MaintenanceKind = 'retire' | 'merge' | 'refresh';

export type MaintenanceProposal = {
  item_ref: string;
  kind: MaintenanceKind;
  rationale: string;
  title: string;
  subject: string;
  object_type: string;
  proposed_at: string;
  can_accept: boolean;
};

export type MaintenanceList = { total: number; items: MaintenanceProposal[]; truncated: boolean };

const BASE = '/organization-knowledge/maintenance-proposals';

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function str(row: Record<string, unknown>, key: string): string {
  const value = row[key];
  if (typeof value !== 'string') throw new Error(`Maintenance response: ${key} is not text`);
  return value;
}

export function parseMaintenanceList(raw: unknown): MaintenanceList {
  if (!isRecord(raw) || !Array.isArray(raw.items) || typeof raw.total !== 'number') {
    throw new Error('Maintenance response: unexpected shape');
  }
  return {
    total: raw.total,
    truncated: raw.truncated === true,
    items: raw.items.map(entry => {
      if (!isRecord(entry)) throw new Error('Maintenance response: item is not an object');
      const kind = str(entry, 'kind');
      if (kind !== 'retire' && kind !== 'merge' && kind !== 'refresh') {
        throw new Error('Maintenance response: unknown kind');
      }
      return {
        item_ref: str(entry, 'item_ref'),
        kind,
        rationale: str(entry, 'rationale'),
        title: str(entry, 'title'),
        subject: str(entry, 'subject'),
        object_type: str(entry, 'object_type'),
        proposed_at: str(entry, 'proposed_at'),
        can_accept: entry.can_accept === true,
      };
    }),
  };
}

export async function fetchMaintenanceProposals(): Promise<MaintenanceList> {
  return parseMaintenanceList(await requestJson<unknown>(`${BASE}/`));
}

export async function decideMaintenanceProposal(
  itemRef: string,
  decision: 'accept' | 'reject',
  reason: string
): Promise<void> {
  await requestJson<unknown>(`${BASE}/decide/`, {
    method: 'POST',
    body: JSON.stringify({ item_ref: itemRef, decision, reason }),
  });
}
