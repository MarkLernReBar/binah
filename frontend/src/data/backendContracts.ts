export type OrganizationSummary = {
  id: string;
  name: string;
  planName: string;
};

export type EngineName = 'Outbound Engine';

export type OrganizationContext = {
  id: string;
  name: string;
  kind: 'Organization';
  planName: string;
  engineName: EngineName;
};

export type EngineSummary = {
  id: string;
  label: string;
  status: 'active' | 'coming-soon' | 'disabled';
};

export type CapabilityResult<T> = {
  data: T;
  source: 'fixture' | 'api';
  refreshedAt: string;
};

export type EntitlementsPayload = {
  organization: OrganizationSummary;
  role?: string;
  planVersion?: number | null;
  limits?: Record<string, unknown>;
  moduleDecisions?: Array<{
    key: string;
    label: string;
    enabled: boolean;
    status: string;
    reasonCode?: string | null;
  }>;
  engines: Array<{
    key: string;
    label: string;
    enabled: boolean;
    status?: string;
    readEnabled?: boolean;
    writeEnabled?: boolean;
    reasonCode?: string | null;
  }>;
  modules: string[];
  /** Registered platform services available to this organization and actor. */
  platformServices?: string[];
  /**
   * Complete live shell feature decisions.
   *
   * OPTIONAL ON PURPOSE, and the reason changed. It used to be absent on legacy
   * fixture payloads, which the nav gate then treated permissively. The gate now
   * fails closed and the fixtures declare their licensing, so the only payload
   * that still omits this is `minimalEntitlements` — the fail-closed null object
   * used as the loading and error fallback. Keeping the field optional is what
   * lets that object deny; making it required would force a value there and turn
   * the null object into a grant.
   */
  features?: Record<string, boolean>;
  /**
   * The organization's role overrides for this viewer's role: the `features`
   * keys the live read attributes to `role_entitlement` (a `RoleEntitlement` row).
   * These are the same rows the capability RBAC check reads first
   * (backend/users/command_center_read_model.py role_capability_override), so a
   * read gate can follow a grant or a revoke without guessing. Absent on legacy
   * payloads, which then fall back to the role defaults alone.
   */
  roleOverrides?: Record<string, boolean>;
  navigation?: {
    projection: 'single_engine_operator' | 'multi_engine_operator' | 'platform_admin';
    engineKeys: string[];
    moduleHomes: string[];
    source: 'entitlements';
  };
};

export type AttentionItem = {
  id: string;
  type: 'approval' | 'research' | 'lane' | 'provider' | 'operation';
  title: string;
  severity: 'info' | 'warning' | 'critical';
  primaryAction: string;
};

export type BackendDenialCode =
  | 'permission_denied'
  | 'module_disabled'
  | 'plan_limit'
  | 'capacity_exhausted'
  | 'missing_provider_config'
  | 'unsafe_dry_run_mode';

export type BackendDenialPayload = {
  code: BackendDenialCode;
  detail?: string;
  module?: string;
  provider?: string;
  limitName?: string;
};

export type UxGateState = {
  state:
    | 'permission-denied'
    | 'module-disabled'
    | 'plan-limit'
    | 'capacity-exhausted'
    | 'provider-missing'
    | 'safe-mode';
  title: string;
  body: string;
  actionLabel: string;
  severity: 'info' | 'warning' | 'critical';
};

export type BackendResearchRow = {
  id: string;
  account_name: string;
  contact_name: string;
  readiness: 'ready' | 'needs-review' | 'blocked';
  confidence: number;
  proof: Array<{ label: string; value: string }>;
};

export type BackendEnrollmentSource = {
  key: 'existing-list' | 'research' | 'lanes';
  label: string;
  enabled: boolean;
};

export type ApprovalActionIntent = {
  kind: 'send' | 'crm_write' | 'config_change' | 'draft_only';
  label: string;
};

export type SequenceListItem = {
  id: string;
  name: string;
  status: 'draft' | 'active' | 'paused';
  enrolledCount: number;
};
