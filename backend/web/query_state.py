"""Application-page presentation state; ownership and row availability stay in views."""
from dataclasses import dataclass, replace
from urllib.parse import urlencode

from .browse_query import BrowseQuery

STATUSES = ["drafted", "applied", "interviewing", "ghosted", "rejected", "unknown"]
SORTS = [("recent", "Recently applied"), ("company", "Company A to Z"), ("quiet", "Longest quiet")]
ATTENTION_SORTS = [("priority", "Attention priority"), *SORTS]


@dataclass(frozen=True)
class PipelineQuery:
    q: str = ""
    status: tuple[str, ...] = ()
    sort: str = "recent"
    archived: bool = False
    view: str = "list"
    selected: int | None = None
    origin: str = ""
    attention: str = ""
    section: str = "applications"
    personal: bool = False

    @classmethod
    def parse(cls, query, *, origin=None, allow_browse=False):
        # Navigation origin is an allowlisted page name, never a supplied return URL.
        origin = origin or query.get("origin")
        origins = {"attention", "browse"} if allow_browse else {"attention"}
        origin = origin if origin in origins else ""
        if origin == "browse":
            browse = BrowseQuery.parse(query)
            return cls(origin=origin, section=browse.section, archived=browse.archived, personal=browse.personal)
        sorts = ATTENTION_SORTS if origin else SORTS
        raw_id = query.get("selected", "").strip()
        # Bound parsing to positive signed-bigint IDs, including adversarial input.
        selected = int(raw_id) if len(raw_id) <= 19 and raw_id.isascii() and raw_id.isdigit() else None
        if selected is not None and not 0 < selected <= 2**63 - 1:
            selected = None
        return cls(
            q=query.get("q", "").strip(),
            status=tuple(dict.fromkeys(s for s in query.getlist("status") if s in STATUSES)),
            sort=query.get("sort") if query.get("sort") in dict(sorts) else "priority" if origin else "recent",
            archived=query.get("archived") == "1",
            view="kanban" if query.get("view") == "kanban" else "list",
            selected=selected,
            origin=origin,
            attention=query.get("attention") if origin and query.get("attention") in {"due", "stale"} else "",
        )

    def updated(self, **changes):
        return replace(self, **changes)

    def for_pipeline(self):
        return self.updated(origin="", attention="", section="applications", personal=False,
                            sort=self.sort if self.sort in dict(SORTS) else "recent")

    def for_browse(self):
        return BrowseQuery(section=self.section, archived=self.archived, personal=self.personal)

    def items(self, exclude=()):
        if self.origin == "browse":
            return [(key, value) for key, value in [("origin", "browse"), *self.for_browse().items()]
                    if key not in exclude]
        values = [("view", self.view), ("sort", self.sort)]
        if self.q:
            values.append(("q", self.q))
        values.extend(("status", value) for value in self.status)
        if self.archived:
            values.append(("archived", "1"))
        if self.selected is not None:
            values.append(("selected", str(self.selected)))
        if self.origin == "attention":
            values.append(("origin", "attention"))
            if self.attention:
                values.append(("attention", self.attention))
        return [(key, value) for key, value in values if key not in exclude]

    def url(self, **changes):
        return "?" + urlencode(self.updated(**changes).items())
