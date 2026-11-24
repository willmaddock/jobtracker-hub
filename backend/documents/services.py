"""
documents services.

Phase 5 (docs/DJANGO_MIGRATION_PLAN.md). This is the "fetch the
object the user owns" replacement the migration plan called out for
_app/infrastructure/paths.py's resolve_safe/resolve_safe_dir --
those existed to stop a relpath from resolving outside the JobTracker
root on disk. There's no root to escape into any more (Phase 4 moved
uploads into per-workspace S3 keys), so the equivalent safety check
isn't a path-traversal guard at all -- it's an ordinary ownership
filter on the query. Getting this wrong the old way meant a crafted
relpath reading another user's files; getting it wrong the new way
would mean forgetting the `workspace=` filter and letting any
authenticated user fetch any Document by guessing its id. Same risk,
much simpler check.

Applications and Documents use retained Trash state. Product deletion routes do
not delete records or files; retained ownership FKs resist incidental deletion.

"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass

from django.db import transaction
from django.shortcuts import get_object_or_404
from rest_framework.exceptions import NotFound

from .models import Document, DocumentOverride


def get_owned_document(workspace, document_id: int) -> Document:
    """Fetch a Document by id, scoped to `workspace` -- a 404 (not a
    403) on mismatch, same as the rest of this codebase's
    "workspace-scoped or not found" convention (see applications/
    models.py's Application, which is looked up the same way),
    rather than confirming to the caller that the id exists but
    belongs to someone else.
    """
    return get_object_or_404(Document, pk=document_id, workspace=workspace)


# --- doc_type classification -------------------------------------------------
# Ported unchanged from _app/classify.py's classify_doc_type -- pure
# filename regexes with zero filesystem dependency, so unlike
# classify_section (see documents/views.py's module docstring on why
# categories don't need it anymore) this one carries over as-is.
_RESUME_RE = re.compile(r"resume", re.I)
_COVER_RE = re.compile(r"cover\s*-?letter|coverletter", re.I)
_PREP_RE = re.compile(
    r"cheat\s*sheet|cheatsheet|interview\s*prep|prep\b|quiz|study|mock|troubleshoot",
    re.I,
)
_REJECT_RE = re.compile(r"reject|not referred|eligible list not referred", re.I)
_INTERVIEW_RE = re.compile(r"interview|phone screen|screener|schedule", re.I)
_CONFIRM_RE = re.compile(
    r"thank you|application received|received by|confirmation|application status|"
    r"got it application|successful application|update",
    re.I,
)
_POSTING_RE = re.compile(r"job bulletin|job description|job id|careers|job details", re.I)
_CERT_RE = re.compile(r"coursera|certificat", re.I)
_README_RE = re.compile(r"^readme", re.I)


def classify_doc_type(filename: str) -> str:
    if _README_RE.match(filename):
        return "readme"
    if _RESUME_RE.search(filename):
        return "resume"
    if _COVER_RE.search(filename):
        return "cover_letter"
    if _PREP_RE.search(filename):
        return "interview_prep"
    if _REJECT_RE.search(filename):
        return "rejection_notice"
    if _INTERVIEW_RE.search(filename):
        return "interview_notice"
    if _CONFIRM_RE.search(filename):
        return "application_confirmation"
    if _POSTING_RE.search(filename):
        return "job_posting"
    if _CERT_RE.search(filename):
        return "certificate"
    return "other"


def effective_doc_type(document: Document) -> str:
    """The doc_type a caller should actually treat this Document as --
    the manual DocumentOverride.doc_type_override when one is set,
    otherwise the classifier's own Document.doc_type. Same rule
    documents/serializers.py's DocumentSerializer.get_effective_doc_type
    applies for API output; factored out here so applications/
    dossier.py (which needs the same rule to pick the job-posting
    document and the date-evidence documents) doesn't have to
    reimplement it.
    """
    override = getattr(document, "override", None)
    if override is not None and override.doc_type_override:
        return override.doc_type_override
    return document.doc_type


@dataclass(frozen=True)
class DocumentMutationResult:
    """Internal authorized object, not a response payload or storage reference."""
    document: Document
    unchanged: bool


def _locked_document(actor, workspace, document_id):
    from applications.creation import lock_workspace
    from core.lifecycle import locked_resource, require_live

    # HTTP callers must also enforce session authentication, completed MFA and
    # CSRF at their existing request boundary. Recheck ownership here rather
    # than trusting an object/ID supplied by a caller or a stale Workspace owner.
    if not getattr(actor, 'is_authenticated', False) or not actor.is_active:
        raise NotFound()
    lock_workspace(actor, workspace)
    document = locked_resource(workspace, 'documents', document_id)
    require_live(document)
    return document


def rename_document(*, actor, workspace, document_id: int, data) -> DocumentMutationResult:
    """Rename metadata under the existing Workspace -> Application -> Document gate.

    Accept the existing new_filename input contract, including its validation.
    Preserve storage identity/bytes and derive exactly once for a changed name.
    Services never serialize a file or generate a URL. Derivation may read bytes
    and maintain caches, as before. No optimistic document revision or retry is
    added: serialized stale submissions can still overwrite earlier metadata.
    """
    from applications.derivation import derive_application
    from .serializers import DocumentRenameSerializer

    with transaction.atomic():
        document = _locked_document(actor, workspace, document_id)
        serializer = DocumentRenameSerializer(data=data)
        serializer.is_valid(raise_exception=True)
        new_filename = serializer.validated_data['new_filename']
        if new_filename == document.filename:
            return DocumentMutationResult(document, unchanged=True)
        document.filename = new_filename
        document.ext = '.' + new_filename.rsplit('.', 1)[-1].lower() if '.' in new_filename else ''
        document.doc_type = classify_doc_type(new_filename)
        document.save(update_fields=['filename', 'ext', 'doc_type'])
        document._state.fields_cache.pop('override', None)
        derive_application(actor=actor, workspace=workspace, application_id=document.application_id)
        return DocumentMutationResult(document, unchanged=False)


def correct_document_classification(*, actor, workspace, document_id: int, data) -> DocumentMutationResult:
    """Set/clear the existing correction; do not change detected classification.

    Preserve the API's CharField/null/blank semantics and no-op behavior. Native
    forms can restrict choices to supported values without changing this legacy
    contract. Authentication/MFA/CSRF remain mandatory at the request boundary.
    As with rename, changed metadata derives once; no-op corrections do not.
    """
    from applications.derivation import derive_application
    from .serializers import DocumentOverrideWriteSerializer

    with transaction.atomic():
        document = _locked_document(actor, workspace, document_id)
        serializer = DocumentOverrideWriteSerializer(data=data)
        serializer.is_valid(raise_exception=True)
        value = serializer.validated_data.get('doc_type_override') or None
        existing = getattr(document, 'override', None)
        if (existing.doc_type_override if existing else None) == value:
            return DocumentMutationResult(document, unchanged=True)
        if value:
            DocumentOverride.objects.update_or_create(document=document, defaults={'doc_type_override': value})
        else:
            DocumentOverride.objects.filter(document=document).delete()
        document._state.fields_cache.pop('override', None)
        derive_application(actor=actor, workspace=workspace, application_id=document.application_id)
        return DocumentMutationResult(document, unchanged=False)


def sha256_of(uploaded_file) -> str:
    """Content hash for an in-memory/streamed upload -- the Document
    equivalent of _app/build_index.py's sha256_of(path), just reading
    from Django's UploadedFile chunks instead of a filesystem path.
    Rewinds the file afterwards so the caller can still read/save it.
    """
    digest = hashlib.sha256()
    for chunk in uploaded_file.chunks():
        digest.update(chunk)
    uploaded_file.seek(0)
    return digest.hexdigest()


def duplicate_counts(workspace, content_hashes: list[str]) -> dict[str, int]:
    """How many OTHER documents in this workspace share each content
    hash -- ported from db.annotate_duplicates, now workspace-scoped
    (S3 keys are already namespaced per workspace, so "duplicate"
    only ever means "duplicate within your own tracker") instead of
    scoped to the whole local jobtracker.db.
    """
    from django.db.models import Count

    hashes = [h for h in content_hashes if h]
    if not hashes:
        return {}
    rows = (
        Document.objects.live().filter(workspace=workspace, content_hash__in=set(hashes))
        .values("content_hash")
        .annotate(count=Count("id"))
    )
    return {row["content_hash"]: row["count"] for row in rows}
