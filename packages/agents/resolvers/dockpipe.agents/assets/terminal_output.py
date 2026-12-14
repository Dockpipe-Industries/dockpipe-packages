"""Bounded per-process command output, separate from durable transcripts."""

from collections import OrderedDict
from dataclasses import dataclass, field
import unicodedata


MAX_TERMINAL_RUNS = 16
MAX_TERMINAL_BYTES = 64 * 1024
TRUNCATED = "\n[Output truncated]\n"


@dataclass
class RunOutput:
    conversation: str
    provider: str
    worker: bool
    content: bytearray = field(default_factory=bytearray)
    truncated: bool = False

    def append(self, text):
        if self.truncated:
            return
        # No terminal emulation, escape sequences or direction overrides.
        safe = "".join(
            value if value in "\n\t" or unicodedata.category(value) not in ("Cc", "Cf") else "\ufffd"
            for value in text
        )
        data = safe.encode("utf-8")
        remaining = MAX_TERMINAL_BYTES - len(self.content)
        if len(data) > remaining:
            self.truncated = True
            data = data[:remaining].decode("utf-8", errors="ignore").encode("utf-8")
        self.content.extend(data)

    def display(self):
        text = self.content.decode("utf-8")
        if self.truncated:
            text += TRUNCATED
        return text


class TerminalOutput:
    """Access only under the owning backend's lock."""

    def __init__(self):
        self.runs = OrderedDict()

    def append(self, run, text):
        rid = run["id"]
        if rid not in self.runs:
            if len(self.runs) == MAX_TERMINAL_RUNS:
                self.runs.popitem(last=False)
            self.runs[rid] = RunOutput(run["conversation"], run["provider"], bool(run["parent"]))
        self.runs.move_to_end(rid)
        self.runs[rid].append(text)

    def read(self, cid, selected):
        options = [
            (rid, output.provider, output.worker)
            for rid, output in reversed(self.runs.items()) if output.conversation == cid
        ]
        if not options:
            return [], None, ""
        if selected is None:
            selected = options[0][0]
        elif selected not in self.runs or self.runs[selected].conversation != cid:
            return options, None, ""
        return options, selected, self.runs[selected].display()

    def discard(self, conversations):
        for rid, output in list(self.runs.items()):
            if output.conversation in conversations:
                del self.runs[rid]
