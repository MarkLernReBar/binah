"""Assistant-facing Knowledge: grounded reads, citations, follow-ups and receipts.

This app is the boundary between a conversational assistant surface and the
Organization Knowledge product, extracted from Aria's knowledge tools and mounts
in the source tree (``ai_agents/brain_finder_tool.py``,
``ai_agents/brain_copilot_tools.py``, ``ai_agents/aria_brain_followups.py``,
``ai_agents/knowledge_read_budget.py`` and the ``_brain_finder_tools`` /
``_brain_copilot_tools`` admission in ``ai_agents/platform_chat_service.py``).

What the boundary keeps from the source, because each was a measured decision:

* The model never supplies an identity. The caller supplies a question; the
  organization, the reader, the access grants and the Context Profile lens all
  come from the server (:mod:`knowledge_assistant.scope`).
* A read that stops on a budget is not a refusal (``knowledge_read_budget``).
  The three states are told apart and named differently in a receipt.
* A challenge to an answer is answered from the page the answer already cited,
  read BY ID. A narrower new search that finds nothing never overrules a page
  that was cited (:mod:`knowledge_assistant.followups`).
* Shared knowledge a conversation proposes is always ``proposed`` and waits for
  an administrator. Nothing an assistant submits is ever accepted by itself
  (:mod:`knowledge_assistant.proposals`).
* Every read and every proposal writes an append-only receipt. The receipt says
  what it proves and what it does not (:mod:`knowledge_assistant.receipts`).

What it does not carry: Aria's prompt, its streaming transport, its LangGraph
middleware and its model routing. Those belong to the conversational runtime,
which is out of scope here; this app answers with grounded, citable evidence and
with the receipts that make the answer auditable.
"""
