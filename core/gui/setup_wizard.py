"""First-run setup wizard: connect to Plex, pick libraries and modules, set up automation.

Opens automatically when no server is configured, and can be re-run any time
from Settings → Server. Nothing is saved until the user clicks Finish.
"""

from __future__ import annotations

import html
import threading
from dataclasses import replace

from PySide6 import QtCore, QtGui, QtWidgets
from PySide6.QtCore import Qt

from .. import config
from ..config import Config
from ..editions import format_title
from ..plex import PlexClient
from ..net import webhook_url
from . import theme
from .settings_dialog import SettingsDialog
from .widgets import MODULE_INFO

PLEX_TOKEN_HELP_URL = "https://support.plex.tv/articles/204059436-finding-an-authentication-token-x-plex-token/"
PLEX_WEBHOOK_HELP_URL = "https://support.plex.tv/articles/115002267687-webhooks/"

# (label, modules, description)
STARTER_PRESETS = [
    ("Essentials", ["Cut", "Release"],
     "Special cuts and boutique labels, e.g. Director's Cut · Criterion"),
    ("Home theater", ["Resolution", "DynamicRange", "AudioCodec", "AudioChannels"],
     "Picture and sound quality at a glance"),
    ("Collector", ["Release", "Cut", "Source", "Resolution"],
     "Label, cut, source and resolution together"),
    ("Film buff", ["Cut", "Rating", "Country"],
     "Cut, Letterboxd rating and country of origin"),
]


def normalize_address(text: str) -> str:
    """Accept "192.168.1.5:32400" as well as a full URL; add http:// and drop trailing slashes."""
    text = text.strip().rstrip("/")
    if text and "://" not in text:
        text = "http://" + text
    return text


def _hint(text: str, rich: bool = False) -> QtWidgets.QLabel:
    label = QtWidgets.QLabel(text)
    label.setObjectName("Hint")
    label.setWordWrap(True)
    if rich:
        label.setTextFormat(Qt.RichText)
        label.setOpenExternalLinks(True)
    return label


class _ProbeSignals(QtCore.QObject):
    done = QtCore.Signal(int, bool, object)  # generation, ok, (server name, libraries) | error text


# ---- Pages -------------------------------------------------------------------------

class WelcomePage(QtWidgets.QWizardPage):
    def __init__(self, first_run: bool):
        super().__init__()
        self.setTitle("Welcome to Edition Manager" if first_run else "Setup wizard")
        self.setSubTitle("Let's get your Plex library tagged in a few quick steps.")
        layout = QtWidgets.QVBoxLayout(self)
        layout.setSpacing(12)
        intro = QtWidgets.QLabel(
            "Edition Manager writes an <b>edition title</b> under each movie in Plex — things like "
            "<i>Director's Cut</i>, <i>4K · Dolby Vision</i> or <i>Criterion</i> — built from your "
            "files and Plex's metadata.")
        intro.setWordWrap(True)
        intro.setTextFormat(Qt.RichText)
        layout.addWidget(intro)
        layout.addWidget(QtWidgets.QLabel("<b>You'll need:</b>"))
        layout.addWidget(_hint(
            "•  Your Plex server address, e.g. <code>http://192.168.1.10:32400</code><br>"
            f"•  Your Plex token — <a href=\"{PLEX_TOKEN_HELP_URL}\">how to find your Plex token</a>",
            rich=True))
        layout.addWidget(_hint(
            "Nothing changes in Plex until you choose to process your movies, and every bulk run "
            "can be undone."))
        layout.addStretch(1)


class ServerPage(QtWidgets.QWizardPage):
    def __init__(self, cfg: Config):
        super().__init__()
        self.setTitle("Connect to your Plex server")
        self.setSubTitle("Enter your server address and token, then test the connection.")
        self.libraries: list[str] = []
        self.server_name = ""
        self._verified = False
        self._generation = 0
        self._signals = _ProbeSignals()
        self._signals.done.connect(self._on_probe_done)

        form = QtWidgets.QFormLayout(self)
        form.setHorizontalSpacing(14)
        form.setVerticalSpacing(10)
        address = cfg.address if cfg.address != config.PLACEHOLDER_ADDRESS else ""
        self.address = QtWidgets.QLineEdit(address)
        self.address.setPlaceholderText("http://192.168.1.10:32400")
        form.addRow("Server address", self.address)

        token_row = QtWidgets.QHBoxLayout()
        self.token = QtWidgets.QLineEdit(cfg.token)
        self.token.setEchoMode(QtWidgets.QLineEdit.Password)
        self.token.setPlaceholderText("Your X-Plex-Token")
        show = QtWidgets.QPushButton("Show")
        show.setObjectName("Outlined")
        show.setCheckable(True)
        show.setFixedWidth(64)
        show.toggled.connect(lambda on: (
            self.token.setEchoMode(QtWidgets.QLineEdit.Normal if on else QtWidgets.QLineEdit.Password),
            show.setText("Hide" if on else "Show")))
        token_row.addWidget(self.token, 1)
        token_row.addWidget(show)
        form.addRow("Plex token", token_row)
        form.addRow("", _hint(f'<a href="{PLEX_TOKEN_HELP_URL}">Where do I find my Plex token?</a>', rich=True))

        test_row = QtWidgets.QHBoxLayout()
        self.btn_test = QtWidgets.QPushButton("Test Connection")
        self.btn_test.setObjectName("Primary")
        self.btn_test.clicked.connect(self._test)
        self.status = QtWidgets.QLabel("")
        self.status.setWordWrap(True)
        test_row.addWidget(self.btn_test)
        test_row.addWidget(self.status, 1)
        form.addRow("", test_row)
        form.addRow("", _hint("A successful test is required to continue."))

        for edit in (self.address, self.token):
            edit.textChanged.connect(self._invalidate)
            edit.returnPressed.connect(self._test)

    def _invalidate(self) -> None:
        if self._verified:
            self._verified = False
            self._set_status("", None)
            self.completeChanged.emit()

    def _set_status(self, text: str, color: str | None) -> None:
        self.status.setText(text)
        self.status.setStyleSheet(f"color: {color}; font-weight: 600;" if color else "")

    def _test(self) -> None:
        base, token = normalize_address(self.address.text()), self.token.text().strip()
        if not base or not token:
            self._set_status("Enter both the address and the token.", theme.current.danger)
            return
        self._generation += 1
        generation = self._generation
        self.btn_test.setEnabled(False)
        self._set_status("Testing…", theme.current.warning)

        def _work():
            ok, result = SettingsDialog._probe_server(base, {"X-Plex-Token": token, "Accept": "application/json"})
            if ok:
                try:
                    name = PlexClient(base, token).server_name()
                except Exception:
                    name = base
                result = (name, result)
            try:
                self._signals.done.emit(generation, ok, result)
            except RuntimeError:
                pass  # wizard closed while testing

        threading.Thread(target=_work, daemon=True).start()

    @QtCore.Slot(int, bool, object)
    def _on_probe_done(self, generation: int, ok: bool, result) -> None:
        if generation != self._generation:
            return
        self.btn_test.setEnabled(True)
        if not ok:
            self._set_status(f"✗ {result}", theme.current.danger)
            return
        self.server_name, self.libraries = result
        self.address.blockSignals(True)
        self.address.setText(normalize_address(self.address.text()))
        self.address.blockSignals(False)
        self._verified = True
        n = len(self.libraries)
        self._set_status(f"✓ Connected to {self.server_name} · {n} movie librar{'y' if n == 1 else 'ies'}",
                         theme.current.success)
        self.completeChanged.emit()

    def isComplete(self) -> bool:
        return self._verified


class LibrariesPage(QtWidgets.QWizardPage):
    def __init__(self, cfg: Config, server: ServerPage):
        super().__init__()
        self.setTitle("Choose libraries")
        self.setSubTitle("Checked libraries will get edition titles. Uncheck any you want left alone.")
        self._cfg = cfg
        self._server = server
        layout = QtWidgets.QVBoxLayout(self)
        self.list = QtWidgets.QListWidget()
        self.list.setSelectionMode(QtWidgets.QAbstractItemView.NoSelection)
        layout.addWidget(self.list, 1)
        self.empty = _hint("No movie libraries were found on this server.")
        layout.addWidget(self.empty)

    def initializePage(self) -> None:
        self.list.clear()
        for name in self._server.libraries:
            item = QtWidgets.QListWidgetItem(name)
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
            item.setCheckState(Qt.Unchecked if name in self._cfg.skip_libraries else Qt.Checked)
            self.list.addItem(item)
        self.empty.setVisible(self.list.count() == 0)

    def skipped(self) -> set[str]:
        return {self.list.item(i).text() for i in range(self.list.count())
                if self.list.item(i).checkState() != Qt.Checked}


class ModulesPage(QtWidgets.QWizardPage):
    def __init__(self, cfg: Config):
        super().__init__()
        self.setTitle("What should the edition titles show?")
        self.setSubTitle("Pick a starting point. You can fine-tune the modules and their order in Settings later.")
        self._cfg = cfg
        layout = QtWidgets.QVBoxLayout(self)
        layout.setSpacing(8)
        self.group = QtWidgets.QButtonGroup(self)
        self.options: list[list[str]] = []

        presets = list(STARTER_PRESETS)
        if cfg.modules and all(cfg.modules != modules for _, modules, _ in presets):
            presets.insert(0, ("Keep my current modules", list(cfg.modules), ", ".join(cfg.modules)))
        for index, (label, modules, description) in enumerate(presets):
            radio = QtWidgets.QRadioButton(label)
            radio.setStyleSheet("font-weight: 600;")
            self.group.addButton(radio, index)
            self.options.append(modules)
            layout.addWidget(radio)
            desc = _hint(description)
            desc.setContentsMargins(26, 0, 0, 6)
            layout.addWidget(desc)
            if modules == cfg.modules:
                radio.setChecked(True)
        if self.group.checkedId() < 0:
            self.group.button(0).setChecked(True)

        layout.addSpacing(6)
        self.preview = QtWidgets.QLabel()
        self.preview.setObjectName("Preview")
        self.preview.setWordWrap(True)
        self.preview.setTextFormat(Qt.PlainText)
        layout.addWidget(QtWidgets.QLabel("Example edition title:"))
        layout.addWidget(self.preview)
        layout.addStretch(1)
        self.group.idToggled.connect(lambda *_: self._update_preview())
        self._update_preview()

    def modules(self) -> list[str]:
        return self.options[max(0, self.group.checkedId())]

    def _update_preview(self) -> None:
        modules = self.modules()
        examples = {m: MODULE_INFO[m][1] for m in modules if m in MODULE_INFO}
        self.preview.setText(format_title(examples, replace(self._cfg, modules=modules, template_format="auto")))


class AutomationPage(QtWidgets.QWizardPage):
    def __init__(self, cfg: Config):
        super().__init__()
        self.setTitle("Keep things up to date (optional)")
        self.setSubTitle("Both options work while Edition Manager is running, including minimized to the tray.")
        self._cfg = cfg
        layout = QtWidgets.QVBoxLayout(self)
        layout.setSpacing(10)

        self.schedule = QtWidgets.QCheckBox("Process my library automatically every night at 3:00 AM")
        self.schedule.setChecked(cfg.scheduler_enabled)
        layout.addWidget(self.schedule)
        layout.addWidget(_hint("Only movies whose edition title needs to change are written. "
                               "You can pick a different time in Settings → Scheduler."))
        layout.addSpacing(8)

        self.webhook = QtWidgets.QCheckBox("Tag new movies as soon as Plex adds them (webhook)")
        self.webhook.setChecked(cfg.webhook_enabled)
        layout.addWidget(self.webhook)
        self.webhook_box = QtWidgets.QWidget()
        box = QtWidgets.QVBoxLayout(self.webhook_box)
        box.setContentsMargins(26, 0, 0, 0)
        box.addWidget(_hint(
            "Add this URL in Plex Web → Settings → Webhooks (requires Plex Pass). It contains a secret "
            "so only your Plex server can use it — treat it like a password. "
            f'<a href="{PLEX_WEBHOOK_HELP_URL}">About Plex webhooks</a>', rich=True))
        url_row = QtWidgets.QHBoxLayout()
        self.url = QtWidgets.QLineEdit()
        self.url.setReadOnly(True)
        copy = QtWidgets.QPushButton("Copy")
        copy.setObjectName("Outlined")
        copy.clicked.connect(lambda: QtGui.QGuiApplication.clipboard().setText(self.url.text()))
        url_row.addWidget(self.url, 1)
        url_row.addWidget(copy)
        box.addLayout(url_row)
        layout.addWidget(self.webhook_box)
        layout.addStretch(1)

        self.secret = cfg.webhook_secret
        self.webhook.toggled.connect(self._update_webhook)
        self._update_webhook()

    def _update_webhook(self) -> None:
        on = self.webhook.isChecked()
        if on and not self.secret:
            self.secret = config.new_webhook_secret()
        self.webhook_box.setVisible(on)
        self.url.setText(webhook_url(replace(self._cfg, webhook_secret=self.secret)))


class FinishPage(QtWidgets.QWizardPage):
    def __init__(self, wizard: "SetupWizard"):
        super().__init__()
        self.setTitle("You're all set")
        self.setSubTitle("Review your choices, then click Finish to save them.")
        self._wizard = wizard
        layout = QtWidgets.QVBoxLayout(self)
        layout.setSpacing(10)
        self.summary = QtWidgets.QLabel()
        self.summary.setTextFormat(Qt.RichText)
        self.summary.setWordWrap(True)
        layout.addWidget(self.summary)
        layout.addSpacing(6)
        self.backup = QtWidgets.QCheckBox("Back up my current edition titles now (recommended)")
        self.backup.setChecked(True)
        self.process = QtWidgets.QCheckBox("Process all movies now")
        layout.addWidget(self.backup)
        layout.addWidget(self.process)
        layout.addWidget(_hint("Processing creates an undo snapshot first, so you can revert with "
                               "Undo Last Run on the main screen."))
        layout.addStretch(1)

    def initializePage(self) -> None:
        w = self._wizard
        libs = w.server_page.libraries
        skipped = w.libraries_page.skipped()
        included = [lib for lib in libs if lib not in skipped]
        automation = []
        if w.automation_page.schedule.isChecked():
            automation.append("nightly processing")
        if w.automation_page.webhook.isChecked():
            automation.append("webhook for new movies")
        rows = [
            ("Server", w.server_page.server_name),
            ("Libraries", ", ".join(included) if included else "none selected"),
            ("Modules", ", ".join(w.modules_page.modules())),
            ("Automation", ", ".join(automation) if automation else "off (run manually)"),
        ]
        self.summary.setText("<table cellspacing='6'>" + "".join(
            f"<tr><td><b>{label}</b></td><td>{html.escape(value)}</td></tr>"
            for label, value in rows) + "</table>")


# ---- Wizard ------------------------------------------------------------------------

class SetupWizard(QtWidgets.QWizard):
    def __init__(self, parent=None, first_run: bool = True):
        super().__init__(parent)
        self.setWindowTitle("Edition Manager Setup")
        self.setWizardStyle(QtWidgets.QWizard.ModernStyle)
        self.setOption(QtWidgets.QWizard.NoBackButtonOnStartPage, True)
        self.resize(720, 560)
        self.setMinimumSize(640, 500)
        self.cfg = config.load()

        self.server_page = ServerPage(self.cfg)
        self.libraries_page = LibrariesPage(self.cfg, self.server_page)
        self.modules_page = ModulesPage(self.cfg)
        self.automation_page = AutomationPage(self.cfg)
        self.finish_page = FinishPage(self)
        for page in (WelcomePage(first_run), self.server_page, self.libraries_page,
                     self.modules_page, self.automation_page, self.finish_page):
            self.addPage(page)

        self.run_backup = False
        self.run_process = False

    def accept(self) -> None:
        cfg = config.load()  # start from what's on disk so unrelated settings are kept
        cfg.address = normalize_address(self.server_page.address.text())
        cfg.token = self.server_page.token.text().strip()
        cfg.skip_libraries = self.libraries_page.skipped()
        cfg.modules = self.modules_page.modules()
        cfg.template_format = cfg.template_format if cfg.modules == self.cfg.modules else "auto"
        automation = self.automation_page
        if automation.schedule.isChecked() and not cfg.scheduler_enabled:
            cfg.scheduler_cron = "0 3 * * *"
        cfg.scheduler_enabled = automation.schedule.isChecked()
        cfg.webhook_enabled = automation.webhook.isChecked()
        if automation.secret:
            cfg.webhook_secret = automation.secret
        config.save(cfg)

        self.run_backup = self.finish_page.backup.isChecked()
        self.run_process = self.finish_page.process.isChecked()
        super().accept()
