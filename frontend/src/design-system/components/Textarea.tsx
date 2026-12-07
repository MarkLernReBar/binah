// Ported from frontend/design-source/claude-export/Textarea.dc.html.
import {
  useState,
  type ChangeEventHandler,
  type CSSProperties,
  type TextareaHTMLAttributes,
} from 'react';

export type TextareaProps = Omit<
  TextareaHTMLAttributes<HTMLTextAreaElement>,
  'value' | 'onChange' | 'children'
> & {
  placeholder?: string;
  value?: string;
  rows?: number;
  onChange?: ChangeEventHandler<HTMLTextAreaElement>;
  disabled?: boolean;
};

export function Textarea({
  placeholder = 'Add context, such as tone, important details or links…',
  value = '',
  rows = 4,
  onChange,
  disabled = false,
  'aria-label': ariaLabel,
  className,
  style,
  ...nativeProps
}: TextareaProps) {
  const [currentValue, setCurrentValue] = useState(value);
  const controlled = onChange != null;

  const textareaStyle: CSSProperties = {
    width: '100%',
    padding: 'var(--rb-space-md)',
    border: '1px solid var(--rb-border)',
    borderRadius: 'var(--rb-radius-field)',
    background: 'var(--rb-surface)',
    fontFamily: 'inherit',
    fontSize: 'var(--rb-text-sm)',
    color: 'var(--rb-text)',
    lineHeight: 'var(--rb-leading-sm)',
    resize: 'vertical',
    outline: 'none',
    boxSizing: 'border-box',
    transition: 'border-color var(--rb-motion-control) var(--rb-motion-ease), box-shadow var(--rb-motion-control) var(--rb-motion-ease)',
  };

  return (
    <textarea
      {...nativeProps}
      rows={rows}
      placeholder={placeholder}
      value={controlled ? value : currentValue}
      disabled={disabled}
      aria-label={ariaLabel}
      className={['rb-field rb-focus-ring rb-motion-feedback', className].filter(Boolean).join(' ')}
      onChange={onChange ?? (event => setCurrentValue(event.target.value))}
      style={{ ...textareaStyle, ...style }}
    />
  );
}
