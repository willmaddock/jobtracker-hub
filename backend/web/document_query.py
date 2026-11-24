"""Allowlisted document metadata filters, with no identity or return-URL state."""
from dataclasses import dataclass, replace
from urllib.parse import urlencode

from documents.models import Document


@dataclass(frozen=True)
class DocumentQuery:
    q: str = ''
    doc_type: str = ''
    archived: bool = False
    personal: bool = False

    @classmethod
    def parse(cls, query):
        kind = query.get('doc_type', '')
        return cls(q=query.get('q', '').strip(),
                   doc_type=kind if kind in dict(Document.DOC_TYPE_CHOICES) else '',
                   archived=query.get('archived') == '1', personal=query.get('personal') == '1')

    def url(self, **changes):
        state = replace(self, **changes)
        values = []
        if state.q:
            values.append(('q', state.q))
        if state.doc_type:
            values.append(('doc_type', state.doc_type))
        if state.archived:
            values.append(('archived', '1'))
        if state.personal:
            values.append(('personal', '1'))
        return '?' + urlencode(values) if values else ''
