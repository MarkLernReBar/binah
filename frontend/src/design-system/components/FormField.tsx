// Ported from frontend/design-source/claude-export/FormField.dc.html.
import { cloneElement, isValidElement, useId, type ReactElement, type ReactNode } from 'react';

export type FormFieldProps = {
  label?: string;
  helper?: string;
  error?: string;
  required?: boolean;
  children?: ReactNode;
  controlId?: string;
};

type FieldControlProps = {
  id?: string;
  required?: boolean;
  'aria-describedby'?: string;
  'aria-invalid'?: boolean;
};

export function FormField({
  label = 'Sequence name',
  helper = 'Shown to your team in the Sequences list.',
  error = '',
  required = false,
  children,
  controlId,
}: FormFieldProps) {
  const message = error || helper;
  const generatedId = useId();
  const child = isValidElement(children) ? (children as ReactElement<FieldControlProps>) : null;
  const resolvedControlId = controlId || child?.props.id || `rb-field-${generatedId}`;
  const messageId = message ? `${resolvedControlId}-message` : undefined;
  const describedBy =
    [child?.props['aria-describedby'], messageId].filter(Boolean).join(' ') || undefined;
  const control = child
    ? cloneElement(child, {
        id: resolvedControlId,
        required: required || child.props.required,
        'aria-describedby': describedBy,
        'aria-invalid': error ? true : child.props['aria-invalid'],
      })
    : children;

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 'var(--rb-space-sm)' }}>
      {label ? (
        <label
          htmlFor={resolvedControlId}
          style={{
            fontSize: 'var(--rb-text-sm)',
            lineHeight: 'var(--rb-leading-sm)',
            fontWeight: 600,
            color: 'var(--rb-text-body)',
            letterSpacing: '.01em',
          }}
        >
          {label}
          {required ? (
            <span
              aria-hidden="true"
              style={{ color: 'var(--rb-danger)', marginLeft: 'var(--rb-space-2xs)' }}
            >
              *
            </span>
          ) : null}
        </label>
      ) : null}
      <div>{control}</div>
      {message ? (
        <div
          id={messageId}
          role={error ? 'alert' : undefined}
          style={{
            fontSize: 'var(--rb-text-xs)',
            color: error ? 'var(--rb-danger)' : 'var(--rb-muted)',
            lineHeight: 'var(--rb-leading-xs)',
          }}
        >
          {message}
        </div>
      ) : null}
    </div>
  );
}
