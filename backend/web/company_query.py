"""Company presentation filters; scope and record anchors always come from routes."""
from dataclasses import dataclass, replace
from urllib.parse import urlencode


@dataclass(frozen=True)
class CompanyQuery:
    q: str = ''
    archived: bool = False
    personal: bool = False

    @classmethod
    def parse(cls, query):
        return cls(q=query.get('q', '').strip(), archived=query.get('archived') == '1',
                   personal=query.get('personal') == '1')

    def url(self, **changes):
        state = replace(self, **changes)
        values = []
        if state.q:
            values.append(('q', state.q))
        if state.archived:
            values.append(('archived', '1'))
        if state.personal:
            values.append(('personal', '1'))
        return '?' + urlencode(values) if values else ''
