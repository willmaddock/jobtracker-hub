"""Pipeline presentation state only; ownership and row availability belong to the view."""
from dataclasses import dataclass, replace
from urllib.parse import urlencode


STATUSES = ["drafted", "applied", "interviewing", "ghosted", "rejected", "unknown"]
SORTS = [("recent", "Recently applied"), ("company", "Company A to Z"), ("quiet", "Longest quiet")]


@dataclass(frozen=True)
class PipelineQuery:
    q: str = ""
    status: tuple[str, ...] = ()
    sort: str = "recent"
    archived: bool = False
    view: str = "list"
    selected: int | None = None

    @classmethod
    def parse(cls, query):
        raw_id = query.get("selected", "").strip()
        # Bound parsing to positive signed-bigint IDs, including adversarial input.
        selected = int(raw_id) if len(raw_id) <= 19 and raw_id.isascii() and raw_id.isdigit() else None
        if selected is not None and not 0 < selected <= 2**63 - 1:
            selected = None
        return cls(
            q=query.get("q", "").strip(),
            status=tuple(dict.fromkeys(s for s in query.getlist("status") if s in STATUSES)),
            sort=query.get("sort") if query.get("sort") in dict(SORTS) else "recent",
            archived=query.get("archived") == "1",
            view="kanban" if query.get("view") == "kanban" else "list",
            selected=selected,
        )

    def updated(self, **changes):
        return replace(self, **changes)

    def items(self, exclude=()):
        values = [("view", self.view), ("sort", self.sort)]
        if self.q:
            values.append(("q", self.q))
        values.extend(("status", value) for value in self.status)
        if self.archived:
            values.append(("archived", "1"))
        if self.selected is not None:
            values.append(("selected", str(self.selected)))
        return [(key, value) for key, value in values if key not in exclude]

    def url(self, **changes):
        return "?" + urlencode(self.updated(**changes).items())
