/**
 * The wire contract for connected sources, and what each provider means.
 *
 * The backend package `connected_sources.providers` owns the behaviour: it
 * validates a locator, pulls one page per call and keeps the cursor as a
 * checkpoint. This module owns only what the page must render, so the page never
 * invents a provider's scope or claims a sync succeeded when the server said
 * something else.
 *
 * Envelopes are parsed, not cast (the Brain adapter's rule): a field the server
 * stops sending fails loud instead of rendering blank.
 */
import { z } from 'zod';

/** The providers the create form offers. A stored row may name any provider string. */
export const SOURCE_PROVIDER_IDS = ['slack', 'hubspot', 'github'] as const;
export type SourceProvider = (typeof SOURCE_PROVIDER_IDS)[number];

export type ProviderGuide = {
  /** Human name for the provider. */
  label: string;
  /** What the operator pastes into the locator field, in that provider's own words. */
  locatorLabel: string;
  locatorPlaceholder: string;
  /** Where to find the locator, and exactly what Binah will read. */
  locatorHelp: string;
  /** The scopes the token needs, stated as capabilities rather than scope strings. */
  permissions: string[];
  /** GitHub reads public repositories without a credential. */
  tokenRequired: boolean;
  tokenHelp: string;
};

export const PROVIDER_GUIDES: Record<SourceProvider, ProviderGuide> = {
  slack: {
    label: 'Slack',
    locatorLabel: 'Public channel ID',
    locatorPlaceholder: 'C0123456789',
    locatorHelp:
      'Open the channel in Slack, then About → Channel details. Binah reads the messages in that one public channel.',
    permissions: [
      'Read message history in the selected public channel: the text of each message, plus the fallback text attachments carry',
      'Follow a message back to its Slack permalink, built from the workspace URL',
      'No direct messages, private channels, member profiles or display names are read',
    ],
    tokenRequired: true,
    tokenHelp:
      'A Slack bot token for this workspace, with history read access to the channel. It is stored encrypted and never shown again.',
  },
  hubspot: {
    label: 'HubSpot',
    locatorLabel: 'Pipeline ID',
    locatorPlaceholder: '12345678',
    locatorHelp:
      'Settings → Objects → Deals → Pipelines. Binah reads the deals in that one pipeline: name, stage, amount and close date.',
    permissions: [
      'Read deal records in the selected pipeline: name, stage, amount and close date',
      'No companies, contacts, activities, notes or other objects are read',
    ],
    tokenRequired: true,
    tokenHelp:
      'A HubSpot private app token with deal read access. It is stored encrypted and never shown again.',
  },
  github: {
    label: 'GitHub',
    locatorLabel: 'Public repository',
    locatorPlaceholder: 'owner/repository',
    locatorHelp:
      'The owner and repository name, for example binah-org/binah. Only public repositories are read, and no token is needed.',
    permissions: [
      'Read the selected public repository’s metadata and its issues: title, body, state and labels',
      'No files, code, comments or pull requests are read',
    ],
    tokenRequired: false,
    tokenHelp: '',
  },
};

/**
 * The guide for a stored provider. A provider this build does not offer still
 * renders its own name and locator rather than failing the whole list.
 */
export function providerGuide(provider: string): ProviderGuide {
  const known = PROVIDER_GUIDES[provider as SourceProvider];
  if (known) return known;
  return {
    label: provider,
    locatorLabel: 'Locator',
    locatorPlaceholder: '',
    locatorHelp: 'The identifier this provider needs.',
    permissions: [],
    tokenRequired: false,
    tokenHelp: '',
  };
}

/**
 * `last_status` stays a string on purpose. The contract names never, succeeded,
 * partial and failed, and permits pending and running; anything else is shown
 * verbatim rather than mapped onto a success the server did not claim.
 */
const connectionSchema = z.object({
  id: z.string().min(1),
  provider: z.string().min(1),
  locator: z.string(),
  label: z.string(),
  enabled: z.boolean(),
  /** The recorded consent to propose this source's material into review. */
  share_with_workspace: z.boolean().optional().default(true),
  /**
   * The separate, optional consent to send this source's text to the workspace's
   * configured decision and extraction providers. Absent means off: a server that
   * does not send the field cannot be read as consenting.
   */
  model_assisted: z.boolean().optional().default(false),
  /** What the last run's classification used, in the server's own words. */
  model_state: z.string().optional().default(''),
  model_reason: z.string().optional().default(''),
  last_status: z.string().min(1),
  /** Newly proposed materials in the last sync, never a total. */
  last_count: z.number().int().nonnegative(),
  last_synced_at: z.string().nullable(),
  // The contract types this as text; a null is the natural "no error" wire
  // shape and is read as empty rather than failing the whole list.
  last_error: z
    .string()
    .nullish()
    .transform(value => value ?? ''),
});

export type SourceConnection = z.infer<typeof connectionSchema>;

const connectionListSchema = z.object({
  connections: z.array(connectionSchema),
  /**
   * The consent sentence the create form shows next to the model-assisted
   * checkbox. Served by the backend so the wording cannot drift from the code
   * that enforces it; when it is missing the form uses `MODEL_ASSIST_FALLBACK`.
   */
  model_assist_consent: z.string().optional().default(''),
});

/**
 * Shown only when the server did not supply its own sentence. It says the same
 * three things the backend's copy says: off by default, text goes to the
 * workspace's decision and extraction providers, and that can cost money.
 */
export const MODEL_ASSIST_FALLBACK =
  'Model assistance is off unless you turn it on. When it is on, the text of items from this ' +
  "source is sent to your workspace's configured decision and extraction providers, which can " +
  'incur charges. Only public material you have already chosen to share with workspace review is ' +
  'sent, and everything stays a proposal for a person to approve.';

export const dreamingSettingsSchema = z.object({
  enabled: z.boolean(),
  /** The hour the nightly run starts, in UTC. */
  utc_hour: z.number().int().min(0).max(23),
});

export type DreamingSettings = z.infer<typeof dreamingSettingsSchema>;

function parseEnvelope<T>(schema: z.ZodType<T>, payload: unknown, where: string): T {
  const parsed = schema.safeParse(payload);
  if (!parsed.success) {
    const issue = parsed.error.issues[0];
    const path = issue.path.length ? issue.path.map(String).join('.') : 'body';
    throw new Error(`${where} response: ${path} ${issue.message}`);
  }
  return parsed.data;
}

export type SourceList = {
  connections: SourceConnection[];
  /** The server's own consent sentence; empty when it did not send one. */
  modelAssistConsent: string;
};

export function parseConnectionListEnvelope(payload: unknown): SourceList {
  const parsed = parseEnvelope(connectionListSchema, payload, 'Sources');
  return {
    connections: parsed.connections,
    modelAssistConsent: parsed.model_assist_consent,
  };
}

export function parseConnectionList(payload: unknown): SourceConnection[] {
  return parseConnectionListEnvelope(payload).connections;
}

/**
 * How an item's classification was produced, straight from the server's state.
 * `unknown` keeps a state this build does not know verbatim instead of guessing.
 */
export type ModelState =
  | 'not_requested'
  | 'used'
  | 'unavailable'
  | 'refused_private'
  | 'budget'
  | 'unknown';

export function modelState(state: string): ModelState {
  switch (state) {
    case 'not_requested':
    case 'used':
    case 'unavailable':
    case 'refused_private':
    case 'budget':
      return state;
    default:
      return 'unknown';
  }
}

/** What the operator should understand from the last run's model state. */
export function modelStateLabel(state: string): string {
  switch (modelState(state)) {
    case 'used':
      return 'Last run: your model classified the items that changed.';
    case 'unavailable':
      return 'Last run: your model was unavailable, so items were classified by rules.';
    case 'refused_private':
      return 'Last run: some text read as private, so it was not sent to a model.';
    case 'budget':
      return "Last run: this run's model allowance was used, so the rest was classified by rules.";
    case 'not_requested':
      return 'Model assistance is off, so items are classified by rules only.';
    default:
      return 'The server did not report how items were classified.';
  }
}

export function parseConnection(payload: unknown): SourceConnection {
  return parseEnvelope(connectionSchema, payload, 'Sources');
}

export function parseDreamingSettings(payload: unknown): DreamingSettings {
  return parseEnvelope(dreamingSettingsSchema, payload, 'Dreaming settings');
}

/** What a `last_status` means for the operator. */
export type SyncState =
  | 'never'
  | 'queued'
  | 'running'
  | 'succeeded'
  | 'partial'
  | 'failed'
  | 'unknown';

export function syncState(status: string): SyncState {
  switch (status.toLowerCase()) {
    case 'never':
      return 'never';
    case 'pending':
    case 'queued':
      return 'queued';
    case 'running':
      return 'running';
    case 'succeeded':
      return 'succeeded';
    case 'partial':
      return 'partial';
    case 'failed':
      return 'failed';
    default:
      return 'unknown';
  }
}

/** `02:00 UTC` from the hour the server reports, without assuming it is 2. */
export function utcHourLabel(hour: number): string {
  return `${String(hour).padStart(2, '0')}:00 UTC`;
}
