import { Select } from '@/design-system';
import { useEffect, useRef, useState } from 'react';
import { brainDecisionFailure, setBrainPageRole } from '../brain/brainAdapter';
import type { ReaderPage } from './wikiCatalogContracts';
import { resetWikiGraphCaches } from './WikiGraphCanvas';

/** The roles an administrator can set. `unknown` is a placeholder and cannot be chosen. */
export const PAGE_ROLE_OPTIONS = [
  { value: 'self', label: 'Self' },
  { value: 'customer', label: 'Customer' },
  { value: 'prospect', label: 'Prospect' },
  { value: 'competitor', label: 'Competitor' },
  { value: 'partner', label: 'Partner' },
  { value: 'vendor', label: 'Vendor' },
  { value: 'investor', label: 'Investor' },
  { value: 'other', label: 'Other' },
];
const KNOWN_ROLES = new Set(PAGE_ROLE_OPTIONS.map(option => option.value));

/** The accepted role the page shows today (a tenant role included), or '' when it needs one. */
function currentRole(page: ReaderPage): string {
  const accepted = (page.entry.classification.roles ?? [])
    .filter(
      statement =>
        statement.status === 'accepted' &&
        (KNOWN_ROLES.has(statement.role) || statement.role.startsWith('tenant:'))
    )
    .map(statement => statement.role);
  return (
    PAGE_ROLE_OPTIONS.find(option => accepted.includes(option.value))?.value ??
    accepted.find(role => role.startsWith('tenant:')) ??
    ''
  );
}

/**
 * One control for an administrator to confirm or change the role of an organization or
 * person page. A role becomes knowledge only when an administrator confirms it here.
 */
export function PageRoleControl({
  page,
  canManage,
  onChanged,
}: {
  page: ReaderPage;
  canManage: boolean;
  /** Runs after the server accepted the role: reload the page and the library. */
  onChanged: () => void;
}) {
  const [pending, setPending] = useState(false);
  const [error, setError] = useState('');
  // The role the administrator just set, kept with the page it was set on.
  const [chosen, setChosen] = useState<{ slug: string; role: string } | null>(null);
  const mounted = useRef(true);
  useEffect(
    () => () => {
      mounted.current = false;
    },
    []
  );
  const { entry } = page;
  const type = entry.classification.type;
  if (
    !canManage ||
    page.mode !== 'current' ||
    entry.authority_kind !== 'native_brain' ||
    !entry.subject_slug ||
    !(type === 'account' || type === 'company' || type === 'person')
  )
    return null;
  const slug = entry.subject_slug;
  const shown = chosen && chosen.slug === slug ? chosen.role : currentRole(page);
  // A role the tenant defined shows by its own name, beside the core roles.
  const options = shown.startsWith('tenant:')
    ? [{ value: shown, label: shown.slice('tenant:'.length) }, ...PAGE_ROLE_OPTIONS]
    : PAGE_ROLE_OPTIONS;
  async function change(role: string) {
    if (pending || !role || role === shown) return;
    setPending(true);
    setError('');
    try {
      await setBrainPageRole(slug, role);
    } catch (failure) {
      if (!mounted.current) return;
      setError(brainDecisionFailure(failure).message);
      setPending(false);
      return;
    }
    if (!mounted.current) return;
    setChosen({ slug, role });
    setPending(false);
    resetWikiGraphCaches();
    onChanged();
  }
  return (
    <div className="company-brain-actions">
      <span className="rb-type-meta">Role</span>
      <Select
        aria-label="Role"
        size="sm"
        options={options}
        value={shown}
        placeholder="Needs a role"
        disabled={pending}
        onChange={role => void change(role)}
      />
      <p className="rb-type-meta">A role is knowledge only once an administrator confirms it.</p>
      {error ? <p role="alert">{error}</p> : null}
    </div>
  );
}
