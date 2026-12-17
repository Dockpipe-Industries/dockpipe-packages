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
    byte_limit: int = MAX_TERMINAL_BYTES
    content: bytearray = field(default_factory=bytearray)
    truncated: bool = False
    ended_with_cr: bool = False
    identity: object = field(default_factory=object, init=False, compare=False, repr=False)

    def append(self, text):
        if self.truncated:
            return
        # Show progress updates immediately. A following LF completes the
        # same line ending even if the provider split it across events.
        if self.ended_with_cr:
            text = text.removeprefix("\n")
        self.ended_with_cr = text.endswith("\r")
        text = text.replace("\r\n", "\n").replace("\r", "\n")

        # No terminal emulation, escape sequences or direction overrides.
        safe = "".join(
            value if value in "\n\t" or unicodedata.category(value) not in ("Cc", "Cf") else "\ufffd"
            for value in text
        )
        data = safe.encode("utf-8")
        remaining = self.byte_limit - len(self.content)
        if len(data) > remaining:
            self.truncated = True
            # The bridge may leave up to three bytes unused to avoid
            # splitting a UTF-8 character. Keep its final notice out of
            # that gap because display() appends the whole notice.
            data = data.removesuffix(TRUNCATED.encode("utf-8"))
            data = data[:remaining].decode("utf-8", errors="ignore").encode("utf-8")
        self.content.extend(data)

    @property
    def capture_notice(self):
        notices = []
        # A recreated preview starts with only the turn's unused allowance.
        if self.byte_limit < MAX_TERMINAL_BYTES:
            notices.append("Earlier output is no longer available for this run.")
        if self.truncated:
            notices.append("64 KiB preview limit reached. Later output is omitted.")
        return " ".join(notices)

    def display(self):
        text = self.content.decode("utf-8")
        if self.truncated:
            text += TRUNCATED
        return text


class TerminalOutput:
    """Access only under the owning backend's lock."""

    def __init__(self):
        self.runs = OrderedDict()

    def append(self, run, text, *, remaining=MAX_TERMINAL_BYTES, previous_cr=False, wire_bytes=0):
        """Return the turn's unused allowance so eviction cannot renew it."""
        rid = run["id"]
        output = self.runs.get(rid)
        if output is None:
            if remaining <= 0:
                return 0
            output = RunOutput(
                run["conversation"], run["provider"], bool(run["parent"]),
                byte_limit=min(remaining, MAX_TERMINAL_BYTES),
                ended_with_cr=previous_cr,
            )
        if output.truncated:
            return 0
        previous_size = len(output.content)
        # Codex appends its notice outside the raw byte budget. CRLF can
        # leave room in the normalized preview even after the bridge stops.
        if run["provider"] == "codex" and wire_bytes > MAX_TERMINAL_BYTES and text.endswith(TRUNCATED):
            output.append(text.removesuffix(TRUNCATED))
            output.truncated = True
        else:
            output.append(text)
        # An evicted preview already displayed and counted a trailing CR.
        # Its paired LF alone must not displace another run.
        if len(output.content) != previous_size or output.truncated:
            if rid not in self.runs:
                if len(self.runs) == MAX_TERMINAL_RUNS:
                    self.runs.popitem(last=False)
                self.runs[rid] = output
            self.runs.move_to_end(rid)
        # A partial UTF-8 character at the boundary ends the capture too.
        if output.truncated:
            return 0
        return output.byte_limit - len(output.content)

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
