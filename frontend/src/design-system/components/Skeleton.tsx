// Ported from frontend/design-source/claude-export/Skeleton.dc.html.

export type SkeletonProps = {
  variant?: 'block' | 'text' | 'circle';
  width?: number;
  height?: number;
  radius?: number;
};

export function Skeleton({ variant = 'block', width, height, radius = 12 }: SkeletonProps) {
  const resolvedWidth = width != null ? `${width}px` : variant === 'circle' ? '40px' : '100%';
  const resolvedHeight =
    height != null
      ? `${height}px`
      : variant === 'text'
        ? '12px'
        : variant === 'circle'
          ? '40px'
          : '64px';
  const resolvedRadius = variant === 'circle' ? '50%' : variant === 'text' ? '5px' : `${radius}px`;

  return (
    <div
      data-testid="skeleton"
      className="rb-skeleton"
      aria-hidden="true"
      style={{
        width: resolvedWidth,
        height: resolvedHeight,
        borderRadius: resolvedRadius,
        background: 'var(--rb-source-dde5e2)',
        flexShrink: 0,
      }}
    />
  );
}
