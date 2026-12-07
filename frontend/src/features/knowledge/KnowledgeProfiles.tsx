import {
  createKnowledgeProfile,
  previewKnowledgeProfile,
  saveKnowledgeProfile,
  type ContextProfileDetail,
  type KnowledgeSelection,
} from '@/data/organizationKnowledge';
import {
  Banner,
  Button,
  Checkbox,
  EmptyState,
  Input,
  Pill,
  Select,
  Textarea,
} from '@/design-system';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { useDeferredValue, useEffect, useMemo, useState } from 'react';
import { humanize } from './knowledgeFormat';

import { errorMessage } from './KnowledgeContextComparison';
type ProfileDraft = {
  name: string;
  description: string;
  dimensions: Array<{ key: string; values: string }>;
  inheritUnscoped: boolean;
  eligible: string;
  required: string;
  suppressed: string;
  conflict: ContextProfileDetail['conflict_policy']['on_unresolved'];
};

function profileDraft(profile: ContextProfileDetail): ProfileDraft {
  return {
    name: profile.name,
    description: profile.description,
    dimensions: Object.entries(profile.dimension_filters.include).map(([key, values]) => ({
      key,
      values: values.join(', '),
    })),
    inheritUnscoped: profile.dimension_filters.inherit_unscoped,
    eligible: profile.source_rules.eligible.join(', '),
    required: profile.source_rules.required.join(', '),
    suppressed: profile.source_rules.suppressed.join(', '),
    conflict: profile.conflict_policy.on_unresolved,
  };
}

function selectorList(value: string): string[] {
  return [
    ...new Set(
      value
        .split(',')
        .map(item => item.trim())
        .filter(Boolean)
    ),
  ];
}

function profileSelectionLens(profile: ContextProfileDetail, draft: ProfileDraft) {
  const include = Object.fromEntries(
    draft.dimensions
      .map(row => [row.key.trim().toLowerCase().replaceAll(' ', '_'), selectorList(row.values)])
      .filter(([key, values]) => key && (values as string[]).length)
  );
  return {
    schema_version: 'context-profile-lens.v1' as const,
    dimensions: {
      include,
      exclude: profile.dimension_filters.exclude,
      inherit_unscoped: draft.inheritUnscoped,
    },
    sources: {
      eligible: selectorList(draft.eligible),
      required: selectorList(draft.required),
      suppressed: selectorList(draft.suppressed),
      weights: profile.source_rules.weights,
    },
    conflicts: {
      on_unresolved: draft.conflict,
      precedence: profile.conflict_policy.precedence,
    },
  };
}

export function ProfilesPanel({
  profiles,
  selectedProfileId,
  selection,
  canManage,
  onSelect,
  onSaved,
}: {
  profiles: ContextProfileDetail[];
  selectedProfileId: string;
  selection: KnowledgeSelection;
  canManage: boolean;
  onSelect: (id: string) => void;
  onSaved: (profile: ContextProfileDetail) => void;
}) {
  const selected = profiles.find(profile => profile.id === selectedProfileId);
  const [creating, setCreating] = useState(false);
  const [newName, setNewName] = useState('');
  const [newDescription, setNewDescription] = useState('');
  const [draft, setDraft] = useState<ProfileDraft | null>(selected ? profileDraft(selected) : null);
  const deferredDraft = useDeferredValue(draft);
  const previewLens = useMemo(
    () => (selected && deferredDraft ? profileSelectionLens(selected, deferredDraft) : null),
    [deferredDraft, selected]
  );
  const queryClient = useQueryClient();
  useEffect(() => setDraft(selected ? profileDraft(selected) : null), [selected]);

  const previewQuery = useQuery({
    queryKey: ['knowledge-profile-preview', selected?.id, previewLens],
    queryFn: () => previewKnowledgeProfile(selected!.id, previewLens!),
    enabled: Boolean(selected && previewLens),
    retry: false,
  });
  const previewSelection = previewQuery.data ?? selection;

  const saveMutation = useMutation({
    mutationFn: async () => {
      if (!selected || !draft) throw new Error('Choose a Context Profile to edit.');
      const lens = profileSelectionLens(selected, draft);
      return saveKnowledgeProfile(selected.id, {
        name: draft.name.trim(),
        description: draft.description.trim(),
        dimension_filters: lens.dimensions,
        source_rules: lens.sources,
        conflict_policy: lens.conflicts,
      });
    },
    onSuccess: profile => {
      void queryClient.invalidateQueries({ queryKey: ['knowledge-profiles'] });
      void queryClient.invalidateQueries({ queryKey: ['knowledge-workspace'] });
      onSaved(profile);
    },
  });
  const createMutation = useMutation({
    mutationFn: () =>
      createKnowledgeProfile({
        name: newName.trim(),
        slug: newName
          .trim()
          .toLowerCase()
          .replace(/[^a-z0-9]+/g, '-')
          .replace(/(^-|-$)/g, ''),
        description: newDescription.trim(),
      }),
    onSuccess: profile => {
      void queryClient.invalidateQueries({ queryKey: ['knowledge-profiles'] });
      setCreating(false);
      setNewName('');
      setNewDescription('');
      onSelect(profile.id);
    },
  });

  return (
    <div
      className={`knowledge-profile-layout ${creating ? 'is-creating' : selected ? 'is-editor' : 'is-list'}`}
    >
      <section className="knowledge-profile-list" aria-label="Context Profiles">
        <div className="knowledge-card-heading">
          <div>
            <h2 className="rb-type-title-sm">Context Profiles</h2>
            <p className="knowledge-muted">Each profile is a lens over the same knowledge layer</p>
          </div>
          {canManage ? (
            <Button label="New profile" size="sm" icon="plus" onClick={() => setCreating(true)} />
          ) : null}
        </div>
        <div className="knowledge-profile-cards">
          {profiles.map(profile => {
            const includedDimensions = Object.entries(profile.dimension_filters.include).flatMap(
              ([key, values]) => values.map(value => `${humanize(key)} · ${humanize(value)}`)
            );
            return (
              <article className="knowledge-profile-card" key={profile.id}>
                <div className="knowledge-profile-card-copy">
                  <div className="knowledge-profile-card-title">
                    <strong>{profile.name}</strong>
                    {profile.is_default ? <Pill label="Default" tone="accent" /> : null}
                    {profile.is_active ? (
                      <Pill label="Active" tone="success" />
                    ) : (
                      <Pill label="Inactive" tone="neutral" />
                    )}
                    <small>version {profile.contract_version}</small>
                  </div>
                  <div className="knowledge-chip-row" aria-label={`${profile.name} scope`}>
                    {(includedDimensions.length ? includedDimensions : ['Company-wide']).map(
                      dimension => (
                        <span className="knowledge-scope-chip" key={dimension}>
                          {dimension}
                        </span>
                      )
                    )}
                  </div>
                </div>
                <div className="knowledge-profile-card-metric">
                  <strong>{includedDimensions.length}</strong>{' '}
                  <span>scope rules</span>
                </div>
                <div className="knowledge-profile-card-metric">
                  <strong>{humanize(profile.profile_type)}</strong>{' '}
                  <span>profile type</span>
                </div>
                <Button
                  label={canManage ? 'Edit lens' : 'Open lens'}
                  size="sm"
                  variant="secondary"
                  icon="none"
                  onClick={() => onSelect(profile.id)}
                />
              </article>
            );
          })}
        </div>
        {!profiles.length ? (
          <EmptyState
            glyph="filter"
            title="Create your first lens"
            body="A Context Profile decides which part of what the company knows Binah can use for one offering or workflow."
          >
            {canManage ? (
              <Button label="Create first profile" icon="plus" onClick={() => setCreating(true)} />
            ) : null}
          </EmptyState>
        ) : null}
      </section>

      <section className="knowledge-profile-editor" aria-label="Context Profile editor">
        {creating ? (
          <div className="knowledge-editor-form">
            <div className="knowledge-detail-header">
              <div>
                <p className="knowledge-overline">New Context Profile</p>
                <h2 className="rb-type-title-sm">Create a reusable knowledge lens</h2>
              </div>
            </div>
            <label>
              <span>Profile name</span>
              <Input
                value={newName}
                onChange={event => setNewName(event.currentTarget.value)}
                placeholder="For example, Municipal roll-off"
              />
            </label>
            <label>
              <span>What this profile is for</span>
              <Textarea
                value={newDescription}
                onChange={event => setNewDescription(event.currentTarget.value)}
                placeholder="Describe the work and audience this profile should guide."
              />
            </label>
            {createMutation.isError ? (
              <Banner
                tone="danger"
                title="Profile was not created"
                message={errorMessage(createMutation.error)}
                dismissible={false}
              />
            ) : null}
            <div className="knowledge-actions">
              <Button
                label="Create profile"
                icon="plus"
                status={createMutation.isPending ? 'loading' : 'idle'}
                disabled={!newName.trim()}
                onClick={() => createMutation.mutate()}
              />
              <Button
                label="Cancel"
                variant="ghost"
                icon="none"
                onClick={() => setCreating(false)}
              />
            </div>
          </div>
        ) : selected && draft ? (
          <div className="knowledge-editor-form">
            <div className="knowledge-editor-bar">
              <Button
                label="Back to profiles"
                variant="ghost"
                icon="none"
                onClick={() => onSelect('')}
              />
              <span className="knowledge-editor-divider" aria-hidden="true" />
              <strong>{selected.name}</strong>
              <Pill label={`Version ${selected.contract_version}`} tone="neutral" />
              <span className="knowledge-editor-spacer" />
              {canManage ? (
                <>
                  <Button
                    label="Discard"
                    variant="secondary"
                    size="sm"
                    icon="none"
                    onClick={() => setDraft(profileDraft(selected))}
                  />
                  <Button
                    label={`Save as version ${selected.contract_version + 1}`}
                    size="sm"
                    icon="check"
                    status={saveMutation.isPending ? 'loading' : 'idle'}
                    onClick={() => saveMutation.mutate()}
                  />
                </>
              ) : null}
            </div>
            <div className="knowledge-editor-layout">
              <div className="knowledge-editor-fields">
                <div className="knowledge-detail-header">
                  <div>
                    <p className="knowledge-overline">What this lens includes</p>
                    <h2 className="rb-type-title-sm">Edit the lens, not the knowledge</h2>
                  </div>
                  <Pill label={selected.is_active ? 'Active' : 'Inactive'} tone="success" />
                </div>
                <p className="knowledge-form-intro">
                  This controls what Binah can see. It never copies or deletes anything from
                  Organizational Knowledge.
                </p>
                <label>
                  <span>Profile name</span>
                  <Input
                    value={draft.name}
                    disabled={!canManage}
                    onChange={event => setDraft({ ...draft, name: event.currentTarget.value })}
                  />
                </label>
                <label>
                  <span>Purpose</span>
                  <Textarea
                    value={draft.description}
                    disabled={!canManage}
                    onChange={event =>
                      setDraft({ ...draft, description: event.currentTarget.value })
                    }
                  />
                </label>
                <fieldset>
                  <legend>Scope dimensions</legend>
                  <p>Only claims matching every dimension below enter this profile.</p>
                  <div className="knowledge-dimension-list">
                    {draft.dimensions.map((row, index) => (
                      <div className="knowledge-dimension-row" key={index}>
                        <Input
                          aria-label={`Dimension ${index + 1} name`}
                          value={row.key}
                          disabled={!canManage}
                          placeholder="Dimension, such as offering"
                          onChange={event => {
                            const dimensions = [...draft.dimensions];
                            dimensions[index] = { ...row, key: event.currentTarget.value };
                            setDraft({ ...draft, dimensions });
                          }}
                        />
                        <Input
                          aria-label={`Dimension ${index + 1} values`}
                          value={row.values}
                          disabled={!canManage}
                          placeholder="Values, separated by commas"
                          onChange={event => {
                            const dimensions = [...draft.dimensions];
                            dimensions[index] = { ...row, values: event.currentTarget.value };
                            setDraft({ ...draft, dimensions });
                          }}
                        />
                        {canManage ? (
                          <Button
                            label="Remove dimension"
                            aria-label={`Remove ${row.key || `dimension ${index + 1}`}`}
                            variant="ghost"
                            icon="none"
                            onClick={() =>
                              setDraft({
                                ...draft,
                                dimensions: draft.dimensions.filter(
                                  (_, itemIndex) => itemIndex !== index
                                ),
                              })
                            }
                          />
                        ) : null}
                      </div>
                    ))}
                  </div>
                  {canManage ? (
                    <Button
                      label="Add dimension"
                      variant="secondary"
                      size="sm"
                      icon="plus"
                      onClick={() =>
                        setDraft({
                          ...draft,
                          dimensions: [...draft.dimensions, { key: '', values: '' }],
                        })
                      }
                    />
                  ) : null}
                  <Checkbox
                    label="Inherit company-wide knowledge"
                    description="Include knowledge that is not limited to one offering or market."
                    checked={draft.inheritUnscoped}
                    disabled={!canManage}
                    onChange={value => setDraft({ ...draft, inheritUnscoped: value })}
                  />
                </fieldset>
                <fieldset>
                  <legend>Source rules</legend>
                  <p>Search examples: “decision: pricing”, “source: gong”.</p>
                  <label>
                    <span>Eligible sources</span>
                    <Input
                      value={draft.eligible}
                      disabled={!canManage}
                      placeholder="Leave empty to allow every source"
                      onChange={event =>
                        setDraft({ ...draft, eligible: event.currentTarget.value })
                      }
                    />
                  </label>
                  <label>
                    <span>Required sources</span>
                    <Input
                      value={draft.required}
                      disabled={!canManage}
                      placeholder="Binah returns nothing if these are absent"
                      onChange={event =>
                        setDraft({ ...draft, required: event.currentTarget.value })
                      }
                    />
                  </label>
                  <label>
                    <span>Suppressed sources</span>
                    <Input
                      value={draft.suppressed}
                      disabled={!canManage}
                      placeholder="These sources can never enter this lens"
                      onChange={event =>
                        setDraft({ ...draft, suppressed: event.currentTarget.value })
                      }
                    />
                  </label>
                </fieldset>
                <label>
                  <span>When evidence conflicts</span>
                  <Select
                    value={draft.conflict}
                    disabled={!canManage}
                    options={[
                      {
                        label: 'Return the supported parts and name the conflict',
                        value: 'return_partial',
                      },
                      { label: 'Withhold the answer', value: 'deny' },
                      { label: 'Pause for a person to review', value: 'interrupt_for_review' },
                    ]}
                    onChange={value =>
                      setDraft({
                        ...draft,
                        conflict: value as ProfileDraft['conflict'],
                      })
                    }
                  />
                </label>
                {saveMutation.isError ? (
                  <Banner
                    tone="danger"
                    title="Profile version was not saved"
                    message={errorMessage(saveMutation.error)}
                    dismissible={false}
                  />
                ) : null}
                {saveMutation.isSuccess ? (
                  <p className="knowledge-inline-receipt" role="status">
                    Saved as version {saveMutation.data.contract_version}. New Binah runs use this
                    version; existing pinned runs keep their prior version.
                  </p>
                ) : null}
                {!canManage ? (
                  <Banner
                    tone="info"
                    title="You can inspect this lens"
                    message="Only organization admins can publish a new Context Profile version."
                    dismissible={false}
                  />
                ) : null}
              </div>
              <aside className="knowledge-lens-preview" aria-label="Live Context Profile preview">
                <div className="knowledge-card-heading">
                  <div>
                    <p className="knowledge-overline">Live preview</p>
                    <h2 className="rb-type-title-sm">What Binah can see</h2>
                  </div>
                  <Pill
                    label={
                      previewQuery.isFetching
                        ? 'Checking draft'
                        : previewQuery.isError
                          ? 'Preview not verified'
                          : 'Server verified'
                    }
                    tone={
                      previewQuery.isFetching
                        ? 'accent'
                        : previewQuery.isError
                          ? 'warning'
                          : 'success'
                    }
                  />
                </div>
                <div className="knowledge-preview-metrics">
                  <div>
                    <strong>{previewSelection.included_count}</strong>
                    <span>claims in view</span>
                  </div>
                  <div>
                    <strong>{previewSelection.excluded_count}</strong>
                    <span>kept outside</span>
                  </div>
                </div>
                {previewQuery.isError ? (
                  <Banner
                    tone="danger"
                    title="Draft lens is not valid"
                    message={errorMessage(previewQuery.error)}
                    dismissible={false}
                  />
                ) : null}
                {previewSelection.missing_required_sources?.length ? (
                  <Banner
                    tone="warn"
                    title="Required evidence is unavailable"
                    message={previewSelection.missing_required_sources.map(humanize).join(', ')}
                    dismissible={false}
                  />
                ) : null}
                <section className="knowledge-preview-card">
                  <p className="knowledge-overline">Scope composition</p>
                  <h3>
                    {draft.inheritUnscoped
                      ? 'Shared company knowledge + this lens'
                      : 'Only this lens'}
                  </h3>
                  <div className="knowledge-chip-row">
                    {draft.dimensions.flatMap(row =>
                      selectorList(row.values).map(value => (
                        <span className="knowledge-scope-chip" key={`${row.key}-${value}`}>
                          {humanize(row.key || 'Scope')} · {humanize(value)}
                        </span>
                      ))
                    )}
                  </div>
                </section>
                <section className="knowledge-preview-card">
                  <p className="knowledge-overline">Conflict behavior</p>
                  <h3>{humanize(draft.conflict)}</h3>
                  <p>Binah follows this rule when accepted evidence disagrees.</p>
                </section>
                <p className="knowledge-inline-receipt">
                  Recorded. Publishing saves a new version; existing runs keep version{' '}
                  {selected.contract_version}.
                </p>
              </aside>
            </div>
          </div>
        ) : null}
      </section>
    </div>
  );
}
