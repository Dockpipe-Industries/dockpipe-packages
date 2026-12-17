"""Identity and labels for pending run decisions and questions."""

from dataclasses import dataclass


@dataclass(frozen=True)
class PendingRequest:
    conversation: str
    run_id: str
    provider: str
    parent: str
    kind: str
    request_id: str
    revision: int

    @classmethod
    def from_run(cls, conversation, run):
        status = run.get("status")
        if status not in ("approval", "question"):
            return None
        request = run.get(f"{status}_id")
        if not request:
            return None
        return cls(
            conversation, run["id"], run["provider"], run.get("parent", ""),
            status, request, run.get("status_revision", 0),
        )


def question_label(run):
    fields = run.get("question_fields") or ()
    if len(fields) > 1:
        return "Answer questions…"
    return "Answer question…"
