"""Startup dialog: subject, session number and, if wanted, a session file to start from."""

import json
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QRegularExpression
from PySide6.QtGui import QRegularExpressionValidator
from PySide6.QtWidgets import (QDialog, QFileDialog, QFormLayout, QHBoxLayout, QLabel, QLineEdit,
                               QPushButton, QSpinBox)

EMPTY = "Nothing: an empty timeline"


@dataclass
class SessionInfo:
    subject_name: str               # "sub-01"
    session_number: int
    load: Path | None = None        # the session file to start from (a design, or a session script), if any


class SessionDialog(QDialog):
    def __init__(self, data_root: Path, patterns: str = "*.json"):
        """`patterns`: the session files there are ("*.json *.sh": session scripts too)."""
        super().__init__(windowTitle="New session", minimumWidth=460)
        self.data_root, self.patterns, self.load = Path(data_root), patterns, None
        self.subject = QLineEdit(placeholderText="01")
        self.subject.setValidator(QRegularExpressionValidator(QRegularExpression("[A-Za-z0-9]*")))  # BIDS label
        self.number = QSpinBox(minimum=1, maximum=99, prefix="ses-")
        self.number.textFromValue = lambda v: f"{v:02d}"
        scripts = " or its session script (.sh)" if ".sh" in patterns else ""
        load = QPushButton("Load session…", clicked=self.browse,
                           toolTip=f"Optional: start from a session's file, its design (.json){scripts},\n"
                                   "for example the one saved at the end of the previous session.")
        self.chosen = QLabel(EMPTY, objectName="hint")
        self.clear = QPushButton("Clear", clicked=lambda: self.choose(None), visible=False)
        self.message = QLabel(wordWrap=True)
        self.ok = QPushButton("Continue", objectName="primary", default=True, clicked=self.accept)

        subject_row, file_row, buttons = QHBoxLayout(), QHBoxLayout(), QHBoxLayout()
        subject_row.addWidget(QLabel("sub-", objectName="hint"))
        subject_row.addWidget(self.subject)
        file_row.addWidget(load)
        file_row.addWidget(self.chosen, 1)
        file_row.addWidget(self.clear)
        buttons.addStretch()
        buttons.addWidget(QPushButton("Cancel", clicked=self.reject))
        buttons.addWidget(self.ok)
        form = QFormLayout(self)
        form.addRow("Subject", subject_row)
        form.addRow("Session", self.number)
        form.addRow("Start from", file_row)
        form.addRow(self.message)
        form.addRow(buttons)
        for field in (self.subject.textChanged, self.number.valueChanged):
            field.connect(self.validate)
        self.validate()

    def validate(self) -> bool:
        level, text = self.check()
        self.message.setText(text)
        self.message.setProperty("level", level)
        self.message.style().polish(self.message)       # re-apply the style for the new level
        self.ok.setEnabled(level != "error")
        return level != "error"

    def check(self) -> tuple[str | None, str]:
        """(level, message): an "error" blocks Continue, a "warning" does not."""
        if not self.subject.text():
            return "error", "Enter a subject label, for example 01."
        name, n = f"sub-{self.subject.text()}", self.number.value()
        if self.load is not None:
            if not self.load.is_file():
                return "error", f"{self.load.name} is no longer there: load another, or clear it."
            if self.load.suffix == ".json":
                try:
                    design = json.loads(self.load.read_text(encoding="utf-8"))
                except (OSError, ValueError) as exc:
                    return "error", f"{self.load.name} cannot be read as JSON: {exc}"
                if isinstance(design, dict) and design.get("subject_name", name) != name:
                    return "warning", f"{self.load.name} belongs to {design['subject_name']}."
        if (self.data_root / name / f"ses-{n:02d}").exists():
            return "warning", "This session folder already exists: its files may be overwritten."
        return None, ""

    def browse(self):
        folder = self.data_root / f"sub-{self.subject.text()}"
        path, _ = QFileDialog.getOpenFileName(self, "Load session", str(folder if folder.is_dir() else self.data_root),
                                              f"Session file ({self.patterns})")
        if path:
            self.choose(Path(path))

    def choose(self, path: Path | None):
        """The session file to start from (None: none)."""
        self.load = path
        self.chosen.setText(path.name if path else EMPTY)
        self.chosen.setToolTip(str(path) if path else "")
        self.clear.setVisible(path is not None)
        self.validate()

    def accept(self):
        if self.validate():
            super().accept()

    def info(self) -> SessionInfo:
        return SessionInfo(f"sub-{self.subject.text()}", self.number.value(), self.load)