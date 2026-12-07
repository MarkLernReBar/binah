const EMAIL_PATTERN = /^[^\s@]+@[^\s@]+\.[^\s@]+$/;

function titleCasePart(word: string): string {
  if (!word) return '';
  return word.charAt(0).toUpperCase() + word.slice(1).toLowerCase();
}

/**
 * Convert an email address's local part into a human-readable display name
 * (e.g. `jane.doe@acme.com` -> `Jane Doe`).
 */
export function nameFromEmail(email: string): string {
  const trimmed = email.trim();
  if (!trimmed) return '';
  const local = trimmed.split('@')[0] ?? trimmed;
  const words = local.split(/[._+-]+/).filter(Boolean);
  return words.length ? words.map(titleCasePart).join(' ') : trimmed;
}

/**
 * Return a human-readable person display name (UX-16):
 * - When `displayName` is non-empty and not itself an email address, keep it.
 * - Otherwise, format the email local part into title-cased words instead of
 *   displaying a raw email address as a person's name.
 */
export function formatPersonDisplayName(
  displayName: string | null | undefined,
  fallbackEmail?: string | null | undefined
): string {
  const candidate = (displayName ?? '').trim();
  if (candidate && !EMAIL_PATTERN.test(candidate)) {
    return candidate;
  }
  const source = candidate || (fallbackEmail ?? '').trim();
  if (!source) return '';
  return nameFromEmail(source);
}

/**
 * Format a numeric task/capacity value for human display without floating-point
 * noise (e.g. `9.640625` -> `9.6`, `9.99` -> `10`, `34.98` -> `35`, `52.5` -> `52.5`).
 */
export function formatHumanTaskNumber(value: number): string {
  const rounded = Math.round(value * 10) / 10;
  return Object.is(rounded, -0) ? '0' : rounded.toLocaleString();
}
