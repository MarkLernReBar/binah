import { parseWikiMarkdown, type WikiInline } from '../wiki/wikiMarkdown';

/**
 * A proposed page body, rendered the way the reader renders a page body.
 *
 * The blocks and the inline tokens come from the reader's own parser
 * (`features/knowledge/wiki/wikiMarkdown.ts`), so a heading is a heading, `**bold**` is bold, a list
 * is a list and a code span is code — never the stored markdown in a `<pre>`. The one deliberate
 * difference from `WikiArticleBody` is `[[Page name]]`: the reader resolves it to a link, while a
 * proposal under review has no resolved link set to point at, so the card *names* the page in text
 * instead of showing brackets or claiming the link is unresolved. `brainProposalBody.test.tsx`
 * renders both over one body and fails when the readable text they produce differs.
 */
function InlineSpan({ inlines }: { inlines: WikiInline[] }) {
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
            return <strong key={position}>{inline.value}</strong>;
          case 'emphasis':
            return <em key={position}>{inline.value}</em>;
          case 'wikiLink':
            return (
              <span key={position} className="brain-inline-reference">
                {inline.alias}
              </span>
            );
        }
      })}
    </>
  );
}

export function BrainProposalBody({ body }: { body: string }) {
  const blocks = parseWikiMarkdown(body);
  if (blocks.length === 0) {
    return <p className="brain-empty-copy rb-type-body-sm">This page has no text yet.</p>;
  }
  return (
    <div className="brain-proposal-body" data-testid="brain-proposal-body">
      {blocks.map((block, position) => {
        switch (block.type) {
          case 'heading':
            return block.level === 1 ? (
              <h5 key={position} className="rb-type-reader-section">
                <InlineSpan inlines={block.inlines} />
              </h5>
            ) : (
              <p key={position} className="rb-type-reader-prose">
                <strong>
                  <InlineSpan inlines={block.inlines} />
                </strong>
              </p>
            );
          case 'quote':
            return (
              <blockquote key={position} className="wiki-md-quote">
                <InlineSpan inlines={block.inlines} />
              </blockquote>
            );
          case 'list':
            return block.ordered ? (
              <ol key={position} className="wiki-md-list">
                {block.items.map((item, itemPosition) => (
                  <li key={itemPosition} className="rb-type-reader-row">
                    <InlineSpan inlines={item} />
                  </li>
                ))}
              </ol>
            ) : (
              <ul key={position} className="wiki-md-list">
                {block.items.map((item, itemPosition) => (
                  <li key={itemPosition} className="rb-type-reader-row">
                    <InlineSpan inlines={item} />
                  </li>
                ))}
              </ul>
            );
          case 'paragraph':
            return (
              <p key={position} className="rb-type-reader-prose">
                <InlineSpan inlines={block.inlines} />
              </p>
            );
        }
      })}
    </div>
  );
}
