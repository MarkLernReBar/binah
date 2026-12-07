// Source: frontend/design-source/claude-export/Icon.dc.html
import { createElement } from 'react';
import type { CSSProperties, SVGProps } from 'react';

type GlyphSpec = {
  fill?: boolean;
  e: Array<[keyof React.JSX.IntrinsicElements, SVGProps<SVGElement>]>;
};

const sourceGlyphs = {
  sparkle: {
    fill: true,
    e: [['path', { d: 'M12 3l1.6 5.2L19 10l-5.4 1.8L12 17l-1.6-5.2L5 10l5.4-1.8L12 3z' }]],
  },
  search: {
    e: [
      ['circle', { cx: 11, cy: 11, r: 6.2 }],
      ['path', { d: 'M20 20l-4-4' }],
    ],
  },
  bell: {
    e: [
      ['path', { d: 'M6 9a6 6 0 1112 0c0 4 1.4 5.5 2 6.2H4c.6-.7 2-2.2 2-6.2z' }],
      ['path', { d: 'M10 19a2 2 0 004 0' }],
    ],
  },
  mail: {
    e: [
      ['rect', { x: 3.5, y: 5.5, width: 17, height: 13, rx: 2.5 }],
      ['path', { d: 'M4.5 7.5l7.5 5 7.5-5' }],
    ],
  },
  phone: {
    e: [
      [
        'path',
        {
          d: 'M6 4h3l1.6 4-2 1.4a11 11 0 005 5l1.4-2 4 1.6V18a2 2 0 01-2 2A14 14 0 014 6a2 2 0 012-2z',
        },
      ],
    ],
  },
  linkedin: {
    e: [
      ['rect', { x: 4, y: 4, width: 16, height: 16, rx: 3.5 }],
      ['path', { d: 'M8 10.5V16M8 7.4v.01M11.6 16v-3.2a1.9 1.9 0 013.8 0V16' }],
    ],
  },
  shield: {
    e: [['path', { d: 'M12 3.5l7 2.5v5.5c0 4.4-3 7.4-7 8.5-4-1.1-7-4.1-7-8.5V6l7-2.5z' }]],
  },
  bolt: { e: [['path', { d: 'M13 3L5 13h5l-1 8 8-10h-5l1-8z' }]] },
  chart: { e: [['path', { d: 'M5 19V5M5 19h14M9 15l3-4 3 2 3-5' }]] },
  userPlus: {
    e: [
      ['circle', { cx: 9, cy: 8, r: 3.5 }],
      ['path', { d: 'M3 20a6 6 0 0112 0M18.5 8v6M15.5 11h6' }],
    ],
  },
  lock: {
    e: [
      ['rect', { x: 5, y: 11, width: 14, height: 9, rx: 2 }],
      ['path', { d: 'M8 11V8a4 4 0 018 0v3' }],
    ],
  },
  arrowUpRight: {
    e: [['path', { d: 'M7 17L17 7M9 7h8v8' }]],
  },
  info: {
    e: [
      ['circle', { cx: 12, cy: 12, r: 9 }],
      ['path', { d: 'M12 11v5M12 8h.01' }],
    ],
  },
  users: {
    e: [
      ['circle', { cx: 9, cy: 9, r: 3 }],
      ['path', { d: 'M3.5 19a5.5 5.5 0 0111 0M16 6.5a3 3 0 010 5.8M19.5 19a5.5 5.5 0 00-3-4.9' }],
    ],
  },
  gear: {
    e: [
      ['circle', { cx: 12, cy: 12, r: 3 }],
      [
        'path',
        {
          d: 'M12 3v2.5M12 18.5V21M21 12h-2.5M5.5 12H3M18.4 5.6l-1.8 1.8M7.4 16.6l-1.8 1.8M18.4 18.4l-1.8-1.8M7.4 7.4L5.6 5.6',
        },
      ],
    ],
  },
  check: { e: [['path', { d: 'M5 13l4 4 10-12' }]] },
  x: { e: [['path', { d: 'M6 6l12 12M18 6L6 18' }]] },
  'chevron-down': { e: [['path', { d: 'M6 9l6 6 6-6' }]] },
  'chevron-right': { e: [['path', { d: 'M9 6l6 6-6 6' }]] },
  'arrow-up': { e: [['path', { d: 'M12 19V5M6 11l6-6 6 6' }]] },
  'arrow-down': { e: [['path', { d: 'M12 5v14M6 13l6 6 6-6' }]] },
  'arrow-right': { e: [['path', { d: 'M5 12h14M13 6l6 6-6 6' }]] },
  plus: { e: [['path', { d: 'M12 5v14M5 12h14' }]] },
  alert: {
    e: [
      ['path', { d: 'M12 3.5l8.5 15H3.5L12 3.5z' }],
      ['path', { d: 'M12 9.5v4M12 16.5v.01' }],
    ],
  },
  calendar: {
    e: [
      ['rect', { x: 4, y: 5.5, width: 16, height: 14, rx: 2.5 }],
      ['path', { d: 'M4 9.5h16M8 3.5v4M16 3.5v4' }],
    ],
  },
  filter: { e: [['path', { d: 'M4 6h16l-6 7v5l-4 2v-7L4 6z' }]] },
  target: {
    e: [
      ['circle', { cx: 12, cy: 12, r: 7 }],
      ['circle', { cx: 12, cy: 12, r: 3 }],
    ],
  },
  inbox: { e: [['path', { d: 'M4 13l2.5-7h11L20 13M4 13v5h16v-5M4 13h5l1 2h4l1-2h5' }]] },
  beaker: { e: [['path', { d: 'M9 3v5l-4.5 9a2 2 0 002 3h11a2 2 0 002-3L15 8V3M8 3h8' }]] },
  clock: {
    e: [
      ['circle', { cx: 12, cy: 12, r: 7.5 }],
      ['path', { d: 'M12 8v4.5l3 2' }],
    ],
  },
  refresh: {
    e: [
      ['path', { d: 'M20 6v5h-5' }],
      ['path', { d: 'M4 18v-5h5' }],
      ['path', { d: 'M18.5 10A7 7 0 006.2 6.2L4 8.5' }],
      ['path', { d: 'M5.5 14a7 7 0 0012.3 3.8L20 15.5' }],
    ],
  },
  home: { e: [['path', { d: 'M4 11l8-6.5 8 6.5M6 9.5V19h12V9.5' }]] },
  layers: { e: [['path', { d: 'M12 4l8 4-8 4-8-4 8-4zM4 12l8 4 8-4M4 16l8 4 8-4' }]] },
  sequences: {
    e: [
      ['circle', { cx: 7, cy: 7, r: 2.5 }],
      ['circle', { cx: 17, cy: 7, r: 2.5 }],
      ['circle', { cx: 12, cy: 17, r: 2.5 }],
      ['path', { d: 'M9.2 7h5.6M8.6 9.1l2.4 6.4M15.4 9.1l-2.4 6.4' }],
    ],
  },
  approvals: {
    e: [
      ['path', { d: 'M12 3.5l7 2.5v5.5c0 4.4-3 7.4-7 8.5-4-1.1-7-4.1-7-8.5V6l7-2.5z' }],
      ['path', { d: 'M9 12l2.2 2.2L15.5 10' }],
    ],
  },
  integrations: {
    e: [
      ['circle', { cx: 12, cy: 5.5, r: 2.2 }],
      ['circle', { cx: 6, cy: 18, r: 2.2 }],
      ['circle', { cx: 18, cy: 18, r: 2.2 }],
      ['path', { d: 'M12 7.7v3.5M9.4 14.6L7.7 16.2M14.6 14.6l1.7 1.6' }],
    ],
  },
  dots: {
    fill: true,
    e: [
      ['circle', { cx: 6, cy: 12, r: 1.5 }],
      ['circle', { cx: 12, cy: 12, r: 1.5 }],
      ['circle', { cx: 18, cy: 12, r: 1.5 }],
    ],
  },
  // DSD-019. Ported verbatim from the design source, which draws this pencil as
  // an inline SVG at three call sites rather than exposing it through the Icon
  // enum: "Edit step" at Command Center.dc.html:746, Design System.dc.html:820,
  // and ApprovalDetail.dc.html:36. Only its ABSENCE FROM THE ENUM is the
  // deviation; the artwork is the source's own. An earlier draft of this entry
  // invented a different pencil and claimed the source had none, which was false.
  // The source draws it at stroke-width 1.7; DcIcon's default is 1.8, close
  // enough that the two render indistinguishably and far better than a second
  // pencil in the system.
  pencil: {
    e: [['path', { d: 'M5 19h14M14 5l4 4-9 9H5v-4l9-9z' }]],
  },
  // Not in the design source's Icon enum. The Brief phase's per-section comment
  // control sits beside the pencil, so it is drawn in the pencil's stroke language
  // (1.8 stroke, rounded joins, 24-unit grid) as a speech bubble.
  comment: {
    e: [
      [
        'path',
        {
          d: 'M5 5.5h14a1.5 1.5 0 011.5 1.5v8a1.5 1.5 0 01-1.5 1.5h-8.5l-4.5 3.5v-3.5H5A1.5 1.5 0 013.5 15V7A1.5 1.5 0 015 5.5z',
        },
      ],
    ],
  },
  // Not in the design source's Icon enum. Video shipped with the sequences
  // glyph and Company Brain with the research magnifier, so two primary nav
  // items were indistinguishable from their neighbours. Both glyphs follow the
  // source's stroke language (1.8 stroke, rounded joins, 24-unit grid).
  video: {
    e: [
      ['rect', { x: 3.5, y: 6.5, width: 12, height: 11, rx: 2.5 }],
      ['path', { d: 'M15.5 10.2l5-2.7v9l-5-2.7' }],
    ],
  },
  brain: {
    e: [
      [
        'path',
        {
          d: 'M9.5 4.5A2.8 2.8 0 006.7 7.3 2.8 2.8 0 005 10a2.8 2.8 0 00.6 4.4A3 3 0 008.5 19h1a2.5 2.5 0 002.5-2.5V7a2.5 2.5 0 00-2.5-2.5z',
        },
      ],
      [
        'path',
        {
          d: 'M14.5 4.5a2.8 2.8 0 012.8 2.8A2.8 2.8 0 0119 10a2.8 2.8 0 01-.6 4.4A3 3 0 0115.5 19h-1a2.5 2.5 0 01-2.5-2.5V7a2.5 2.5 0 012.5-2.5z',
        },
      ],
      ['path', { d: 'M12 7v9.5M8.5 10.5h1.5M14 13.5h1.5' }],
    ],
  },
  // Ported verbatim per the DSD-019 precedent, which governs glyphs the design
  // source draws as inline SVGs instead of exposing through the Icon enum: the
  // VoiceCloneCard "Record a sample" button in the Video Outreach design source
  // (design-video-outreach.jsx lines 167-170). Only its ABSENCE FROM THE ENUM
  // is the deviation; the artwork is the source's own — the capsule rect keeps
  // rx 3 and the cradle path keeps its exact arc — and the source draws it at
  // stroke-width 1.8, which is DcIcon's default, so nothing needed reconciling.
  mic: {
    e: [
      ['rect', { x: 9, y: 3, width: 6, height: 11, rx: 3 }],
      ['path', { d: 'M5.5 11.5a6.5 6.5 0 0013 0M12 18v3' }],
    ],
  },
  // Ported verbatim per the DSD-019 precedent, the same one `mic` above cites:
  // the sender-policy handoff draws this mic-off glyph as an inline SVG at
  // design_handoff_sender_policy/Sequence Sender Policy.dc.html:76 (the picker
  // trigger's trailing icon) and at :104/:163 (the "No voice" row label), so
  // only its ABSENCE FROM THE ENUM is the deviation. The artwork is the source's
  // own; the source varies the stroke-width (1.75 on the trigger, 2 on the
  // label) and DcIcon draws every glyph at its default 1.8, as it does for the
  // sibling `mic`, so nothing needed reconciling.
  'mic-off': {
    e: [
      ['line', { x1: 2, y1: 2, x2: 22, y2: 22 }],
      ['path', { d: 'M18.89 13.23A7.12 7.12 0 0 0 19 12v-2' }],
      ['path', { d: 'M5 10v2a7 7 0 0 0 12 5' }],
      ['path', { d: 'M15 9.34V5a3 3 0 0 0-5.68-1.33' }],
      ['path', { d: 'M9 9v3a3 3 0 0 0 5.12 2.12' }],
      ['line', { x1: 12, y1: 19, x2: 12, y2: 22 }],
    ],
  },
  // DDR-007 (proposed), provenance DSD-028. Not in the design source's Icon enum.
  // The design source aliased `file` and `doc` to the mail envelope, so Attach and
  // every document row showed an envelope. `file` is a real document, `paperclip`
  // marks Attach, `stop` is the filled square of Stop response, and `copy` is two
  // stacked pages. All four follow the source's stroke language (24-unit grid, the
  // default 1.8 stroke, round caps and joins, the 2.5 corner radius of mail and
  // calendar); `stop` uses the source's filled-glyph behavior, like `sparkle`.
  file: {
    e: [
      [
        'path',
        {
          d: 'M13.5 3.5H8A2.5 2.5 0 005.5 6v12A2.5 2.5 0 008 20.5h8a2.5 2.5 0 002.5-2.5V8.5l-5-5z',
        },
      ],
      ['path', { d: 'M13.5 3.5v5h5' }],
      ['path', { d: 'M9 13h6M9 16.5h4' }],
    ],
  },
  paperclip: {
    e: [
      [
        'path',
        {
          d: 'M17.25 8.5v6.75a5.25 5.25 0 01-10.5 0V7a3.5 3.5 0 017 0v8.25a1.75 1.75 0 01-3.5 0V8.5',
        },
      ],
    ],
  },
  stop: {
    fill: true,
    e: [['rect', { x: 7, y: 7, width: 10, height: 10, rx: 2 }]],
  },
  copy: {
    e: [
      ['rect', { x: 8.5, y: 8.5, width: 12, height: 12, rx: 2.5 }],
      [
        'path',
        { d: 'M15.5 8.5V6A2.5 2.5 0 0013 3.5H6A2.5 2.5 0 003.5 6v7A2.5 2.5 0 006 15.5h2.5' },
      ],
    ],
  },
  // DDR-011 (proposed), provenance DSD-031. Not in the design source's Icon enum.
  // The Results redesign puts a glyph on every stat card, copied from the old
  // Sequence Analytics page: viewed (eye), clicked (cursor), played (play),
  // generated video (film), completed or delivered (check-circle), rates and
  // growth (trending-up) and sent (paper-plane). All seven follow the source's
  // stroke language (24-unit grid, the default 1.8 stroke, round caps and joins,
  // the 2.5 corner radius of mail and calendar) and take kebab-case names, like
  // chevron-down and mic-off.
  eye: {
    e: [
      ['path', { d: 'M2.5 12S6 5.5 12 5.5 21.5 12 21.5 12 18 18.5 12 18.5 2.5 12 2.5 12z' }],
      ['circle', { cx: 12, cy: 12, r: 3 }],
    ],
  },
  cursor: {
    e: [
      ['path', { d: 'M5 4l14 5.5-6 2-2 6L5 4z' }],
      ['path', { d: 'M13 13l5.5 5.5' }],
    ],
  },
  play: {
    e: [['path', { d: 'M8 5.5v13l10.5-6.5L8 5.5z' }]],
  },
  film: {
    e: [
      ['rect', { x: 3.5, y: 4.5, width: 17, height: 15, rx: 2.5 }],
      ['path', { d: 'M8 4.5v15M16 4.5v15M3.5 9.5H8M3.5 14.5H8M16 9.5h4.5M16 14.5h4.5' }],
    ],
  },
  'check-circle': {
    e: [
      ['circle', { cx: 12, cy: 12, r: 9 }],
      ['path', { d: 'M8.5 12.5l2.5 2.5 4.5-5' }],
    ],
  },
  'trending-up': {
    e: [['path', { d: 'M3.5 17l6-6 4 4 7-7.5M15 7.5h5.5V13' }]],
  },
  'paper-plane': {
    e: [
      ['path', { d: 'M20.5 3.5l-17 7 7 3 3 7 7-17z' }],
      ['path', { d: 'M10.5 13.5l10-10' }],
    ],
  },
  // DSD-038: Aria response feedback controls (thumbs-up / thumbs-down).
  'thumbs-up': {
    e: [
      ['path', { d: 'M7 10.5v9.5H4.5a1 1 0 01-1-1v-7.5a1 1 0 011-1H7z' }],
      [
        'path',
        {
          d: 'M7 10.5l3.2-6.1a1.5 1.5 0 012.8.7V9h5.3a1.7 1.7 0 011.65 2.08l-1.2 5.4A2 2 0 0116.8 18H9.2A2.2 2.2 0 017 15.8V10.5z',
        },
      ],
    ],
  },
  'thumbs-down': {
    e: [
      ['path', { d: 'M7 13.5V4H4.5a1 1 0 00-1 1v7.5a1 1 0 001 1H7z' }],
      [
        'path',
        {
          d: 'M7 13.5l3.2 6.1a1.5 1.5 0 002.8-.7V15h5.3a1.7 1.7 0 001.65-2.08l-1.2-5.4A2 2 0 0016.8 6H9.2A2.2 2.2 0 007 8.2v5.3z',
        },
      ],
    ],
  },
} satisfies Record<string, GlyphSpec>;

const aliases = {
  activity: 'chart',
  analytics: 'chart',
  arrow: 'chevron-right',
  capacitor: 'bolt',
  chevronDown: 'chevron-down',
  chevronRight: 'chevron-right',
  close: 'x',
  database: 'inbox',
  doc: 'file',
  edit: 'pencil',
  history: 'clock',
  lanes: 'layers',
  list: 'layers',
  message: 'mail',
  minus: 'dots',
  more: 'dots',
  operations: 'alert',
  research: 'search',
  send: 'arrow-up',
  settings: 'gear',
  shieldCheck: 'shield',
  sliders: 'filter',
  sparkles: 'sparkle',
  supply: 'inbox',
  user: 'users',
} satisfies Record<string, keyof typeof sourceGlyphs>;

export type SourceGlyphName = keyof typeof sourceGlyphs;
export type DcIconName = SourceGlyphName | keyof typeof aliases;

export function DcIcon({
  name,
  size = 18,
  color = 'currentColor',
  stroke = 1.8,
  style,
  title,
}: {
  name: DcIconName;
  size?: number;
  color?: string;
  stroke?: number;
  style?: CSSProperties;
  title?: string;
}) {
  const glyphName =
    (aliases as Partial<Record<DcIconName, SourceGlyphName>>)[name] || (name as SourceGlyphName);
  const def: GlyphSpec = sourceGlyphs[glyphName] || sourceGlyphs.sparkle;

  return (
    <svg
      aria-hidden={title ? undefined : true}
      role={title ? 'img' : undefined}
      width={size}
      height={size}
      viewBox="0 0 24 24"
      fill="none"
      style={{ color, display: 'block', flexShrink: 0, ...style }}
    >
      {title ? <title>{title}</title> : null}
      {def.e.map((spec, i) => {
        const [Tag, attrs] = spec;
        const styleProps = def.fill
          ? { fill: 'currentColor' }
          : {
              fill: 'none',
              stroke: 'currentColor',
              strokeWidth: stroke,
              strokeLinecap: 'round' as const,
              strokeLinejoin: 'round' as const,
            };

        return createElement(Tag, { key: i, ...attrs, ...styleProps });
      })}
    </svg>
  );
}
