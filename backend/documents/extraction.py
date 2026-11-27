"""
Deterministic, local-only document extraction -- the foundation for the
Item 6 "Application Dossier" feature (docs/DJANGO_MIGRATION_PLAN.md
Phase 8 slice, porting _app/extract.py).

This module does the same three things the original did, and only
these three things:

1. Read the *text content* of a document (currently .pdf and .txt).
   Nothing here parses semantics ("what is the job title") -- that's a
   later, separate step (role_extract.py / applications/dossier.py).
   This is purely "get me the text."

2. Run cheap, regex-based extraction over that text: email addresses,
   phone numbers, and URLs. Deliberately conservative -- a missed
   contact is far better than a fabricated one (see documents/
   services.py's classify_doc_type, which carries the same
   best-guess-never-fabricate philosophy).

3. Run role_extract.extract_role_sections() and date_extract.
   extract_application_date() over that same text. Both run on ALL
   text unconditionally, not gated on doc_type -- gating would break
   the cache's content-hash-only key (the same content_hash must
   always produce the same cached result, regardless of which
   Document row first triggered extraction). Deciding *which* document
   in an application is the job posting, or whose detected date wins,
   is deferred to applications/dossier.py at assembly time.

Django-port difference from _app/extract.py: the original read bytes
off local disk via resolve_safe_for_root(root, relpath). There is no
local root any more (Phase 4 moved uploads to per-workspace S3-
compatible storage) -- this reads through Document.file.open()
instead, which works the same way whether that storage is local disk
(dev/test) or S3 (prod). Nothing in this file ever writes to storage;
it only reads document bytes and reads/writes the durable
DocumentExtraction cache, keyed by (workspace, content_hash) -- the
same content_hash Document already uses for duplicate detection.
Caching by content (not by Document row) means an identical resume
uploaded under two different applications is only ever extracted once
per workspace.

Bump EXTRACTOR_VERSION whenever the extraction logic changes in a way
that should invalidate previously cached results.
"""

from __future__ import annotations

import re


from django.utils import timezone

from .content_extract import (extraction_facts, extract_contacts, extract_emails, extract_phones, extract_urls)  # noqa: F401
from .models import Document, DocumentExtraction

# Version 4 retains date claims and conflicts instead of selecting a first date.
EXTRACTOR_VERSION = "4"

SUPPORTED_TEXT_EXTENSIONS = {".pdf", ".txt"}


def prepared_hash_key(content_hash):
    """Only an actual digest can share upload preparation/cache identity.

    Keep the original spelling: existing cache lookup is case-sensitive. Do not
    manufacture, normalize or backfill hashes on retained documents.
    """
    if isinstance(content_hash, str) and re.fullmatch(r'[0-9a-fA-F]{64}', content_hash):
        return 'hash:' + content_hash
    return None


def prepared_document_key(document):
    """Unusable/missing hashes are private per-Document facts, never shared cache."""
    return prepared_hash_key(document.content_hash) or f'document:{document.pk}'


# --- text extraction ---------------------------------------------------------


def extract_text_from_document(document: Document) -> tuple[str, bool, str | None]:
    """Returns (text, ok, error). `ok=False` means extraction failed or
    the file type isn't supported yet -- never raises, so a single
    unreadable or encrypted PDF can't take down a batch/dossier
    operation. Reads through Document.file.open(), which works
    identically against local storage (dev/test) or S3 (prod) --
    see module docstring."""
    from .content_extract import extract_stream
    ext = (document.ext or "").lower()
    if ext not in SUPPORTED_TEXT_EXTENSIONS:
        return "", False, f"Unsupported file type for extraction: {ext or '(none)'}"
    try:
        with document.file.open("rb") as stream:
            return extract_stream(stream, document.ext)
    except OSError as error:
        return "", False, str(error)


def extract_document(document: Document) -> dict:
    """Keep the public storage-reading wrapper and the existing pure result shape."""
    return extraction_facts(*extract_text_from_document(document))


# --- cached extraction (DocumentExtraction, keyed by content_hash) ----------


def get_or_extract(document: Document, force: bool = False) -> dict:
    """Same result as extract_document, but backed by the durable
    DocumentExtraction cache when the Document has a content_hash.
    A Document row with no content_hash (shouldn't normally happen --
    every upload computes one via documents/services.sha256_of) is
    always extracted fresh and never cached.

    A cache hit only counts if it was produced by the current
    EXTRACTOR_VERSION -- an older cached result from before a logic
    change is treated as a miss, not silently reused.
    """
    content_hash = document.content_hash
    if content_hash and not force:
        cached = (
            DocumentExtraction.objects.filter(
                workspace=document.workspace_id, content_hash=content_hash
            )
            .order_by("-extracted_at")
            .first()
        )
        if cached is not None and cached.extractor_version == EXTRACTOR_VERSION:
            return cached.extracted_json

    result = extract_document(document)
    if content_hash:
        DocumentExtraction.objects.update_or_create(
            workspace_id=document.workspace_id,
            content_hash=content_hash,
            defaults={
                "document": document,
                "extractor_version": EXTRACTOR_VERSION,
                "extracted_json": result,
                "extracted_at": timezone.now(),
            },
        )
    return result


def get_cached_extraction(document: Document) -> dict:
    """Read-only dossier projection. Missing/stale work waits for explicit derive."""
    cached = DocumentExtraction.objects.filter(workspace_id=document.workspace_id,
        content_hash=document.content_hash, extractor_version=EXTRACTOR_VERSION).first()
    return cached.extracted_json if cached else {"extraction_ok": False, "error": "Extraction pending"}
