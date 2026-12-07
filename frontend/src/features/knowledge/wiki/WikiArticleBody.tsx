import { historicalRevision, readerHref, type PageDestination } from './companyBrainReaderState';
import type { Link } from './wikiCatalogContracts';
import { parseWikiInlines, parseWikiMarkdown, type WikiInline } from './wikiMarkdown';

function InlineSpan({
  inlines,
  links,
  onOpenSubject,
}: {
  inlines: WikiInline[];
  links: Link[];
  onOpenSubject: (destination: PageDestination) => void;
}) {
  return (
    <>
      {inlines.map((inline, position) => {
        switch (inline.type) {
          case 'text':
            return <span key={position}>{inline.value}</span>;
          case 'code':
            return (
              <code key={position} className="wiki-md-code">
                {inline.value}
              </code>
            );
          case 'strong':
            return (
              <strong key={position}>
                {inline.value.includes('[[') || inline.value.includes('`') ? (
                  <InlineSpan
                    inlines={parseWikiInlines(inline.value)}
                    links={links}
                    onOpenSubject={onOpenSubject}
                  />
                ) : (
                  inline.value
                )}
              </strong>
            );
          case 'emphasis':
            return (
              <em key={position}>
                {inline.value.includes('[[') || inline.value.includes('`') ? (
                  <InlineSpan
                    inlines={parseWikiInlines(inline.value)}
                    links={links}
                    onOpenSubject={onOpenSubject}
                  />
                ) : (
                  inline.value
                )}
              </em>
            );
          case 'wikiLink': {
            const pipeIndex = inline.alias.indexOf('|');
            const targetName =
              pipeIndex >= 0 ? inline.alias.slice(0, pipeIndex).trim() : inline.alias.trim();
            const displayText =
              (pipeIndex >= 0 ? inline.alias.slice(pipeIndex + 1).trim() : '') || targetName;
            const matchByAnchor = (needle: string) =>
              links.filter(link => link.anchor_text.trim().toLowerCase() === needle.toLowerCase());
            let matches = matchByAnchor(displayText);
            if (matches.length === 0 && pipeIndex >= 0 && targetName) {
              matches = matchByAnchor(targetName);
            }
            const target = matches[0];
            const resolved =
              target?.resolution === 'resolved' &&
              target.target_page_key &&
              matches.every(
                link =>
                  link.resolution === 'resolved' &&
                  link.target_page_key === target.target_page_key &&
                  JSON.stringify(link.target_revision) === JSON.stringify(target.target_revision)
              );
            if (!resolved || !target.target_page_key)
              return (
                <span
                  key={position}
                  className="wiki-unresolved-link"
                  title="Unresolved or unavailable link"
                >
                  {displayText}
                </span>
              );
            const destination: PageDestination = {
              kind: 'page',
              pageKey: target.target_page_key,
              revision: historicalRevision(target.target_revision),
              focusClaim: null,
            };
            return (
              <a
                key={position}
                className="wiki-inline-link rb-focus-ring"
                href={readerHref(destination)}
                onClick={event => {
                  if (
                    event.button === 0 &&
                    !event.metaKey &&
                    !event.ctrlKey &&
                    !event.shiftKey &&
                    !event.altKey
                  ) {
                    event.preventDefault();
                    onOpenSubject(destination);
                  }
                }}
              >
                {displayText}
              </a>
            );
          }
        }
      })}
    </>
  );
}

export function WikiArticleBody({
  body,
  links,
  onOpenSubject,
}: {
  body: string;
  links: Link[];
  onOpenSubject: (destination: PageDestination) => void;
}) {
  const blocks = parseWikiMarkdown(body);
  return (
    <div className="wiki-article-body" data-testid="wiki-article-body">
      {blocks.map((block, position) => {
        const shared = { links, onOpenSubject };
        switch (block.type) {
          case 'heading': {
            const inner = <InlineSpan inlines={block.inlines} {...shared} />;
            if (block.level === 1)
              return (
                <h3 key={position} className="rb-type-reader-section">
                  {inner}
                </h3>
              );
            return (
              <p key={position} className="rb-type-reader-prose">
                <strong>{inner}</strong>
              </p>
            );
          }
          case 'quote':
            return (
              <blockquote key={position} className="wiki-md-quote">
                <InlineSpan inlines={block.inlines} {...shared} />
              </blockquote>
            );
          case 'list':
            return block.ordered ? (
              <ol key={position} className="wiki-md-list">
                {block.items.map((item, itemPosition) => (
                  <li key={itemPosition} className="rb-type-reader-row">
                    <InlineSpan inlines={item} {...shared} />
                  </li>
                ))}
              </ol>
            ) : (
              <ul key={position} className="wiki-md-list">
                {block.items.map((item, itemPosition) => (
                  <li key={itemPosition} className="rb-type-reader-row">
                    <InlineSpan inlines={item} {...shared} />
                  </li>
                ))}
              </ul>
            );
          case 'paragraph':
            return (
              <p key={position} className="rb-type-reader-prose">
                <InlineSpan inlines={block.inlines} {...shared} />
              </p>
            );
        }
      })}
    </div>
  );
}

/** Exposed for tests: the inline tokenizer used on each line. */
export { parseWikiInlines };
