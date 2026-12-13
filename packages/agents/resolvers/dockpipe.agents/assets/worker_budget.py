"""Admission rules for workers sharing one lead turn."""

from dataclasses import dataclass

from history import LIVE


MAX_CHILDREN = 8
MAX_TOKEN_THRESHOLD = 1_000_000_000


@dataclass(frozen=True)
class WorkerBudget:
    threshold: int = 0
    reported: int = 0
    blocked_reason: str = ""

    @classmethod
    def evaluate(cls, threshold, workers):
        if len(workers) >= MAX_CHILDREN:
            return cls(blocked_reason="Worker budget reached. Start a new lead turn to delegate again.")
        if threshold is None:
            return cls(blocked_reason="Invalid worker token threshold. Review Workspace settings.")
        if not threshold:
            return cls()

        # A running call's usage is provisional. Wait for its last snapshot
        # before admitting another worker against this lead's threshold.
        if any(worker["status"] in LIVE for worker in workers):
            return cls(blocked_reason="Worker token threshold enabled. Wait for the current worker to finish.")

        reported = 0
        for worker in workers:
            counts = (worker["input"], worker["output"])
            if worker["status"] == "unknown" or any(type(count) is not int or count < 0 for count in counts):
                return cls(blocked_reason="Worker usage is unconfirmed. Start a new lead turn to delegate again.")
            # Cached input and reasoning are already included in these counts.
            reported += sum(counts)
        if reported >= threshold:
            return cls(blocked_reason=(
                f"Worker token threshold reached ({reported:,} of {threshold:,}). "
                "Start a new lead turn to delegate again."
            ))
        return cls(threshold, reported)
