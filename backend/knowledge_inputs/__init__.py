"""The governed intake boundary between client surfaces and Organization Knowledge.

Organization Knowledge owns storage, admission and the registries. It does not
own the surfaces that *feed* it, and in this build those surfaces are external
clients rather than in-tree apps. ``knowledge_inputs`` is that boundary:

* :mod:`knowledge_inputs.contributions` supplies the generic evidence-provider,
  claim-type, acceptance-authority, publisher and outcome-observer contracts the
  source tree's ``ai_learning``, ``integrations`` and ``research_tables`` apps
  registered outward. Nothing here is consumer-specific: keys, versions,
  surfaces and freshness are the generic ones, and a new client adds a *binding*,
  never a code change.
* :mod:`knowledge_inputs.bindings` validates a declared binding against those
  registries, the operational-consumer profiles and the Brain ontology.
* :mod:`knowledge_inputs.service` enforces the binding on both directions:
  an input submission that falls outside the organization's active binding is
  refused, and an output read whose rows fall outside it is refused rather than
  quietly widened.
* :mod:`knowledge_inputs.ports` is the seam the Organization Knowledge owner
  registers its canonical publish/read operations on. Nothing here re-implements
  storage or acceptance; an unwired port fails closed by name.

Consumer-specific values (a client's own surface name, provider keys, object
types, claim types, relationship predicates) are configuration data held in the
binding rows, never in this package. ``README.md`` documents the exact submit and
read contract for a new client.
"""

__all__ = ["__version__"]

#: Wire/contract generation of this boundary. Bumped only when the envelopes in
#: ``knowledge_inputs.serializers`` change shape.
__version__ = "v1"
