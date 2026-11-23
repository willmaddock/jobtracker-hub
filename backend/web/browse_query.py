"""Allowlisted Browse presentation state; no scope, identity or return URLs."""
from dataclasses import dataclass, replace
from urllib.parse import urlencode

from applications.models import Application


@dataclass(frozen=True)
class BrowseQuery:
    section: str = 'applications'
    archived: bool = False
    personal: bool = False

    @classmethod
    def parse(cls, query):
        section = query.get('section', 'applications')
        return cls(section=section if section in dict(Application.SECTION_CHOICES) else 'applications',
                   archived=query.get('archived') == '1', personal=query.get('personal') == '1')

    def url(self, **changes):
        state = replace(self, **changes)
        values = [('section', state.section)]
        if state.archived:
            values.append(('archived', '1'))
        if state.personal:
            values.append(('personal', '1'))
        return '?' + urlencode(values)
