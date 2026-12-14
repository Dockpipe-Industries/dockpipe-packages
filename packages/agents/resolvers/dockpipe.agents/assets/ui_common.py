"""Shared Qt controls and presentation for the Agents surfaces."""

import os
import re
import sqlite3

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import QLabel, QWidget


BACKEND_ERRORS = (OSError, ValueError, sqlite3.Error)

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
    "unknown": "Interrupted",
}


def request_host_focus():
    """Request a focus change for this launch without sending keys or chat data."""
    launch = os.environ.get("DOCKPIPE_SURFACE_LAUNCH_ID", "")
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", launch):
        return
    print(f"::dockpipe-focus::{launch}", flush=True)


def plain_label(text="", name=""):
    """Create a label that always displays its content literally."""
    label = QLabel(text)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setObjectName(name)
    return label


def provider_name(providers, provider_id):
    """Return the configured provider name or the stored identifier."""
    provider = providers.get(provider_id, {})
    return provider.get("name") or provider_id or "No provider"


def status_label(status):
    """Translate a run state into a label for the shared UI."""
    return STATUS_LABELS.get(status, "Unknown")


def worker_label(record):
    number = record.get("worker_number")
    return f"Worker {number}" if number else "Worker"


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


def reported_cost_label(run):
    """Show six decimal places for the provider's reported USD amount."""
    micros = run.get("cost_usd_micros")
    if type(micros) is not int or micros < 0:
        return "—"
    dollars, fraction = divmod(micros, 1_000_000)
    return f"${dollars:,}.{fraction:06d}"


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
    parts = [usage_label(run)]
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
