// Ported from frontend/design-source/claude-export/Input.dc.html.
import {
  forwardRef,
  useState,
  type CSSProperties,
  type FormEventHandler,
  type KeyboardEventHandler,
  type FocusEventHandler,
  type ChangeEventHandler,
  type HTMLInputTypeAttribute,
  type InputHTMLAttributes,
} from 'react';

export type InputProps = Omit<
  InputHTMLAttributes<HTMLInputElement>,
  'size' | 'value' | 'onInput' | 'onChange' | 'type'
> & {
  placeholder?: string;
  value?: string;
  icon?: 'none' | 'search';
  onInput?: FormEventHandler<HTMLInputElement>;
  onChange?: ChangeEventHandler<HTMLInputElement>;
  onFocus?: FocusEventHandler<HTMLInputElement>;
  onKeyDown?: KeyboardEventHandler<HTMLInputElement>;
  type?: HTMLInputTypeAttribute;
};

function SearchIcon() {
  return (
    <svg
      width="17"
      height="17"
      viewBox="0 0 24 24"
      fill="none"
      aria-hidden="true"
      style={{
        position: 'absolute',
        left: 'var(--rb-space-md)',
        top: '50%',
        transform: 'translateY(-50%)',
        color: 'var(--rb-muted)',
        pointerEvents: 'none',
      }}
    >
      <circle cx="11" cy="11" r="6.2" stroke="currentColor" strokeWidth="1.8" />
      <path d="M16 16l4 4" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" />
    </svg>
  );
}

export const Input = forwardRef<HTMLInputElement, InputProps>(function Input({
  placeholder,
  value = '',
  icon = 'none',
  onInput,
  onChange,
  onFocus,
  onKeyDown,
  type = 'text',
  disabled = false,
  'aria-label': ariaLabel,
  role,
  'aria-expanded': ariaExpanded,
  'aria-controls': ariaControls,
  'aria-autocomplete': ariaAutocomplete,
  className,
  style,
  ...nativeProps
}: InputProps, ref) {
  const controlled = onInput != null || onChange != null;
  const [internalValue, setInternalValue] = useState(value);
  const hasIcon = icon === 'search';
  const currentValue = controlled ? value : internalValue;
  // FormField injects aria-invalid when a field carries an error; the input
  // stays a native control and paints the invalid state itself. DESIGN.md §10
  // requires an invalid field to expose aria-invalid, so the styling binds to
  // that same attribute instead of a new prop.
  const invalid = nativeProps['aria-invalid'] === true || nativeProps['aria-invalid'] === 'true';

  const inputStyle: CSSProperties = {
    width: '100%',
    height: 38,
    padding: hasIcon
      ? '0 var(--rb-space-lg) 0 var(--rb-space-2xl)'
      : '0 var(--rb-space-lg)',
    border: '1px solid var(--rb-border)',
    borderRadius: 'var(--rb-radius-field)',
    background: 'var(--rb-source-f8faf9)',
    fontFamily: 'inherit',
    fontSize: 'var(--rb-text-sm)',
    lineHeight: 'var(--rb-leading-sm)',
    color: 'var(--rb-text)',
    outline: 'none',
    ...(invalid ? { borderColor: 'var(--rb-danger)' } : {}),
  };

  return (
    <div style={{ position: 'relative', width: '100%' }}>
      {hasIcon ? <SearchIcon /> : null}
      <input
        {...nativeProps}
        ref={ref}
        type={type}
        disabled={disabled}
        aria-label={ariaLabel}
        value={currentValue}
        onInput={
          controlled ? onInput : event => setInternalValue((event.target as HTMLInputElement).value)
        }
        onChange={onChange}
        onFocus={onFocus}
        onKeyDown={onKeyDown}
        role={role}
        aria-expanded={ariaExpanded}
        aria-controls={ariaControls}
        aria-autocomplete={ariaAutocomplete}
        placeholder={placeholder}
        className={['rb-field rb-focus-ring', className].filter(Boolean).join(' ')}
        style={{ ...inputStyle, ...style }}
      />
    </div>
  );
});
