# binah-assistant (frontend)

The assistant Knowledge screen: ask a question, read the accepted pages that answer
it, follow a citation back to the page, propose knowledge for review, and see the
receipts the conversation left.

```tsx
import BinahAssistantScreen from '@/binah-assistant';

// no props: the screen owns its conversation id and reads the session cookie
<BinahAssistantScreen />
```

## Contract

`contracts.ts` validates every response with Zod against the Django app's payloads
(`backend/knowledge_assistant`). A renamed field is reported as `contract_mismatch`
instead of rendering as data — the fields here decide whether a page may be cited and
how much search a conversation has left, so a silent cast is not acceptable.

## Search and review

- An empty answer renders "Not recorded in the Company Brain." and is announced. It is
  a result, not an error state.
- A spent search allowance renders the server's sentence plus `remaining of limit`.
- **Find related pages** returns catalog matches under the selected Context Profile. The result shows the ranking status and links each native citation to its accepted page.
- A citation is a real link to the server's path, with the citation line visible as
  text (never a tooltip).
- A proposal renders as **awaiting review**, with the review link, and is never added
  to an answer's citations.
- A follow-up sends `page_id` (or the previous answer's citation lines) — never a new
  question — so a search that finds nothing cannot replace the page that was cited.

## Accessibility

One labelled form per action (`FormField` wires `htmlFor`/`aria-describedby`), a
`role="status"` polite live region for results and refusals, `aria-busy` on the
conversation while a call is in flight, real `<a href>` links for navigation, and no
state that depends on hover.

## Tests

```sh
cd frontend && npx vitest run src/binah-assistant
```

MSW supplies the assistant API responses. The tests exercise citation navigation, follow-up request bodies, Finder ranking status, proposals and conversation receipts.
