import { Button, DcIcon } from '@/design-system';
import type { KnowledgeEvidence } from '@/data/organizationKnowledge';
import { useDisplayTimeZone } from '@/lib/time/useDisplayTimeZone';
import { shortDate } from './knowledgeFormat';

export function evidenceCitationLabel(item: KnowledgeEvidence): string {
  if (item.open_label) return item.open_label;
  if (item.source_type === 'interaction_record_evidence') return 'Recorded interaction';
  if (item.source_type === 'aria_action_outcome_evidence') return 'Recorded action outcome';
  return 'Authorized evidence';
}

export function EvidenceList({ evidence }: { evidence: KnowledgeEvidence[] }) {
  const zone = useDisplayTimeZone();
  return (
    <div className="knowledge-evidence-list">
      {evidence.map((item, index) => (
        <div className="knowledge-evidence-row" key={item.evidence_id ?? item.id ?? index}>
          <span className="knowledge-source-icon" aria-hidden="true">
            <DcIcon name="doc" size={16} />
          </span>
          <div>
            <strong>{evidenceCitationLabel(item)}</strong>
            {item.excerpt ? (
              <blockquote>
                {item.excerpt.speaker ? `${item.excerpt.speaker}: ` : ''}
                {item.excerpt.text}
              </blockquote>
            ) : null}
          </div>
          <span>{shortDate(item.observed_at, zone)}</span>
          {item.open_href && item.open_label ? (
            <Button
              label={item.open_label}
              variant="ghost"
              size="sm"
              icon="arrow"
              onClick={() => window.location.assign(item.open_href!)}
            />
          ) : null}
        </div>
      ))}
    </div>
  );
}
