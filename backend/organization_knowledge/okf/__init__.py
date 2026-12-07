"""OKF ingest lane (``okf: 0.2``): external drops admitted as proposals.

Public surface:

- ``profile`` -- the pinned accept-contract: field subset, typed errors,
  reversible subject identity, bounded YAML frontmatter, and the pure mapping
  onto ``derivation.compile_candidate`` output fields.
- ``ingest`` -- bounded bundle (directory/zip) reading and admission of one
  proposal per document through the existing candidate seam.

Nothing here accepts knowledge: a parsed drop becomes candidate/evidence rows
for the reviewed acceptance path to decide.
"""

from .ingest import (
    OkfBundle,
    OkfBundleDocument,
    OkfDocument,
    OkfResolvedSource,
    ingest_okf_drop,
    parse_okf_document,
    read_bundle_zip_bytes,
    read_okf_drop,
    split_document_text,
)
from .profile import (
    OKF_CLAIM_EPISTEMIC_CLASS,
    OKF_DOCUMENT_OBJECT_TYPE,
    OKF_INGEST_COMPILER_KEY,
    OKF_INGEST_COMPILER_VERSION,
    OKF_INGEST_PROVIDER_KEY,
    OKF_MAX_BUNDLE_BYTES,
    OKF_PROFILE_VERSION,
    OkfBoundExceeded,
    OkfMalformedDocument,
    OkfProfileError,
    OkfReplayMismatch,
    OkfSourceIntegrityError,
    OkfSourceUnresolved,
    OkfVersionError,
    SubjectIdentity,
    compile_okf_document,
    parse_subject_key,
    render_subject_key,
    validate_frontmatter,
)

__all__ = [
    "OKF_CLAIM_EPISTEMIC_CLASS",
    "OKF_DOCUMENT_OBJECT_TYPE",
    "OKF_INGEST_COMPILER_KEY",
    "OKF_INGEST_COMPILER_VERSION",
    "OKF_INGEST_PROVIDER_KEY",
    "OKF_MAX_BUNDLE_BYTES",
    "OKF_PROFILE_VERSION",
    "OkfBoundExceeded",
    "OkfBundle",
    "OkfBundleDocument",
    "OkfDocument",
    "OkfMalformedDocument",
    "OkfProfileError",
    "OkfReplayMismatch",
    "OkfResolvedSource",
    "OkfSourceIntegrityError",
    "OkfSourceUnresolved",
    "OkfVersionError",
    "SubjectIdentity",
    "compile_okf_document",
    "ingest_okf_drop",
    "parse_okf_document",
    "parse_subject_key",
    "read_bundle_zip_bytes",
    "read_okf_drop",
    "render_subject_key",
    "split_document_text",
    "validate_frontmatter",
]