"""Allowlisted category navigation; sections organize categories, not records."""
from dataclasses import dataclass, replace
from urllib.parse import urlencode

from documents.models import CATEGORY_SECTIONS


@dataclass(frozen=True)
class CategoryQuery:
    section: str = ''
    archived: bool = False
    personal: bool = False

    @classmethod
    def parse(cls, query):
        section = query.get('section', '')
        return cls(section=section if section in CATEGORY_SECTIONS else '',
                   archived=query.get('archived') == '1', personal=query.get('personal') == '1')

    def url(self, **changes):
        state = replace(self, **changes)
        values = []
        if state.section:
            values.append(('section', state.section))
        if state.archived:
            values.append(('archived', '1'))
        if state.personal:
            values.append(('personal', '1'))
        return '?' + urlencode(values) if values else ''
