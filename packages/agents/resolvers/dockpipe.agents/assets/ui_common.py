"""Shared Qt controls and presentation for the Agents surfaces."""

from collections import Counter, defaultdict
import os
import re
import sqlite3

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QPalette, QTextOption
from PySide6.QtWidgets import QFrame, QLabel, QTextEdit, QWidget


BACKEND_ERRORS = (OSError, ValueError, sqlite3.Error)
DIFF_UNAVAILABLE = "Diff update · No preview for this update. Check the workspace for changes."

REQUEST_STATUSES = frozenset({"approval", "question"})
STOPPABLE_STATUSES = REQUEST_STATUSES | {"running"}
LIVE_STATUSES = STOPPABLE_STATUSES | {"cancelling"}
STATUS_LABELS = {
    "running": "Running",
    "cancelling": "Stopping",
    "approval": "Decision needed",
    "question": "Answer needed",
    "failure": "Failed",
    "cancelled": "Stopped",
    "success": "Completed",
    "unknown": "Outcome unknown",
}


REVIEW_ESCAPE_NOTICE = "Nonprinting characters appear as Unicode escapes. Literal backslashes are doubled."


def review_escapes(content, *, preserve="\n"):
    """Escape literal backslashes only when the review needs Unicode escapes."""
    hidden = {char for char in content if char not in preserve and not char.isprintable()}
    if not hidden:
        return {}
    replacements = {"\\": "\\\\"}
    for char in hidden:
        code = ord(char)
        replacements[char] = f"\\u{code:04X}" if code <= 0xFFFF else f"\\U{code:08X}"
    return str.maketrans(replacements)


def workspace_review_label(workspace):
    """Keep embedded line breaks and hidden characters distinct from the review labels."""
    path = str(workspace)
    escapes = review_escapes(path, preserve="")
    if not escapes:
        return f"Workspace · {path}"
    return f"Workspace · {path.translate(escapes)}\n{REVIEW_ESCAPE_NOTICE}"


def host_launch_id():
    launch = os.environ.get("DOCKPIPE_SURFACE_LAUNCH_ID", "")
    if re.fullmatch(r"[A-Za-z0-9._-]{1,128}", launch):
        return launch
    return None


def request_host_focus():
    """Request a focus change for this launch without sending keys or chat data."""
    launch = host_launch_id()
    if launch:
        print(f"::dockpipe-focus::{launch}", flush=True)


def plain_label(text="", name=""):
    """Create a label that always displays its content literally."""
    label = QLabel(text)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setObjectName(name)
    return label


class RequestContext(QTextEdit):
    """Keep long titles and request IDs readable without widening the decision dialog."""

    @classmethod
    def for_run(cls, conversation_id, run, request_id, description):
        origin = f"Conversation {conversation_id}\nRun {run['id']}"
        if run.get("parent"):
            origin += f"\nParent run {run['parent']}"
        origin += f"\nRequest {request_id}"
        return cls(origin, description, lines=5)

    def __init__(self, text, description, *, lines):
        super().__init__()
        self.setAccessibleName(description)
        self.setReadOnly(True)
        self.setUndoRedoEnabled(False)
        self.setTabChangesFocus(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.viewport().setAutoFillBackground(False)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setWordWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        self.document().setDocumentMargin(0)
        self._lines = lines
        self.document().documentLayout().documentSizeChanged.connect(self._fit_text)
        self.setPlainText(text)

    def _fit_text(self, size):
        limit = self.fontMetrics().lineSpacing() * self._lines + 1
        height = int(size.height()) + 1
        self.setFixedHeight(min(height, limit))
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus if height > limit else Qt.FocusPolicy.ClickFocus)


def provider_name(providers, provider_id, *, include_id=False):
    """Distinguish equally named providers in routing and attribution."""
    if not provider_id:
        return "No provider"
    name = providers.get(provider_id, {}).get("name") or provider_id
    if include_id:
        return f"{name} ({provider_id})"
    label = " ".join(name.split()).casefold()
    for identifier, provider in providers.items():
        if identifier == provider_id:
            continue
        other = provider.get("name") or identifier
        if " ".join(other.split()).casefold() == label:
            return f"{name} ({provider_id})"
    return name


def worker_options_label(providers, identifiers):
    """Name eligible worker providers without implying a task has started."""
    names = [provider_name(providers, identifier) for identifier in identifiers]
    if len(set(names)) != len(names):
        names = [f"{name} ({identifier})" for name, identifier in zip(names, identifiers)]
    return "Worker options · " + ", ".join(names) if names else ""


def status_label(status):
    """Translate a run state into a label for the shared UI."""
    return STATUS_LABELS.get(status, "Unknown")


def worker_label(record):
    number = record.get("worker_number")
    return f"Worker {number}" if number else "Worker"


def worker_row_labels(runs):
    """Worker numbers start over for each lead turn in a conversation."""
    return worker_labels_by_run(
        (run["conversation"], worker_label(run), run["id"]) for run in runs if run.get("parent")
    )


def worker_labels_by_run(rows):
    """Disambiguate repeated worker numbers without counting multiple hits on one run."""
    groups = defaultdict(set)
    for conversation, label, run_id in rows:
        groups[conversation, label].add(run_id)

    labels = {}
    for (_, label), identifiers in groups.items():
        if len(identifiers) == 1:
            labels[next(iter(identifiers))] = label
            continue
        prefixes = Counter(identity[:8] for identity in identifiers)
        for identity in identifiers:
            prefix = identity[:8]
            reference = identity if prefixes[prefix] > 1 else prefix
            labels[identity] = f"{label} · {reference}"
    return labels


def requested_settings_label(model, reasoning):
    if model is None and reasoning is None:
        return "Model and reasoning not recorded"

    def choice(value):
        if value is None:
            return "Not recorded"
        return value or "Provider default"

    return f"Requested model · {choice(model)}\nRequested reasoning · {choice(reasoning)}"


def worker_scope(route):
    """Describe exactly what a fresh worker receives."""
    model = route["model"] or "Provider default"
    reasoning = route["reasoning"] or "Provider default"
    tools = route.get("read_only_tools")
    access = "File access is unspecified. Include any necessary excerpts in the objective."
    mode = "Read-only"
    if route.get("workspace_write"):
        mode = "Workspace write"
        access = (
            "This worker can edit the shared workspace and run tools under its provider's permissions. "
            "Existing provider rules apply. It inherits no lead approvals."
        )
    elif tools == "disabled":
        access = "Tools are disabled. Include the relevant text in the objective. File paths alone are insufficient."
    elif tools == "workspace_read":
        access = "The worker can use read-only tools to inspect workspace files."
    if route.get("capture_output"):
        access += "\nCapture command output for this worker only. The in-memory preview may contain sensitive text."
    budget = ""
    if route.get("token_threshold"):
        budget = (
            f'Worker tokens this lead turn: {route["reported_tokens"]:,} reported. '
            f'Threshold: {route["token_threshold"]:,}. This call can exceed it.\n'
        )
    return (
        f'Worker: {route["provider_name"]} ({route["provider"]})\n'
        f'Model: {model} · Reasoning: {reasoning}\n'
        f'Workspace: {route["workspace"]}\n'
        f"Access: {mode} · Result: Text reply in this chat\n"
        "Context: Only the objective below is sent as the prompt. Agents attaches no files.\n"
        f"{access}\n"
        f"{budget}"
        "A new provider call may be billed."
    )


def usage_label(run):
    """Format input and output token usage, preserving unknown values."""
    def format_count(value):
        if type(value) is int and value >= 0:
            return f"{value:,}"
        return "—"

    input_count = format_count(run.get("input"))
    output_count = format_count(run.get("output"))
    return f"{input_count} in · {output_count} out"


def run_total_label(run):
    """Keep the cumulative run count separate from the latest call."""
    total = run.get("run_tokens")
    if type(total) is int and total >= 0:
        return f"Run total · {total:,} tokens"
    return "Run total · —"


def reported_cost_label(run):
    """Show six decimal places for the provider's reported USD amount."""
    return format_cost_micros(run.get("cost_usd_micros"))


def format_cost_micros(micros: int | None) -> str:
    """Keep reported zero distinct from an unavailable amount."""
    if type(micros) is not int or micros < 0:
        return "—"
    dollars, fraction = divmod(micros, 1_000_000)
    return f"${dollars:,}.{fraction:06d}"


def chat_usage_text(totals):
    if not totals:
        return "No retained runs in this chat. Unsent requests are excluded."
    lines = []
    for provider, usage in sorted(totals.items()):
        tokens = f"{usage.tokens:,}" if usage.token_reports else "—"
        cost = format_cost_micros(usage.cost_micros if usage.cost_reports else None)
        lines.extend([
            provider,
            f"Runs · {usage.runs:,}   Workers included · {usage.workers:,}",
            f"Tokens · {tokens} ({usage.token_reports:,} of {usage.runs:,} reported)",
            f"Estimated USD · {cost} ({usage.cost_reports:,} of {usage.runs:,} reported)",
            "",
        ])
    lines.append(
        "Local snapshot of retained runs. Unsent requests are excluded. "
        "A dash means unavailable. Active or interrupted runs may have partial figures. "
        "Reopen to refresh."
    )
    return "\n".join(lines)


def usage_subset_label(run):
    """Label known subsets without adding them to the main token counters."""
    parts = []
    cached = run.get("cached_input")
    reasoning = run.get("reasoning_output")
    if type(cached) is int and cached >= 0:
        parts.append(f"{cached:,} cached included in input")
    if type(reasoning) is int and reasoning >= 0:
        parts.append(f"{reasoning:,} reasoning included in output")
    return " · ".join(parts)


def context_window_label(run):
    """Compare the latest reported input with its model window."""
    window = run.get("context_window")
    count = run.get("input")
    if type(window) is not int or window <= 0 or type(count) is not int or count < 0:
        return ""
    if count > window:
        return f"Last input exceeded the reported {window:,}-token context window"
    percent = count * 100 // window
    share = "<1%" if count and not percent else f"{percent}%"
    return f"Last input · {share} of {window:,}-token context window"


def usage_tooltip(run):
    """Explain the scope of the latest reported usage without estimating cost."""
    parts = [usage_label(run), run_total_label(run)]
    subsets = usage_subset_label(run)
    if subsets:
        parts.append(subsets)
    window = context_window_label(run)
    if window:
        parts.append(window)
        parts.append("Compaction and subsequent updates can change the space available for the next call.")
    parts.append("Latest provider-reported counters. Included subsets are not additional tokens.")
    return "\n".join(parts)


def text_color(palette, first, second, ratio):
    """Blend two application palette roles with the given foreground weight."""
    primary = palette.color(first)
    background = palette.color(second)
    channels = []
    for foreground_channel, background_channel in zip(
        primary.getRgb()[:3],
        background.getRgb()[:3],
    ):
        channels.append(round(foreground_channel * ratio + background_channel * (1 - ratio)))
    return QColor(*channels).name()


class AgentsSurface(QWidget):
    """Apply the application palette to chat and dashboard chrome."""

    def __init__(self):
        super().__init__()
        self.setObjectName("agentsSurface")
        palette = self.palette()
        text = QPalette.ColorRole.WindowText
        background = QPalette.ColorRole.Window
        muted = text_color(palette, text, background, 0.74)
        border = text_color(palette, text, background, 0.24)
        panel = text_color(palette, text, background, 0.045)
        active = palette.color(QPalette.ColorRole.Highlight).name()
        on_active = palette.color(QPalette.ColorRole.HighlightedText).name()
        self.setStyleSheet(f"""
            QWidget#agentsSurface {{ background: palette(window); }}
            QWidget#agentsSurface[chat="true"] {{ background: palette(base); }}
            QWidget#navigation {{ background: {panel}; border-radius: 10px; }}
            QWidget#navigation QListWidget {{
                background: transparent;
                border-color: transparent;
            }}
            QWidget#navigation QListWidget::item {{ padding: 9px; border-radius: 8px; }}
            QWidget#navigation QListWidget::item:selected {{
                background: {text_color(palette, text, background, 0.12)};
                color: palette(window-text);
            }}
            QWidget#navigation QListWidget:focus {{ border-color: {active}; }}
            QWidget#messageBox {{
                background: palette(base);
                border: 1px solid {border};
                border-radius: 18px;
            }}
            QTextBrowser#chatHistory, QPlainTextEdit#draft {{
                background: palette(base);
                border: 1px solid transparent;
                font-size: 15px;
            }}
            QTextBrowser#chatHistory:focus {{ border-color: {active}; }}
            QLabel#chatGreeting {{ font-size: 23px; font-weight: 600; color: palette(text); }}
            QPushButton#chatControl, QWidget#messageBox QPushButton,
            QWidget#messageBox QComboBox, QWidget#messageBox QLineEdit {{
                background: transparent;
                color: palette(text);
                border: 1px solid transparent;
                border-radius: 9px;
                padding: 2px 6px;
            }}
            QWidget#messageBox QPushButton#primary {{
                background: {active};
                color: {on_active};
                padding: 3px 16px;
                border-radius: 15px;
            }}
            QPushButton#chatControl::menu-indicator, QPushButton#chatContext::menu-indicator {{
                image: none;
                width: 0;
                height: 0;
            }}
            QPushButton#chatControl:hover, QPushButton#chatControl:checked,
            QWidget#messageBox QPushButton:hover, QWidget#messageBox QComboBox:hover {{
                background: {panel};
            }}
            QWidget#messageBox QPushButton#primary:disabled,
            QWidget#messageBox QPushButton:disabled, QWidget#messageBox QComboBox:disabled,
            QWidget#messageBox QLineEdit:disabled {{ color: {muted}; background: {panel}; }}
            QPushButton#chatControl:focus, QWidget#messageBox QPushButton:focus,
            QWidget#messageBox QComboBox:focus, QWidget#messageBox QLineEdit:focus {{
                border-color: {active};
            }}
            QLabel#surfaceTitle {{ font-size: 20px; font-weight: 700; }}
            QLabel#threadTitle {{ font-size: 17px; font-weight: 650; }}
            QLabel#muted {{ color: {muted}; }}
            QLabel#error {{ color: {muted}; font-weight: 600; }}
            QLineEdit, QComboBox, QPlainTextEdit, QTextBrowser, QListWidget,
            QTreeWidget {{
                border: 1px solid {border};
                border-radius: 6px;
                background: palette(base);
            }}
            QLineEdit, QComboBox {{ min-height: 24px; padding: 3px 7px; }}
            QPlainTextEdit {{ padding: 5px; }}
            QTextBrowser {{ padding: 3px; }}
            QListWidget::item {{ padding: 7px 5px; }}
            QTreeWidget::item {{ padding: 5px 3px; }}
            QPushButton {{
                border: 1px solid {border};
                border-radius: 6px;
                min-height: 25px;
                padding: 3px 10px;
                background: palette(button);
            }}
            QPushButton#primary {{
                background: {active};
                color: {on_active};
                font-weight: 600;
            }}
            QPushButton:hover {{ border-color: {active}; }}
            QPushButton:checked {{ border-color: {active}; background: {panel}; }}
            QPushButton:disabled, QPushButton#primary:disabled {{
                background: {panel};
                color: {muted};
            }}
            QLineEdit:focus, QComboBox:focus, QPlainTextEdit:focus, QTextBrowser:focus,
            QListWidget:focus, QTreeWidget:focus, QPushButton:focus {{
                border: 1px solid {active};
            }}
        """)
