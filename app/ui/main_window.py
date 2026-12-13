"""
Main Window
Persistent V-tab bar — each tab independently tracks its own screen —
with the error badge and a clock / salesperson box at its right end.
"""
import logging
from datetime import datetime

from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMessageBox,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from app.constants import (
    SPACING_XS,
    TAB_BAR_MAX_HEIGHT,
    TAB_BAR_MIN_HEIGHT,
)
from app.constants.screens import SCREENS
from app.constants.sizes import MAIN_WINDOW_SIZE
from app.core.backup.backup_service import KIND_DAILY, BackupService
from app.core.backup.backup_worker import BackupWorker
from app.core.database import get_session
from app.core.erp.erp_worker import InvoiceSendWorker
from app.core import update_service
from app.core.settings_service import SettingsService
from app.ui.client_screen import ClientScreen
from app.ui.customer_display import CustomerDisplay
from app.ui.dialogs.step_worker import StepWorker
from app.ui.inventory_screen import InventoryScreen
from app.ui.pos_screen import TABS, POSScreen
from app.ui.reports_screen import ReportsScreen
from app.ui.settings_screen import SettingsScreen
from app.ui.widgets.error_badge import ErrorBadge
from app.utils.error_handling import pause_logging
from app.utils.utils import TicketTab

MAX_VTABS = TABS  # one source of truth: POSScreen keeps a state slot per V-tab

# Checked every minute whether the daily (noon) backup is due — see
# BackupService.daily_backup_due(). Polling rather than one timer aimed at
# noon keeps it right across sleep/hibernate and clock changes, and catches
# up when the POS is started after noon. The check only lists one folder.
BACKUP_CHECK_INTERVAL_MS = 60_000

# Look for a new release this long after startup, so the first sale isn't slowed down.
UPDATE_CHECK_DELAY_MS = 30_000

logger = logging.getLogger(__name__)


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("SKBC")
        self.setFixedSize(*MAIN_WINDOW_SIZE)

        self._active_vtab = 1
        # Per V-tab: which QStackedWidget index (screen) was last active
        self._vtab_screen = {i: SCREENS["pos"] for i in range(1, MAX_VTABS + 1)}
        self._salesperson_name = ""  # "Cashier name" / "Admin", shown top right
        self._rf_cn_mode = False     # active POS ticket is in refund / credit-note mode

        self._backup_worker = None
        self._update_worker = None

        self._build_ui()
        self._start_clock()
        self._start_backup_schedule()
        self._start_update_check()

    def _build_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # ── Persistent V-tab bar (+ error badge, clock / salesperson box) ────
        tab_bar = QWidget()
        tab_bar.setObjectName("vtabBar")
        tab_bar.setMaximumHeight(TAB_BAR_MAX_HEIGHT)
        tbl = QHBoxLayout(tab_bar)
        tbl.setContentsMargins(8, 2, 8, 2)
        tbl.setSpacing(SPACING_XS)

        self._vtab_group = QButtonGroup(self)
        self._vtab_group.setExclusive(True)
        self._vtab_buttons: dict[int, TicketTab] = {}
        for i in range(1, MAX_VTABS + 1):
            btn = TicketTab(i)
            btn.clicked.connect(lambda _, idx=i: self._switch_vtab(idx))
            self._vtab_group.addButton(btn)
            self._vtab_buttons[i] = btn
            tbl.addWidget(btn, stretch=1)

        self._vtab_buttons[1].setChecked(True)

        self.error_badge = ErrorBadge()
        self.error_badge.clicked.connect(self._open_logs)
        tbl.addWidget(self.error_badge)

        clock_frame = QFrame()
        clock_frame.setObjectName("clockFrame")
        info_col = QVBoxLayout(clock_frame)
        info_col.setContentsMargins(0, 0, 0, 0)
        info_col.setSpacing(0)
        self.clock_label = QLabel()
        self.clock_label.setObjectName("clockLabel")
        self.clock_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.salesperson_label = QLabel()
        self.salesperson_label.setObjectName("cashierLabel")
        self.salesperson_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        info_col.addWidget(self.clock_label)
        info_col.addWidget(self.salesperson_label)
        tbl.addWidget(clock_frame)

        # Never let the bar be squeezed below what its buttons need (QSS
        # min-height + padding + border, not just VTAB_BUTTON_HEIGHT). A screen
        # in the stack below (Settings) asks for more height than the window
        # has, and the layout used to take the shortfall from this bar, so the
        # stack was drawn over the bottom of the V-tab buttons.
        tab_bar.setMinimumHeight(max(TAB_BAR_MIN_HEIGHT, tab_bar.sizeHint().height()))

        root.addWidget(tab_bar)

        # Thin separator line between tab bar and content
        sep = QFrame()
        sep.setFrameShape(QFrame.Shape.HLine)
        sep.setObjectName("sidebarDivider")
        root.addWidget(sep)

        # ── Stacked content area ──────────────────────────────────────────────
        self.stack = QStackedWidget()
        self.pos_screen       = POSScreen()             # index 0
        self.inventory_screen = InventoryScreen()       # index 1
        self.client_screen    = ClientScreen()          # index 2
        self.settings_screen  = SettingsScreen()        # index 3
        self.reports_screen   = ReportsScreen()         # index 4

        self.stack.addWidget(self.pos_screen)
        self.stack.addWidget(self.inventory_screen)
        self.stack.addWidget(self.client_screen)
        self.stack.addWidget(self.settings_screen)
        self.stack.addWidget(self.reports_screen)

        self.settings_screen.settings_saved.connect(self._refresh_salesperson)
        self.settings_screen.settings_saved.connect(self.pos_screen.reload_shortcuts)
        self.pos_screen.navigate.connect(self._navigate)
        self.settings_screen.salesperson_changed.connect(self._set_salesperson)
        self.settings_screen.admin_changed.connect(self.pos_screen.set_admin)
        self.settings_screen.rf_cn_requested.connect(self._toggle_rf_cn)
        self.pos_screen.rf_cn_mode_changed.connect(self._set_rf_cn_mode)
        self.pos_screen.tab_updated.connect(self._on_tab_updated)
        self.pos_screen.emit_all_tab_amounts()  # show carts recovered from a crash/close
        self.pos_screen.emit_rf_cn_mode()
        self.client_screen.navigate.connect(self._navigate)
        self.inventory_screen.navigate.connect(self._navigate)
        self.reports_screen.navigate.connect(self._navigate)
        self.settings_screen.navigate.connect(self._navigate)

        self.client_screen.selected_client.connect(self.pos_screen.set_client)
        self.inventory_screen.selected_product.connect(self.pos_screen.add_product_by_id)
        self.reports_screen.sale_selected.connect(self._show_sale)
        # Before the update offer, which may close the POS.
        self.reports_screen.z_report_closed.connect(self.pos_screen.clear_finished_tabs)
        self.reports_screen.z_report_closed.connect(self._offer_update)
        self.settings_screen.update_check_requested.connect(self._fetch_update)
        self.settings_screen.update_now_requested.connect(self._update_now)

        # ── Customer display: mirrors the active POS ticket in its own window ──
        self.customer_display = CustomerDisplay(self)
        self.pos_screen.display_changed.connect(self.customer_display.update_ticket)
        self.pos_screen.emit_display()
        self.settings_screen.customer_display_requested.connect(
            lambda: self.customer_display.toggle(self)
        )
        self.settings_screen.settings_saved.connect(self.customer_display.reload_size)
        # Monitors plugged in / unplugged while running: see _on_screen_added/_removed.
        QApplication.instance().screenAdded.connect(self._on_screen_added)
        QApplication.instance().screenRemoved.connect(self._on_screen_removed)

        root.addWidget(self.stack, stretch=1)

        # Initialize to POS screen, tab 1
        self.stack.setCurrentIndex(SCREENS["pos"])
        self._refresh_salesperson()

    def showEvent(self, event):
        """Open the customer display on a second monitor, if one is connected"""
        super().showEvent(event)
        if not self.customer_display.isVisible():
            self._open_customer_display()

    def _open_customer_display(self):
        screen = CustomerDisplay.secondary_screen(self)
        if screen is not None:
            self.customer_display.show_on(screen)

    def _on_screen_added(self, _screen):
        """A monitor was connected (e.g. the customer screen switched on after
        the POS started): open the display on it. Also moves a display opened
        as a normal window on the main screen (no second monitor at the time)."""
        if not self.isVisible():
            return  # showEvent does it once the main window appears
        display = self.customer_display
        if display.isVisible() and display.screen() is not self.screen():
            return  # already on a monitor of its own
        self._open_customer_display()

    def _on_screen_removed(self, screen):
        """A monitor was disconnected. Qt emits this before moving that screen's
        windows to another one, so hide the display now rather than let it land
        full screen over the POS. _on_screen_added brings it back."""
        if self.customer_display.isVisible() and self.customer_display.screen() is screen:
            self.customer_display.hide()

    # ── Salesperson ───────────────────────────────────────────────────────────

    def _refresh_salesperson(self):
        if self.settings_screen.is_admin:
            return  # saving settings in admin mode mustn't show the cashier's name
        with get_session() as session:
            name = SettingsService.get(session, "cashier_name", "Cashier")
        self._set_salesperson(name)

    def _set_salesperson(self, name: str):
        self._salesperson_name = name
        self._render_salesperson()

    def _set_rf_cn_mode(self, active: bool):
        self._rf_cn_mode = active
        pause_logging(active)
        self._render_salesperson()

    def _render_salesperson(self):
        suffix = " (RF / CN)" if self._rf_cn_mode else ""
        self.salesperson_label.setText(f"{self._salesperson_name}{suffix}")

    # ── V-tab switching ───────────────────────────────────────────────────────

    def _switch_vtab(self, idx: int):
        if idx == self._active_vtab:
            return
        # Persist current tab's screen
        self._vtab_screen[self._active_vtab] = self.stack.currentIndex()

        self._active_vtab = idx
        self.stack.setCurrentIndex(self._vtab_screen[idx])
        # Always, not only when the restored screen is POS: the Clients,
        # Inventory and Reports screens act on the POS ticket (set_client,
        # add_product_by_id, show_sale) and must hit this tab's, not the last one's.
        self.pos_screen.set_active_tab(idx)

        self._vtab_buttons[idx].setChecked(True)

    # ── Screen navigation (called by child screens) ───────────────────────────

    def _navigate(self, screen_idx: int):
        self._vtab_screen[self._active_vtab] = screen_idx
        self.stack.setCurrentIndex(screen_idx)
        if screen_idx == SCREENS["pos"]:
            self.pos_screen.set_active_tab(self._active_vtab)

    def _open_logs(self):
        """Error badge tapped: show the log and count the errors as seen."""
        self._navigate(SCREENS["settings"])
        self.settings_screen.show_logs()
        self.error_badge.acknowledge()

    def _toggle_rf_cn(self):
        """RF / CN is pressed on the Settings screen but acts on a POS ticket,
        so go back to POS first, overlays then show where the cashier is
        looking. The mode can't flip under an open ticket (see
        POSScreen.set_rf_cn()), so if the active V-tab has one, leave it
        untouched and switch the mode on the first free V-tab instead."""
        self._navigate(SCREENS["pos"])
        entering = not self.pos_screen.cart.is_refund
        if not self._move_to_free_vtab(self.pos_screen.tab_has_open_ticket,
                                       "All V-tabs have an open ticket"):
            return
        self.pos_screen.set_rf_cn(entering)

    def _show_sale(self, sale_id: int):
        """A sale picked on the Reports screen opens on the POS: on the active
        V-tab, or, if that one has a ticket being built, on the first free
        V-tab. With every V-tab busy, nothing is opened and an overlay says so."""
        self._navigate(SCREENS["pos"])
        if not self._move_to_free_vtab(self.pos_screen.tab_has_open_ticket, "All V-tabs are active"):
            return
        self.pos_screen.show_sale(sale_id)

    def _move_to_free_vtab(self, is_busy, message: str) -> bool:
        """Stays on the active V-tab if `is_busy(slot)` is False for it,
        otherwise switches to the first V-tab where it is. Returns False,
        with `message` in an overlay, if every V-tab is busy."""
        if not is_busy(self._active_vtab):
            return True
        free = next((i for i in range(1, MAX_VTABS + 1) if not is_busy(i)), None)
        if free is None:
            self.pos_screen.overlay.show_message(message)
            return False
        self._switch_vtab(free)
        return True

    # ── Tab label update (from POSScreen when a cart changes) ─────────────────

    def _on_tab_updated(self, tab_idx: int, amount_str: str):
        btn = self._vtab_buttons.get(tab_idx)
        if btn:
            btn._set_label(f"V {tab_idx}", amount_str)

    # ── Clock ─────────────────────────────────────────────────────────────────

    def _start_clock(self):
        self._update_clock()
        timer = QTimer(self)
        timer.timeout.connect(self._update_clock)
        timer.start(500)

    def _update_clock(self):
        now = datetime.now().strftime("%a %d-%m-%Y  %H:%M")
        self.clock_label.setText(now)

    # ── Automatic backup ──────────────────────────────────────────────────────

    def _start_backup_schedule(self):
        self._backup_timer = QTimer(self)
        self._backup_timer.timeout.connect(self._maybe_daily_backup)
        self._backup_timer.start(BACKUP_CHECK_INTERVAL_MS)
        QApplication.instance().aboutToQuit.connect(BackupWorker.wait_for_all)
        QApplication.instance().aboutToQuit.connect(InvoiceSendWorker.wait_for_all)

    def _maybe_daily_backup(self):
        """Take today's noon backup in the background, if it's due (see
        BackupService.daily_backup_due()). A failure shows up in the error
        badge via the log, and it's tried again on the next check."""
        if self._backup_worker is not None and self._backup_worker.isRunning():
            return
        with get_session() as session:
            destinations = BackupService.destinations(session)
        if not BackupService.daily_backup_due(destinations[0]):
            return
        self._backup_worker = BackupWorker(KIND_DAILY, destinations, parent=self)
        self._backup_worker.failed.connect(
            lambda message: logger.error("Daily backup failed: %s", message))
        self._backup_worker.start()

    # ── Updates ───────────────────────────────────────────────────────────────

    def _start_update_check(self):
        """Offer an update downloaded earlier (startup is a quiet moment),
        then look for a newer release in the background. A new download is
        offered at the next startup or after the next Z report, never mid-day."""
        if not update_service.enabled():
            return
        QTimer.singleShot(0, self._offer_update)
        QTimer.singleShot(UPDATE_CHECK_DELAY_MS, self._fetch_update)
        QApplication.instance().aboutToQuit.connect(self._stop_update_fetch)

    def _fetch_update(self):
        """One check at a time, automatic or from Settings → Update: a running
        one reports to the Update tab when it ends."""
        if self._update_worker is not None and self._update_worker.isRunning():
            return

        def fetch(_progress):
            def tick(_fraction):
                if worker.isInterruptionRequested():
                    raise InterruptedError
            return update_service.fetch_update(tick)

        worker = self._update_worker = StepWorker(fetch, parent=self)
        worker.done.connect(self.settings_screen.show_update_result)
        worker.failed.connect(self._on_update_fetch_failed)
        worker.start()

    def _on_update_fetch_failed(self, error):
        # A warning, not an error: being offline must not light the error badge.
        if not isinstance(error, InterruptedError):
            logger.warning("Update check failed: %s", error)
            self.settings_screen.show_update_result(None, error=str(error))

    def _stop_update_fetch(self):
        """Quitting must not wait for a download; the .partial file is removed."""
        if self._update_worker is not None and self._update_worker.isRunning():
            self._update_worker.requestInterruption()
            self._update_worker.wait()

    def _open_ticket_vtabs(self) -> list[int]:
        return [i for i in range(1, MAX_VTABS + 1) if self.pos_screen.tab_has_open_ticket(i)]

    def _offer_update(self):
        """Asks to install a downloaded update, at a quiet moment. Not while
        a ticket is open: installing closes the POS."""
        setup = update_service.downloaded_update()
        if setup is None or self._open_ticket_vtabs():
            return
        self._confirm_and_install(setup)

    def _update_now(self):
        """Settings → Update → Update Now: refused while any V-tab holds an open ticket."""
        setup = update_service.downloaded_update()
        if setup is None:
            self.settings_screen.show_update_result(None)
            return
        if busy := self._open_ticket_vtabs():
            tabs = ", ".join(f"V {i}" for i in busy)
            self.settings_screen.overlay.show_message(
                f"Finish or clear the open tickets first ({tabs})")
            return
        self._confirm_and_install(setup)

    def _confirm_and_install(self, setup):
        version = update_service.SETUP_NAME.fullmatch(setup.name).group(1)
        reply = QMessageBox.question(
            self, "Update available",
            f"SuperPOS {version} is ready to install.\n"
            "The POS will close and restart.\nInstall now?")
        if reply != QMessageBox.StandardButton.Yes:
            return
        try:
            update_service.install(setup)
        except OSError as e:  # e.g. UAC prompt cancelled: keep running, ask again later
            logger.warning("Update %s not started: %s", version, e)
            return
        QApplication.quit()

