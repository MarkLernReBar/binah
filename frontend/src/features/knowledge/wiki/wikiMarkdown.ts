/**
 * Minimal markdown reader for `wiki_article` bodies plus `[[wiki link]]`
 * extraction. Pure and dependency-free: the wiki renders React elements only,
 * never raw HTML. Supported: #/##/### headings, paragraphs, `-`/`*` and `1.`
 * lists, `>` quotes, `**bold**`, `*em*`, `` `code` ``, and `[[Target]]` links.
 * Everything else renders as literal text — honest, never silently dropped.
 */

export type WikiInline =
  | { type: 'text'; value: string }
  | { type: 'code'; value: string }
  | { type: 'strong'; value: string }
  | { type: 'emphasis'; value: string }
  | { type: 'wikiLink'; alias: string };

export type WikiBlock =
  | { type: 'heading'; level: 1 | 2 | 3; inlines: WikiInline[] }
  | { type: 'paragraph'; inlines: WikiInline[] }
  | { type: 'quote'; inlines: WikiInline[] }
  | { type: 'list'; ordered: boolean; items: WikiInline[][] };

const INLINE_PATTERN = /(`[^`]+`)|(\*\*[^*]+\*\*)|(\*[^*]+\*)|(\[\[[^[\]]+\]\])/;
const TRUNCATED_ELLIPSIS = /(?:…|\.\.\.)\s*$/;

function stripTruncatedWikiLink(text: string): string {
  return text.replace(
    /([ \t]*)\[\[([^[\]]*?)\]?(…|\.\.\.)(\s*)$/,
    (_match, leadSpace: string, body: string, ellipsis: string, trail: string) => {
      const pipe = body.indexOf('|');
      const display =
        pipe >= 0
          ? body.slice(pipe + 1).trim() || body.slice(0, pipe).trim()
          : body.trim();
      return display ? `${leadSpace}${display}${ellipsis}${trail}` : `${ellipsis}${trail}`;
    }
  );
}

function cleanTruncatedTail(rest: string): string {
  if (!TRUNCATED_ELLIPSIS.test(rest)) return rest;
  const withoutEmptyBold = rest.replace(/[ \t]*\*\*[ \t]*(…|\.\.\.)(\s*)$/, '$1$2');
  const withoutBold = withoutEmptyBold.replace(/\*\*([^*]*?)(…|\.\.\.)(\s*)$/, '$1$2$3');
  return stripTruncatedWikiLink(withoutBold);
}

export function parseWikiInlines(line: string): WikiInline[] {
  const truncated = TRUNCATED_ELLIPSIS.test(line);
  const out: WikiInline[] = [];
  let rest = line;
  while (rest.length > 0) {
    const match = INLINE_PATTERN.exec(rest);
    if (!match || match.index === undefined) {
      out.push({ type: 'text', value: truncated ? cleanTruncatedTail(rest) : rest });
      break;
    }
    if (match.index > 0) {
      out.push({ type: 'text', value: rest.slice(0, match.index) });
    }
    const token = match[0];
    if (token.startsWith('`')) {
      out.push({ type: 'code', value: token.slice(1, -1) });
    } else if (token.startsWith('**')) {
      out.push({ type: 'strong', value: token.slice(2, -2) });
    } else if (token.startsWith('*')) {
      out.push({ type: 'emphasis', value: token.slice(1, -1) });
    } else {
      out.push({ type: 'wikiLink', alias: token.slice(2, -2).trim() });
    }
    rest = rest.slice(match.index + token.length);
  }
  const cleaned = truncated
    ? out.map(inline =>
        inline.type === 'text' ? { type: 'text' as const, value: inline.value.replace(/\*\*/g, '') } : inline
      )
    : out;
  return cleaned.filter(inline => !(inline.type === 'text' && inline.value.length === 0));
}

export function parseWikiMarkdown(body: string): WikiBlock[] {
  const blocks: WikiBlock[] = [];
  const lines = body.replaceAll('\r\n', '\n').split('\n');
  let paragraph: string[] = [];
  let quote: string[] = [];
  let list: { ordered: boolean; items: WikiInline[][] } | null = null;

  function flushParagraph() {
    if (paragraph.length === 0) return;
    blocks.push({ type: 'paragraph', inlines: parseWikiInlines(paragraph.join(' ')) });
    paragraph = [];
  }
  function flushQuote() {
    if (quote.length === 0) return;
    blocks.push({ type: 'quote', inlines: parseWikiInlines(quote.join(' ')) });
    quote = [];
  }
  function flushList() {
    if (!list) return;
    blocks.push({ type: 'list', ordered: list.ordered, items: list.items });
    list = null;
  }
  function flushAll() {
    flushParagraph();
    flushQuote();
    flushList();
  }

  for (const line of lines) {
    const trimmed = line.trim();
    if (trimmed.length === 0) {
      flushAll();
      continue;
    }
    const heading = /^(#{1,3})\s+(.*)$/.exec(trimmed);
    if (heading) {
      flushAll();
      blocks.push({
        type: 'heading',
        level: heading[1].length as 1 | 2 | 3,
        inlines: parseWikiInlines(heading[2]),
      });
      continue;
    }
    const quoteLine = /^>\s?(.*)$/.exec(trimmed);
    if (quoteLine) {
      flushParagraph();
      flushList();
      quote.push(quoteLine[1]);
      continue;
    }
    const unordered = /^[-*]\s+(.*)$/.exec(trimmed);
    const ordered = /^\d+[.)]\s+(.*)$/.exec(trimmed);
    if (unordered || ordered) {
      flushParagraph();
      flushQuote();
      const isOrdered = Boolean(ordered);
      if (!list || list.ordered !== isOrdered) {
        flushList();
        list = { ordered: isOrdered, items: [] };
      }
      list.items.push(parseWikiInlines((unordered ?? ordered)![1]));
      continue;
    }
    flushQuote();
    flushList();
    paragraph.push(trimmed);
  }
  flushAll();
  return blocks;
}

/** Every `[[alias]]` in source order, aliases trimmed; duplicates kept. */
export function extractWikiAliases(body: string): string[] {
  const aliases: string[] = [];
  for (const match of body.matchAll(/\[\[([^[\]]+)\]\]/g)) {
    const alias = match[1].trim();
    if (alias.length > 0) aliases.push(alias);
  }
  return aliases;
}