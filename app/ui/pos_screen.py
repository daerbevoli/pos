"""
POS Screen
Grid-button touchscreen layout: ticket list, function grid,
payment row, and a numpad + category/product grid.
Tab state (cart, frozen, client) is managed per V-tab slot and
driven externally by MainWindow via set_active_tab().
"""
import json
import logging
from datetime import date, datetime
from functools import partial

from PyQt6.QtCore import (
    QItemSelection,
    QItemSelectionModel,
    QRegularExpression,
    Qt,
    QTimer,
    pyqtSignal,
)
from PyQt6.QtGui import QBrush, QColor, QFont, QFontMetrics, QRegularExpressionValidator
from PyQt6.QtWidgets import (
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from app.constants import (
    CART_CELL_PADDING,
    CART_INFO_BAR_HEIGHT,
    CART_ROW_HEIGHT,
    COLOR_ROW_CHANGE,
    COLOR_ROW_DIVIDER,
    COLOR_ROW_DIVIDER_FROZEN,
    COLOR_ROW_FROZEN,
    COLOR_ROW_PAYMENT,
    COLOR_ROW_PENDING,
    COLOR_ROW_SUMMARY,
    FONT_SIZE_CART,
    FONT_SIZE_PAID_FOOTER,
    FUNCTION_BUTTON_HEIGHT,
    SPACING_SM,
    SPACING_XS,
)
from app.constants.screens import SCREENS
from app.constants.countries import BELGIUM
from app.core.sale.cart import (
    WEIGHT_UNITS,
    Cart,
    CartItem,
    DiscountEntry,
    PaymentEntry,
    SubtotalMarker,
)
from app.core.client.client_service import ClientService
from app.core.database import get_session
from app.core.erp.erp_service import ErpService
from app.core.erp.erp_worker import InvoiceSendWorker
from app.core.inventory.product_service import ProductService
from app.core.sale.receipt_service import PrinterError, PrinterNotResponding, ReceiptService
from app.core.sale.sales_service import (
    NEGATIVE_INVOICE_LINE_MSG,
    SalesService,
    clear_open_ticket,
    generate_invoice_data,
    load_open_tickets,
    save_open_ticket,
)
from app.core.settings_service import SettingsService, get_erp_data
from app.models.models import Sale
from app.ui.widgets.shortcut_grid import ShortcutGrid
from app.utils.clock import format_local
from app.utils.utils import FunctionButton, TapToDismissOverlay, TicketTable

logger = logging.getLogger(__name__)

# Peppol not during dev
INVOICE_USE_PEPPOL = True
INVOICE_USE_EMAIL = True

TABS = 5  # number of V-tabs, slots 1..TABS; MainWindow builds one tab button per slot

# Marks the cells of a divider row, so _display_rows() can tell it apart
# without guessing from its height: the table's minimum row height (from
# font + QSS padding) is above the 3 px asked for, so Qt draws it taller.
DIVIDER_ROLE = Qt.ItemDataRole.UserRole + 1

def _cart_font(bold: bool) -> QFont:
    """The one font every cart row is drawn with, so all rows share a size."""
    font = QFont()
    font.setPixelSize(FONT_SIZE_CART)
    font.setBold(bold)
    return font

def size_cart_columns(table: QTableWidget, font: QFont | None = None, padding: int = CART_CELL_PADDING):
    """Qty, price and total get fixed widths that already fit a refund's minus
    sign, so a negative line doesn't resize the columns; the description
    stretches over the rest. Shared by the POS cart and the customer display,
    which passes its scaled bold cart font and cell padding."""
    header = table.horizontalHeader()
    header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
    metrics = QFontMetrics(font or _cart_font(bold=True))
    # Up to 1000 in each column. shortcut: anything wider is elided, widen a sample if a shop needs more.
    for column, widest in ((0, "-1000"), (2, "1000.00/kg"), (3, "-1000.00")):
        header.setSectionResizeMode(column, QHeaderView.ResizeMode.Fixed)
        table.setColumnWidth(column, metrics.horizontalAdvance(widest) + 2 * padding + 4)  # padding = cartTable::item in main.qss


def align_cart_cell(cell: QTableWidgetItem, column: int):
    """Qty, unit price and total are right-aligned, so a minus sign grows
    the number to the left and the digits and decimal points stay lined up
    under each other. Shared by the POS cart and the customer display."""
    if column in (0, 2, 3):
        cell.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)


def _item_cells(item: CartItem) -> list[str]:
    """An item row's four column texts: quantity, name, unit price, line
    total, with "?" where the line still awaits its weight or price."""
    pending = item.pending
    total = "?" if pending else f"{item.line_total:.2f}"
    if item.unit in WEIGHT_UNITS:
        # A weighed line counts as one article (-1 on a refund); its weight
        # goes next to the name.
        quantity = "1" if pending else f"{item.article_count:g}"
        weight = "?" if pending else f"{abs(item.quantity):g}{item.unit}"
        return [quantity, f"{item.product_name}  ·  {weight}", f"{item.unit_price:.2f}/{item.unit}", total]
    if item.is_open_price:
        return [f"{item.quantity:g}", item.product_name, "?" if pending else f"{item.unit_price:.2f}", total]
    return ["?" if pending else f"{item.quantity:g}", item.product_name, f"{item.unit_price:.2f}", total]


class _TabState:
    """One V-tab slot's POS state. The active tab's is read and written in
    place through POSScreen's properties (see _tab_field); only the fields
    kept on widgets (client name, frozen date, shortcut) are copied in and
    out on a tab switch."""
    def __init__(self):
        self.cart             = Cart()
        self.sale_finished    = True   # whether the ticket has been paid/frozen (vs. still being built)
        self.is_invoice       = False  # whether the sale is being issued as an invoice, not a receipt
        self.client_id        = None   # DB Client.id attached to the sale/invoice, set via set_client()
        self.client_name      = ""
        self.ticket_date_text = ""
        self.frozen_breakdown = []     # payment split (cash/card/etc.) of the finalized sale, for redisplay
        self.frozen_change    = 0.0    # change given on the finalized sale
        self.frozen_total     = 0.0    # grand total of the finalized sale
        self.sale_id          = None   # DB Sale.id this frozen ticket was saved as, if any
        self.active_shortcut_id = None  # DB Shortcut.id selected in this tab's product grid, if any


def _tab_field(name: str) -> property:
    """A POSScreen attribute that reads and writes the active tab's _TabState field."""
    return property(
        lambda self: getattr(self._state, name),
        lambda self, value: setattr(self._state, name, value),
    )


class POSScreen(QWidget):
    navigate           = pyqtSignal(int)   # ask MainWindow to switch screen
    tab_updated        = pyqtSignal(int, str)  # (vtab_idx, amount_str) for tab button
    rf_cn_mode_changed = pyqtSignal(bool)  # active tab entered/left refund / credit-note mode, for header
    display_changed    = pyqtSignal(dict)  # active ticket panel state for the CustomerDisplay, see emit_display()

    isAdmin = False

    # The active tab's state, stored on its _TabState (self._state).
    cart              = _tab_field("cart")
    sale_finished     = _tab_field("sale_finished")
    is_invoice        = _tab_field("is_invoice")
    client_id         = _tab_field("client_id")
    _frozen_breakdown = _tab_field("frozen_breakdown")
    _frozen_change    = _tab_field("frozen_change")
    _frozen_total     = _tab_field("frozen_total")
    _current_sale_id  = _tab_field("sale_id")

    def __init__(self):
        super().__init__()
        # V-tab slot (1-5) -> its _TabState; self._state is the one on screen.
        self._tab_states: dict[int, _TabState] = {i: _TabState() for i in range(1, TABS + 1)}
        self._active_tab        = 1   # which V-tab slot (key into _tab_states) is currently on screen
        self._state             = self._tab_states[1]
        self._row_to_entry      = []     # cart_table row -> cart.entries index (None for divider/summary rows)
        self._barcode_entry_mode     = False  # awaiting a manually-typed exact barcode via the Barcode button
        self._barcode_entry_quantity = None   # quantity text typed before the Barcode button was pressed, if any (may be a lone "-")
        self._invoice_send_in_progress = False  # an InvoiceSendWorker is running; Send invoice is ignored until it finishes
        self._sending_sale_id = None  # the sale that worker is sending (the last one sent, once it's done): can't be reopened meanwhile

        self.overlay = TapToDismissOverlay(self)
        self._build_ui()
        self._start_time_display()
        restored_slots = self._restore_open_tickets()
        if self._active_tab in restored_slots:
            self._load_tab_state(self._active_tab)
        else:
            self._clear_cart(override=True)

    @property
    def cart_active(self) -> bool:
        """True if cart has entries on client label."""
        return bool(self.cart.entries) or self.is_invoice

    @property
    def payment_in_progress(self) -> bool:
        """True once a partial tender has been taken but the sale isn't fully paid yet."""
        return not self.sale_finished and self.cart.paid_total > 0

    @property
    def reopened_ticket(self) -> bool:
        """True while editing a ticket reopened from a completed sale, awaiting re-payment."""
        return not self.sale_finished and self._current_sale_id is not None

    def _reopened_on_another_tab(self, sale_id: int) -> bool:
        """True if another V-tab is editing this saved sale."""
        return any(slot != self._active_tab and not s.sale_finished and s.sale_id == sale_id
                   for slot, s in self._tab_states.items())

    def _guard_payment_in_progress(self) -> bool:
        """Blocks cart-mutating actions while a partial payment is outstanding.
        Returns True (and shows an overlay) if the action should be blocked."""
        if self.payment_in_progress:
            self._show_overlay("Finish pending payment first")
            return True
        return False

    # ── Setup ────────────────────────────────────────────────────────────
    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(2, 2, 2, 2)
        root.setSpacing(SPACING_SM)

        body = QHBoxLayout()
        body.setSpacing(SPACING_SM)
        body.addLayout(self._build_ticket_panel(), stretch=5)
        body.addLayout(self._build_control_grid(), stretch=4)
        root.addLayout(body, stretch=5)

        root.addLayout(self._build_bottom_grid(), stretch=4)

        QTimer.singleShot(100, self.cart_table.setFocus)

    # ── Time display (ticket header only) ──
    def _start_time_display(self):
        self._tick_time()
        t = QTimer(self)
        t.timeout.connect(self._tick_time)
        t.start(500)

    def _tick_time(self, override: bool = False):
        # No time ticking at finished (frozen) sale
        if self.sale_finished and not override:
            return
        text = datetime.now().strftime("%d-%m-%Y %H:%M")
        if text != self.ticket_date.text():
            self.ticket_date.setText(text)
            self.emit_display()

    # ── Left: ticket header + cart table ────────────────────────────────
    def _build_ticket_panel(self):
        # Top to bottom: header, client bar, cart table, input row.
        col = QVBoxLayout()
        col.setSpacing(SPACING_XS)

        # ── Header: "V n" title on the left, date on the right ──
        self.header_widget = QWidget()
        self.header_widget.setObjectName("header")
        header_layout = QHBoxLayout(self.header_widget)
        header_layout.setContentsMargins(8, 4, 8, 4)

        self.ticket_title = QLabel(f"V {self._active_tab}")
        self.ticket_title.setObjectName("ticketTitle")
        self.ticket_date = QLabel("")
        self.ticket_date.setObjectName("ticketDate")

        header_layout.addWidget(self.ticket_title)
        header_layout.addStretch()
        header_layout.addWidget(self.ticket_date)
        col.addWidget(self.header_widget)

        # ── Client bar: hidden until a client is attached to the ticket ──
        self.client_label = QLabel("")
        self.client_label.setObjectName("clientLabel")
        self.client_label.setMinimumHeight(CART_INFO_BAR_HEIGHT)
        self.client_label.hide()
        col.addWidget(self.client_label)

        # ── Cart table: one row per receipt entry ──
        self.cart_table = TicketTable(0, 4)
        self.cart_table.setObjectName("cartTable")
        self.cart_table.setHorizontalHeaderLabels(["Qty", "Description", "Price", "Total"])
        size_cart_columns(self.cart_table)
        self.cart_table.horizontalHeader().hide()
        self.cart_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.cart_table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.cart_table.verticalHeader().hide()
        # Qt raises every row to this style/font-dependent minimum (24px on Windows),
        # which overrode CART_ROW_HEIGHT and the 3px divider rows there.
        self.cart_table.verticalHeader().setMinimumSectionSize(0)
        # Per-pixel so scrolling to the last row lands it fully at the bottom edge.
        self.cart_table.setVerticalScrollMode(QTableWidget.ScrollMode.ScrollPerPixel)
        self.cart_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)

        # The table has keyboard focus: typing, scans and Enter/Backspace all arrive here.
        self.cart_table.backspace_pressed.connect(self._remove_selected)
        self.cart_table.enter_pressed.connect(self._on_barcode_enter)
        self.cart_table.text_entered.connect(self._on_ticket_text)
        self.cart_table.barcode_scanned.connect(self._on_barcode_scan)
        self.cart_table.itemSelectionChanged.connect(self.emit_display)
        col.addWidget(self.cart_table, stretch=1)

        # ── Input row: [cart input | payment footer] stack + ticket total ──
        # Cart input: shows what is being typed (amount or barcode).
        self.cart_input = QLineEdit()
        self.cart_input.setObjectName("cartInput")
        self.cart_input.setMinimumHeight(CART_INFO_BAR_HEIGHT)
        # Display only: every key goes through cart_table (scan detection,
        # admin "-" guard, "0." handling), so clicking here must not steal focus.
        self.cart_input.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        # An amount is up to 7 digits before the decimal point and 3 after (12 chars max with the sign)
        self._amount_validator = QRegularExpressionValidator(
            QRegularExpression(r'-?[0-9]{0,7}([.,][0-9]{0,3})?'), self
        )
        # a manually typed barcode is digits only, 15 digits (for now). Swapped by _set_barcode_entry_mode().
        self._barcode_validator = QRegularExpressionValidator(QRegularExpression(r'[0-9]{0,15}'), self)
        self.cart_input.setValidator(self._amount_validator)

        # Payment footer: replaces the cart input once the ticket is paid (total left, change right).
        self.payment_footer = QWidget()
        self.payment_footer.setObjectName("paymentFooter")
        self.payment_footer.setMinimumHeight(CART_INFO_BAR_HEIGHT)
        footer_layout = QHBoxLayout(self.payment_footer)
        footer_layout.setContentsMargins(5, 2, 5, 2)

        footer_font = QFont()
        footer_font.setBold(True)
        footer_font.setPixelSize(FONT_SIZE_PAID_FOOTER)
        self.footer_total_lbl = QLabel()
        self.footer_total_lbl.setObjectName("footerTotalLabel")
        self.footer_total_lbl.setFont(footer_font)
        self.footer_change_lbl = QLabel()
        self.footer_change_lbl.setObjectName("footerChangeLabel")
        self.footer_change_lbl.setFont(footer_font)

        footer_layout.addWidget(self.footer_total_lbl)
        footer_layout.addStretch()
        footer_layout.addWidget(self.footer_change_lbl)

        # Stack: page 0 = cart input, page 1 = payment footer.
        self.input_stack = QStackedWidget()
        self.input_stack.addWidget(self.cart_input)
        self.input_stack.addWidget(self.payment_footer)

        # Ticket total: always visible, right of the stack.
        self.ticket_total_lbl = QLabel("")
        self.ticket_total_lbl.setObjectName("ticketTotalLbl")
        self.ticket_total_lbl.setMinimumHeight(CART_INFO_BAR_HEIGHT)
        self.ticket_total_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

        input_row = QHBoxLayout()
        input_row.addWidget(self.input_stack, stretch=1)
        input_row.addWidget(self.ticket_total_lbl)
        col.addLayout(input_row)

        return col

    # ── Right: function-key grid ─────────────────────────────────────────

    def _build_control_grid(self):
        col = QVBoxLayout()
        col.setSpacing(SPACING_XS)

        grid = QGridLayout()
        grid.setSpacing(SPACING_XS)

        self.btn_left           = FunctionButton("←", "navBtn")
        self.btn_right          = FunctionButton("→", "navBtn")
        self.btn_up             = FunctionButton("↑", "navBtn")
        self.btn_down           = FunctionButton("↓", "navBtn")
        self.btn_plus           = FunctionButton("+", "navBtn")
        self.btn_minus          = FunctionButton("-", "navBtn")

        self.btn_reopen         = FunctionButton("Reopen\nticket", "secFunc")
        self.btn_print_ticket   = FunctionButton("Print\nticket", "secFunc")
        self.btn_send_invoice   = FunctionButton("Send\ninvoice", "secFunc")

        self.btn_error          = FunctionButton("Error", "errorBtn")
        self.btn_clear          = FunctionButton("Clear", "clearBtn")
        self.btn_ok             = FunctionButton("OK", "okBtn")

        self.btn_barcode        = FunctionButton("Barcode", "secFunc")
        self.btn_disc_amt       = FunctionButton("€\ndiscount", "discountBtn")
        self.btn_disc_pct       = FunctionButton("%\ndiscount", "discountBtn")
        self.btn_drawer         = FunctionButton("Drawer", "secFunc")

        self.btn_articles       = FunctionButton("Articles", "secFunc")
        self.btn_client         = FunctionButton("Client", "secFunc")
        self.btn_settings       = FunctionButton("Settings", "secFunc")

        layout_map = [
            (self.btn_left, 0, 0, 1, 1), (self.btn_right, 0, 1, 1, 1),
            (self.btn_reopen, 0, 2, 1, 1), (self.btn_print_ticket, 0, 3, 1, 1),
            (self.btn_send_invoice, 0, 4, 1, 1), (self.btn_error, 0, 5, 1, 1),

            (self.btn_up, 1, 0, 1, 1), (self.btn_plus, 1, 1, 1, 1),
            (self.btn_clear, 1, 5, 1, 1),

            (self.btn_down, 2, 0, 1, 1), (self.btn_minus, 2, 1, 1, 1),
            (self.btn_articles, 2, 3, 1, 1), (self.btn_settings, 2, 5, 1, 1),

            (self.btn_disc_amt, 3, 0, 1, 1), (self.btn_disc_pct, 3, 1, 1, 1),
            (self.btn_barcode, 3, 2, 1, 1), (self.btn_drawer, 3, 4, 1, 1),

            (self.btn_client, 4, 3, 1, 1), (self.btn_ok, 4, 5, 1, 1),
        ]
        for widget, r, c, rs, cs in layout_map:
            grid.addWidget(widget, r, c, rs, cs)

        for c in range(6):
            grid.setColumnStretch(c, 1)
        for r in range(5):
            grid.setRowStretch(r, 1)

        col.addLayout(grid, stretch=3)

        # Payment row
        pay_grid = QGridLayout()
        pay_grid.setSpacing(SPACING_XS)

        self.btn_card         = FunctionButton("Card", "cashBtn")
        self.btn_subtotal     = FunctionButton("Subtotal", "subtotalBtn")
        self.btn_cash         = FunctionButton("Cash", "cashBtn")

        for c, btn in enumerate((self.btn_card, self.btn_subtotal, self.btn_cash)):
            pay_grid.addWidget(btn, 0, c, 2, 1)
            pay_grid.setColumnStretch(c, 1)

        col.addLayout(pay_grid, stretch=2)

        # Wire up
        self.btn_left.clicked.connect(self._previous_sale)
        self.btn_right.clicked.connect(self._next_sale)
        self.btn_up.clicked.connect(lambda: self._move_selection(-1))
        self.btn_down.clicked.connect(lambda: self._move_selection(1))
        self.btn_plus.clicked.connect(self._increase_product)
        self.btn_minus.clicked.connect(self._decrease_product)

        self.btn_reopen.clicked.connect(self._reopen_ticket)
        self.btn_print_ticket.clicked.connect(self._print_ticket)
        self.btn_send_invoice.clicked.connect(self._send_invoice)

        self.btn_drawer.clicked.connect(self._open_drawer)
        self.btn_disc_pct.clicked.connect(self._apply_percent_discount)
        self.btn_disc_amt.clicked.connect(self._apply_amount_discount)
        self.btn_barcode.clicked.connect(self._open_barcode)

        self.btn_clear.clicked.connect(self._clear_cart)
        self.btn_error.clicked.connect(self._remove_selected)
        self.btn_ok.clicked.connect(self._on_barcode_enter)

        self.btn_subtotal.clicked.connect(self._show_subtotal)
        self.btn_cash.clicked.connect(lambda: self._open_payment("cash"))
        self.btn_card.clicked.connect(lambda: self._open_payment("card"))

        self.btn_articles.clicked.connect(lambda: self.navigate.emit(SCREENS["inventory"]))
        self.btn_client.clicked.connect(lambda: self.navigate.emit(SCREENS["clients"]))
        self.btn_settings.clicked.connect(lambda: self.navigate.emit(SCREENS["settings"]))

        return col



    # ── Bottom: numpad + shortcut/product grid ───────────────────────────

    def _build_bottom_grid(self):
        row = QHBoxLayout()
        row.setSpacing(SPACING_XS)

        # Product slots + shortcut selectors; tapping a filled slot adds that product to the cart.
        self.shortcut_grid = ShortcutGrid()
        self.shortcut_grid.product_pressed.connect(self.add_product_by_id)
        row.addWidget(self.shortcut_grid, stretch=4)

        self.reload_shortcuts()

        numpad = QGridLayout()
        numpad.setSpacing(SPACING_XS)
        keys = [
            ("7", 0, 0), ("8", 0, 1), ("9", 0, 2),
            ("4", 1, 0), ("5", 1, 1), ("6", 1, 2),
            ("1", 2, 0), ("2", 2, 1), ("3", 2, 2),
            # "-" instead of a backspace: the Error key already removes the last typed character.
            ("0", 3, 0), (".", 3, 1), ("-", 3, 2),
        ]
        for label, r, c in keys:
            btn = QPushButton(label)
            btn.setObjectName("numKey")
            btn.setMinimumHeight(FUNCTION_BUTTON_HEIGHT)
            btn.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
            btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            btn.clicked.connect(lambda _, l=label: self._numpad_press(l))
            numpad.addWidget(btn, r, c)

        for c in range(3):
            numpad.setColumnStretch(c, 1)
        for r in range(4):
            numpad.setRowStretch(r, 1)

        row.addLayout(numpad, stretch=1)
        return row

    # ── V-tab state management ───────────────────────────────────────────

    def _restore_open_tickets(self) -> set[int]:
        """Recovers any V-tab carts left in progress by a crash or unclean
        close (see save_open_ticket()/load_open_tickets() in sales_service)."""
        with get_session() as session:
            drafts = load_open_tickets(session)
        for slot, draft in drafts.items():
            s = self._tab_states.get(slot)
            if s is None:
                continue
            s.cart          = draft.cart
            s.sale_finished = False
            s.is_invoice    = draft.is_invoice
            s.client_id     = draft.client_id
            s.client_name   = draft.client_name
            s.sale_id       = draft.sale_id
        return set(drafts)

    def _autosave_open_ticket(self):
        """Persists the active tab's in-progress cart so it survives a crash or close before checkout."""
        if self.sale_finished:
            return
        with get_session() as session:
            save_open_ticket(
                session,
                vtab_slot=self._active_tab,
                cart=self.cart,
                is_invoice=self.is_invoice,
                client_id=self.client_id,
                client_name=self.client_label.text() if self.client_label.isVisible() else "",
                sale_id=self._current_sale_id,
                is_refund=self.cart.is_refund,
            )

    def _clear_open_ticket(self):
        """Drops the active tab's crash-recovery snapshot once its ticket is
        no longer in progress (paid or explicitly cleared)."""
        with get_session() as session:
            clear_open_ticket(session, self._active_tab)

    def emit_all_tab_amounts(self):
        """Re-emits tab_updated for every V-tab slot. The restore in __init__
        runs before MainWindow connects tab_updated, so MainWindow calls this
        once after wiring up to show recovered carts' amounts on the tab bar."""
        for slot, s in self._tab_states.items():
            amount = f"{s.cart.remaining:.2f}" if s.cart.entries and not s.sale_finished else ""
            self.tab_updated.emit(slot, amount)

    def emit_rf_cn_mode(self):
        """Re-emits rf_cn_mode_changed for the active tab — like
        emit_all_tab_amounts(), for a tab restored in RF/CN mode before
        MainWindow connected the signal."""
        self.rf_cn_mode_changed.emit(self.cart.is_refund)

    def _set_rf_cn_mode(self, active: bool):
        self.cart.is_refund = active
        self.rf_cn_mode_changed.emit(active)

    def set_active_tab(self, idx: int):
        """Called by MainWindow when the user selects a different V tab."""
        if idx == self._active_tab:
            return
        self._save_tab_state()
        # cart_input / barcode-entry mode are transient scratch state, not tied
        # to any particular tab's cart. Cancel them here so leftover typed digits or
        # a pending barcode scan from the old tab don't bleed into the new one.
        self._cancel_barcode_entry()
        self._active_tab = idx
        self._load_tab_state(idx)

    def _save_tab_state(self):
        """Stores what the active tab keeps on widgets rather than on its _TabState."""
        s = self._state
        s.client_name      = self.client_label.text() if self.client_label.isVisible() else ""
        s.ticket_date_text = self.ticket_date.text() if self.sale_finished else ""
        s.active_shortcut_id = self.shortcut_grid.active_shortcut_id

    def _load_tab_state(self, idx: int):
        s = self._state = self._tab_states[idx]

        if s.client_name:
            self.client_label.setText(s.client_name)
            self.client_label.show()
        else:
            self.client_label.hide()

        # Restore frozen / unfrozen visuals
        self._set_frozen_style(s.sale_finished or not self.cart_active)
        self.ticket_total_lbl.setVisible(not s.sale_finished)
        if s.sale_finished:
            self._update_payment_footer()
            # A finished tab with an empty cart (never used, or cleared) has no
            # paid sale to show: same look as right after Clear, no "Total 0.00".
            self.input_stack.setCurrentIndex(1 if self.cart.entries else 0)
            if s.ticket_date_text:
                self.ticket_date.setText(s.ticket_date_text)
            else:
                # Fresh/never-used tab: no frozen date was ever saved, so recompute
                # now instead of leaving the previous tab's date on screen.
                self._tick_time(override=True)
        else:
            self.input_stack.setCurrentIndex(0)
            self._tick_time(override=True)

        # Each tab keeps its own selected shortcut; drop it if it was deleted
        # (reload_shortcuts() only prunes the tab on screen at the time).
        self.shortcut_grid.restore(s.active_shortcut_id)

        self.ticket_title.setText(f"V {idx}")
        self._refresh_cart()
        self.rf_cn_mode_changed.emit(self.cart.is_refund)
        self.cart_table.setFocus()


    # ── Shortcut / product slot grid ────────────────────────────────────

    def reload_shortcuts(self):
        """Refresh the shortcut grid from the DB. Safe to call whenever
        shortcuts may have changed (e.g. after leaving the settings screen)."""
        self.shortcut_grid.reload()

    # ── Numpad / scan input helpers ──────────────────────────────────────


    def _numpad_press(self, label: str):
        if label == "-":
            # Same as the keyboard's "-": admin only, and only at the start
            # of the amount (the validator refuses it anywhere else).
            self._on_ticket_text("-")
        elif label == ".":
            self._insert_decimal_point()
        else:
            self.cart_input.insert(label)
        self.cart_table.setFocus()

    # ── Cart interactions ────────────────────────────────────────────────

    def _on_ticket_text(self, text: str):
        if self.sale_finished:
            self._unfreeze_ticket()
        if text == "-" and not self.isAdmin:
            self._show_overlay("Only admin")
            return
        if text in (".", ","):
            self._insert_decimal_point()
            return
        self.cart_input.insert(text)

    def _insert_decimal_point(self):
        """Shared by the numpad and keyboard "." / ",": at most one decimal
        point, with a leading 0 when no digit has been typed yet (so "." gives
        "0." and "-" then "." gives "-0.")."""
        current = self.cart_input.text()
        if "." in current:
            return
        self.cart_input.insert("." if current.lstrip("-") else "0.")

    def _selected_pending_item(self):
        """The selected CartItem if it's still awaiting an amount — a
        weight/volume item awaiting its quantity, or an open-price item
        awaiting its price — otherwise None."""
        idx = self._get_selected_entry_index()
        if idx is None:
            return None
        entry = self.cart.entries[idx]
        if isinstance(entry, CartItem) and entry.pending:
            return entry
        return None


    def _handle_pending_or_guards(self) -> bool:
        """Shared entry point for barcode input: unfreezes a finished sale,
        blocks while a partial payment is outstanding, and if the selected
        item is still awaiting an amount (a weight/volume item's quantity,
        or an open-price item's price), consumes cart_input as that
        amount instead of a new scan. Returns True if the caller should
        return immediately (blocked, or handled as a pending amount); False
        if it should continue resolving a new barcode."""
        if self.sale_finished:
            self._unfreeze_ticket()
        if self._guard_payment_in_progress():
            return True

        pending_entry = self._selected_pending_item()
        if pending_entry is not None:
            query = self.cart_input.text().strip()
            # A barcode is always longer than a typed weight/volume amount —
            # treat anything over 6 characters (incl. the decimal point) as
            # an attempted scan and block it until the amount is filled in.
            if len(query) > 6:
                self._show_overlay("Enter the pending amount first")
                self.cart_input.clear()
                return True
            amount = self._read_amount_input()
            if amount is None or amount == 0:
                self._show_overlay("Enter a valid amount")
                return True
            # A negative amount takes the item back, as a negative typed
            # quantity/price does when adding: the weight or price stays
            # positive and the line's quantity goes negative (always so in
            # RF/CN mode). Not on a regular invoice.
            take_back = amount < 0 or self.cart.is_refund
            if amount < 0 and self._refuse_negative_on_invoice(amount):
                return True
            amount = abs(amount)
            if pending_entry.quantity is None:
                pending_entry.quantity = -amount if take_back else amount
            else:
                if take_back:
                    pending_entry.quantity = -abs(pending_entry.quantity)
                self.cart.set_open_price(pending_entry, amount)
            self.cart.sync_promo_discounts()
            self.cart_input.clear()
            self._refresh_cart(select_last=True)
            return True

        return False

    def _on_barcode_scan(self, barcode):
        if self._barcode_entry_mode:
            # A real scan interrupted manual barcode entry — whatever's in
            # cart_input is a partial typed barcode, not a quantity.
            self._cancel_barcode_entry()

        if self._handle_pending_or_guards():
            return

        query = self.cart_input.text().strip()
        if self._reject_bare_amount(query):
            return
        self._add_product_by_barcode(barcode, query)
        self.cart_input.clear()

    def _on_barcode_enter(self):
        if self._handle_pending_or_guards():
            return
        if not self._barcode_entry_mode:
            return

        code = self.cart_input.text().strip()
        typed = self._barcode_entry_quantity
        self._cancel_barcode_entry()
        if code:
            self._add_product_by_barcode(code, typed)


    def _add_product_by_barcode(self, code: str, typed: str | None):
        """Adds the product with this exact barcode (scanned or typed in
        barcode-entry mode). Its quantity is the amount typed before it, if
        any; otherwise a weighed item waits for its weight and anything
        else goes in once."""
        with get_session() as session:
            product = ProductService.get_by_barcode(session, code)
            if product is None:
                self._show_overlay("Unknown barcode")
                return
            if typed:
                quantity = self._typed_quantity(typed, product)
                if quantity is None:
                    return
            elif product.unit in WEIGHT_UNITS:
                quantity = None
            else:
                quantity = 1
            if self._refuse_negative_on_invoice(quantity):
                return
            self.cart.add_product(product, quantity=quantity)
            self._refresh_cart(select_last=True)

    def _open_barcode(self):
        """Enter manual barcode-entry mode: whatever quantity was already
        typed into cart_input carries over and applies to the item once
        an exact barcode match is confirmed."""
        if self._handle_pending_or_guards():
            return
        prefix = self.cart_input.text().strip()
        if self._reject_bare_amount(prefix):
            return
        # Kept as typed: a lone "-" can only be resolved once the product is known.
        self._barcode_entry_quantity = prefix or None
        # The quantity is stashed above; the input now holds only the barcode.
        self.cart_input.clear()
        self._set_barcode_entry_mode(True)
        self.cart_table.setFocus()

    def _set_barcode_entry_mode(self, active: bool):
        """Toggles manual barcode entry, swapping cart_input between the
        amount rules (7.3 digits) and the barcode rules (digits, no limit)."""
        self._barcode_entry_mode = active
        self.cart_input.setValidator(self._barcode_validator if active else self._amount_validator)
        self.cart_input.setPlaceholderText("Manual barcode" if active else "")

    def _cancel_barcode_entry(self):
        """Leaves manual barcode entry, dropping the partial barcode and the
        quantity stashed for it."""
        self._set_barcode_entry_mode(False)
        self._barcode_entry_quantity = None
        self.cart_input.clear()

    def _clear_cart(self, override: bool = False):
        """Reset the ticket. Only an open ticket with something on it asks first:
        a finished (frozen) sale is already saved, and an empty one has nothing to lose."""
        if (override or self.sale_finished or not self.cart_active
                or QMessageBox.question(self, "Clear cart", "Clear cart?") == QMessageBox.StandardButton.Yes):
            self._reset_frozen()
            self.input_stack.setCurrentIndex(0)
            self.ticket_total_lbl.setVisible(False)
            self.cart.clear()
            self._update_payment_footer()
            self._cancel_barcode_entry()
            self.client_label.setVisible(False)
            self.client_id = None
            self.is_invoice = False
            self._current_sale_id = None
            self._set_frozen_style(True)
            self.shortcut_grid.clear_slots()
            self._refresh_cart()
            self._tick_time(override=True)
            self.sale_finished = True
            self._clear_open_ticket()
        self.cart_table.setFocus()

    def clear_finished_tabs(self):
        """Empties every V-tab showing a paid sale. Called after a Z report.
        RF/CN mode and each tab's shortcut stay, as with Clear. An open
        ticket is left alone."""
        for slot, state in self._tab_states.items():
            if slot == self._active_tab or not state.sale_finished:
                continue
            fresh = self._tab_states[slot] = _TabState()
            fresh.cart.is_refund = state.cart.is_refund
            fresh.active_shortcut_id = state.active_shortcut_id
        if self.sale_finished:
            self._clear_cart(override=True)

    def _remove_selected(self):
        if self.cart_input.text():
            self.cart_input.setText(self.cart_input.text()[:-1])
            return
        if self._barcode_entry_mode:
            # Check barcode first
            quantity = self._barcode_entry_quantity
            self._cancel_barcode_entry()
            if quantity:
                self.cart_input.setText(quantity)
            return
        if self.sale_finished:
            return
        if not self.cart.entries:
            self._clear_cart(override=True)
            return
        idx = self._get_selected_entry_index()
        if idx is None:
            return
        entry = self.cart.entries[idx]
        if self.payment_in_progress and not isinstance(entry, PaymentEntry):
            self._show_overlay("Finish pending payment first")
            return
        # A line already saved on the reopened sale gets a reversal appended
        # (it can't just leave the record)
        # None: refused, nothing changed
        action = self.cart.remove_entry(entry)
        if action is not None:
            self._refresh_cart(select_last=action == "reversed")
        self.cart_table.setFocus()

    def _apply_percent_discount(self):
        self._apply_discount(self.cart.apply_percent_discount)

    def _apply_amount_discount(self):
        self._apply_discount(self.cart.apply_amount_discount)

    def _apply_discount(self, apply):
        """Applies the typed value through `apply` (one of the cart's
        apply_*_discount methods, which return None when nothing could be
        discounted)."""
        if self.sale_finished:
            return
        if self._guard_payment_in_progress():
            return
        value = self._read_amount_input()
        if value is None:
            self._show_overlay("Enter a number first")
            return
        # A negative discount would put money on (a surcharge), 0 does nothing.
        if value <= 0:
            self._show_overlay("No negative discount" if value < 0 else "Enter a valid amount")
            self.cart_input.clear()
            return
        if apply(value) is None:
            self._show_overlay("Nothing to discount")
            return
        self.cart_input.clear()
        self._refresh_cart(select_last=True)
        self.cart_table.setFocus()

    def _guard_pending_items(self) -> bool:
        """Blocks subtotal/payment while a line still awaits its weight or
        price. Returns True (and shows an overlay) if the action should be blocked."""
        if any(isinstance(e, CartItem) and e.pending for e in self.cart.entries):
            self._show_overlay("Enter pending amount first")
            return True
        return False

    def _show_subtotal(self):
        if self.sale_finished:
            return
        if self._guard_payment_in_progress():
            return
        if not self.cart.entries:
            return
        # Allow subtotal if the current section has at least a CartItem or DiscountEntry
        section_has_content = False
        for entry in reversed(self.cart.entries):
            if isinstance(entry, SubtotalMarker):
                break
            if isinstance(entry, (CartItem, DiscountEntry)):
                section_has_content = True
                break
        if not section_has_content:
            return
        if self._guard_pending_items():
            return
        self.cart.add_subtotal()
        self._refresh_cart(select_last=True)
        self.cart_table.setFocus()

    # ── UI refresh ────────────────────────────────────────────────────────

    def _add_row(self, texts: list[str], *, bold: bool, color: tuple[int, int, int] | None,
                 entry_index: int | None):
        """Appends one 4-column cart row. `color` None leaves the background
        plain; `entry_index` is the cart entry the row stands for (None for
        rows that aren't one, e.g. a paid ticket's breakdown)."""
        row = self.cart_table.rowCount()
        self.cart_table.insertRow(row)
        self._row_to_entry.append(entry_index)
        font = _cart_font(bold=bold)
        brush = self._row_brush(color) if color is not None else None
        for col, text in enumerate(texts):
            cell = QTableWidgetItem(text)
            cell.setFont(font)
            align_cart_cell(cell, col)
            if brush is not None:
                cell.setBackground(brush)
            self.cart_table.setItem(row, col, cell)
        self.cart_table.setRowHeight(row, CART_ROW_HEIGHT)

    def _cart_frozen(self) -> bool:
        # _set_frozen_style() always runs before the _refresh_cart() that follows it.
        return bool(self.cart_table.property("frozen"))

    def _row_brush(self, color: tuple[int, int, int]) -> QBrush:
        """Background for a highlighted cart row; a frozen ticket is one flat colour."""
        return QBrush(QColor(*(COLOR_ROW_FROZEN if self._cart_frozen() else color)))

    def _insert_divider_row(self):
        r = self.cart_table.rowCount()
        self.cart_table.insertRow(r)
        for c in range(4):
            cell = QTableWidgetItem("")
            cell.setBackground(QBrush(QColor(*(COLOR_ROW_DIVIDER_FROZEN if self._cart_frozen() else COLOR_ROW_DIVIDER))))
            cell.setData(DIVIDER_ROLE, True)
            self.cart_table.setItem(r, c, cell)
        self.cart_table.setRowHeight(r, 3)
        self._row_to_entry.append(None)

    def _select_cart_row(self, row: int):
        """Drives the selection model directly instead of QTableWidget.selectRow(),
        which was observed (via selectionChanged/currentRowChanged logging) to update
        currentRow without actually adding the row to the selection on repeat calls
        in this app, leaving the row visually unhighlighted despite currentRow being
        correct."""
        if row < 0:
            return
        model = self.cart_table.model()
        sel_model = self.cart_table.selectionModel()
        if model is None or sel_model is None:
            return
        top_left = model.index(row, 0)
        bottom_right = model.index(row, model.columnCount() - 1)
        selection = QItemSelection(top_left, bottom_right)
        sel_model.select(
            selection,
            QItemSelectionModel.SelectionFlag.ClearAndSelect | QItemSelectionModel.SelectionFlag.Rows,
        )
        sel_model.setCurrentIndex(top_left, QItemSelectionModel.SelectionFlag.Current)
        # Rows were just inserted and the scroll range isn't recalculated until the
        # event loop runs, so scrolling now stops short and leaves the row half
        # visible — scroll again once layout has caught up.
        self.cart_table.scrollTo(top_left)
        QTimer.singleShot(0, lambda: self._scroll_to_row(row))

    def _scroll_to_row(self, row: int):
        model = self.cart_table.model()
        if model is not None and 0 <= row < model.rowCount():
            self.cart_table.scrollTo(model.index(row, 0))

    def _refresh_cart(self, select_last=False):
        """Redraws the cart table from self.cart, then everything that follows it."""
        prev_idx = self._get_selected_entry_index()
        self.cart_table.setRowCount(0)
        self._row_to_entry: list[int | None] = []
        self._draw_entries()
        if self.sale_finished and self._frozen_breakdown:
            self._draw_final_payments()
        self._restore_selection(prev_idx, select_last)
        self._update_totals()

    def _draw_entries(self):
        """One row per cart entry, in receipt order, with a divider above the
        first partial payment."""
        subtotals = iter(self.cart.subtotals())
        divider_shown = False
        for i, entry in enumerate(self.cart.entries):
            if isinstance(entry, CartItem):
                self._add_row(_item_cells(entry), bold=False,
                              color=COLOR_ROW_PENDING if entry.pending else None, entry_index=i)
            elif isinstance(entry, DiscountEntry):
                self._add_row(["", entry.label, "", f"{entry.line_total:.2f}"],
                              bold=True, color=COLOR_ROW_SUMMARY, entry_index=i)
            elif isinstance(entry, SubtotalMarker):
                count, total = next(subtotals)
                self._add_row([f"{count:g}", "SUBTOTAL", "", f"{total:.2f}"],
                              bold=True, color=COLOR_ROW_SUMMARY, entry_index=i)
            elif isinstance(entry, PaymentEntry):
                if not divider_shown:
                    self._insert_divider_row()
                    divider_shown = True
                self._add_row(["", f"PAID  {entry.method.title()}", "", f"-{entry.amount:.2f}"],
                              bold=True, color=COLOR_ROW_PAYMENT, entry_index=i)

    def _draw_final_payments(self):
        """A paid ticket's per-method breakdown and its change, under a divider."""
        self._insert_divider_row()
        for leg in self._frozen_breakdown:
            self._add_row(["", leg["method"].title(), "", f"{leg['amount']:.2f}"],
                          bold=True, color=COLOR_ROW_PAYMENT, entry_index=None)
        if self._frozen_change > 0:
            self._add_row(["", "Change", "", f"-{self._frozen_change:.2f}"],
                          bold=True, color=COLOR_ROW_CHANGE, entry_index=None)

    def _restore_selection(self, prev_idx: int | None, select_last: bool):
        """Selects the line that was selected before the redraw, or the last
        row after an addition, on an empty cart or on a paid ticket."""
        keep_previous = (not select_last and not self.sale_finished
                         and prev_idx is not None and prev_idx in self._row_to_entry)
        row = self._row_to_entry.index(prev_idx) if keep_previous else self.cart_table.rowCount() - 1
        if not keep_previous:
            # The promo line drawn under an item just added: keep the item itself selected.
            while row > 0 and self._is_promo_row(row):
                row -= 1
        self._select_cart_row(row)
        self.cart_table.viewport().update()

    def _is_promo_row(self, row: int) -> bool:
        idx = self._row_to_entry[row] if row < len(self._row_to_entry) else None
        entry = self.cart.entries[idx] if idx is not None else None
        return isinstance(entry, DiscountEntry) and entry.is_promo

    def _update_totals(self):
        """What follows the cart: the V-tab amount, the Total/Remaining label,
        the customer display and the open-ticket autosave."""
        remaining = self.cart.remaining
        open_ticket = bool(self.cart.entries) and not self.sale_finished
        self.tab_updated.emit(self._active_tab, f"{remaining:.2f}" if open_ticket else "")
        if self.sale_finished:
            self.ticket_total_lbl.setText("")
        else:
            label = "Remaining" if self.cart.paid_total > 0 else "Total"
            self.ticket_total_lbl.setText(f"{label}  {remaining:.2f}")
        self.emit_display()
        self._autosave_open_ticket()

    def emit_display(self):
        """Push the active ticket panel to the customer display, as it now stands on screen.
        Uses isHidden() rather than isVisible(): the latter is False whenever
        another screen (Inventory, Settings, …) is in front of POS."""
        self.display_changed.emit({
            "title": self.ticket_title.text(),
            "date": self.ticket_date.text(),
            "client": "" if self.client_label.isHidden() else self.client_label.text(),
            "frozen": self._cart_frozen(),
            "selected_row": next((i.row() for i in self.cart_table.selectionModel().selectedRows()), None),
            "input_page": self.input_stack.currentIndex(),
            "total": self.ticket_total_lbl.text(),
            "total_visible": not self.ticket_total_lbl.isHidden(),
            "footer_total": self.footer_total_lbl.text(),
            "footer_change": self.footer_change_lbl.text(),
            "rows": self._display_rows(),
        })

    def _display_rows(self) -> list[dict]:
        """cart_table's rows as plain data, so the customer display mirrors exactly
        what _refresh_cart() drew: {"texts": [4 str], "background": (r, g, b) | None,
        "bold": bool, "divider": bool}."""
        rows = []
        for r in range(self.cart_table.rowCount()):
            first = self.cart_table.item(r, 0)
            brush = first.background() if first is not None else QBrush()
            color = brush.color()
            rows.append({
                "texts": [
                    (item.text() if (item := self.cart_table.item(r, c)) is not None else "")
                    for c in range(4)
                ],
                "background": (color.red(), color.green(), color.blue())
                    if brush.style() != Qt.BrushStyle.NoBrush else None,
                "bold": bool(first is not None and first.font().bold()),
                "divider": bool(first is not None and first.data(DIVIDER_ROLE)),
            })
        return rows

    def _move_selection(self, delta: int):
        if self.sale_finished:
            return
        row = self.cart_table.currentRow()
        new_row = max(0, min(self.cart_table.rowCount() - 1, row + delta))
        self.cart_table.selectRow(new_row)

    # ── Payment ───────────────────────────────────────────────────────────

    def _open_payment(self, method: str):
        """The Cash/Card buttons. A refund is paid out in one go; otherwise the
        typed amount (or, with none typed, what's still due) is tendered:
        short of what's due it stays on the ticket as a PAID row, enough
        settles and saves the sale."""
        if not self._ready_for_payment():
            return
        if self.cart.is_refund:
            self._pay_out_refund(method)
            return
        remaining = self.cart.remaining
        tendered = self._read_tender(method, remaining)
        if tendered is None:
            return
        if tendered + 0.005 < remaining:
            self._take_partial_payment(method, tendered)
        else:
            self._settle(method, tendered)

    def _ready_for_payment(self) -> bool:
        """False, with the reason on screen, if the ticket can't be paid yet."""
        if self.sale_finished:
            self._show_overlay("No sale")
            return False
        if not any(isinstance(e, CartItem) for e in self.cart.entries):
            self._show_overlay("Add items before payment")
            return False
        return not self._guard_pending_items()

    def _pay_out_refund(self, method: str):
        """A refund is paid out in full by the chosen method in one go — no
        tendering, partial payments or change."""
        payout = self.cart.total
        # A refund pays money out: a positive total isn't one, and a new
        # refund of 0.00 has nothing to pay out. (A reopened refund may
        # settle at 0.00: that cancels it.)
        if payout > 0 or (payout == 0 and self._current_sale_id is None):
            self._show_overlay("Nothing to refund")
            return
        if self._save_and_freeze([{"method": method, "amount": payout}], payout, method):
            self.cart_input.clear()

    def _read_tender(self, method: str, remaining: float) -> float | None:
        """The amount tendered by `method`: what's typed, or with nothing
        typed exactly what's still due. None, with the reason on screen, if
        it can't be taken."""
        typed = self._read_amount_input()
        due = max(remaining, 0.0)
        tendered = round(due if typed is None else typed, 2)
        # A zero tender is fine when nothing is due (e.g. every line of a
        # reopened ticket was reversed) — it settles the ticket at 0.00.
        if tendered < 0 or (tendered == 0 and remaining > 0.005):
            self._show_overlay("Enter an amount first")
            return None
        # Only cash can be overpaid (and give change): a card or other
        # non-cash leg covers at most what's still due.
        if method != "cash" and tendered > due + 0.005:
            self._show_overlay(f"{method.title()} can't exceed the amount due ({due:.2f})")
            return None
        return tendered

    def _take_partial_payment(self, method: str, tendered: float):
        """Adds a tender short of what's due to this method's PAID row (one
        row per method, not one per tap of Cash/Card)."""
        existing = next((e for e in self.cart.entries if isinstance(e, PaymentEntry) and e.method == method), None)
        if existing is not None:
            existing.amount = round(existing.amount + tendered, 2)
        else:
            self.cart.entries.append(PaymentEntry(method=method, amount=tendered))
        self.cart_input.clear()
        self._refresh_cart(select_last=True)
        self.cart_table.setFocus()

    def _settle(self, method: str, tendered: float):
        """The last tender covers what's left: folds every method's tenders
        into one breakdown row per method and saves the sale. Several methods
        make it "mixed" (any change on it is cash: only cash can be overpaid)."""
        prior_payments = [e for e in self.cart.entries if isinstance(e, PaymentEntry)]
        amounts: dict[str, float] = {}
        for p in prior_payments:
            amounts[p.method] = round(amounts.get(p.method, 0.0) + p.amount, 2)
        amounts[method] = round(amounts.get(method, 0.0) + tendered, 2)
        breakdown = [{"method": m, "amount": amount} for m, amount in amounts.items()]
        total_tendered = round(sum(amounts.values()), 2)
        final_method = method if len(breakdown) == 1 else "mixed"

        self.cart.entries = [e for e in self.cart.entries if not isinstance(e, PaymentEntry)]
        if not self._save_and_freeze(breakdown, total_tendered, final_method):
            # Not saved: the ticket stays open with its partial payments.
            self.cart.entries.extend(prior_payments)
            self._refresh_cart(select_last=True)

    def _save_and_freeze(self, breakdown: list[dict], total_tendered: float, final_method: str) -> bool:
        """Persists the fully-paid cart (new sale, new invoice, or overwrite of
        a reopened sale), then freezes the ticket. RF/CN mode stays on — only
        the button leaves it (see set_rf_cn()). Returns False, with the reason
        on screen and the ticket left open, if the sale service refused it
        (e.g. the invoice was sent meanwhile, or the day's sale numbers ran out)."""
        total = self.cart.total
        try:
            self._current_sale_id = self._save_sale(breakdown, total_tendered, final_method)
        except ValueError as e:
            logger.warning("Sale not saved: %s", e)
            self._show_overlay(f"Not saved: {e}", kind="error")
            return False
        change = max(0.0, total_tendered - total)
        self._freeze_ticket(breakdown, change)
        return True

    def _save_sale(self, breakdown: list[dict], total_tendered: float, final_method: str) -> int:
        """Saves the paid cart and returns the id of the Sale it's saved as."""
        with get_session() as session:
            if self._current_sale_id is not None:
                # Re-paying a reopened ticket: overwrite the existing sale in place.
                return SalesService.update_sale(
                    session,
                    sale_id=self._current_sale_id,
                    cart=self.cart,
                    payment_method=final_method,
                    amount_tendered=total_tendered,
                    payment_breakdown=breakdown,
                    client_id=self.client_id if self.is_invoice else None,
                ).id
            if self.is_invoice:
                return SalesService.finalize_invoice(
                    session,
                    cart=self.cart,
                    payment_method=final_method,
                    amount_tendered=total_tendered,
                    client_id=self.client_id,
                    payment_breakdown=breakdown,
                ).sale_id
            return SalesService.finalize_sale(
                session,
                cart=self.cart,
                payment_method=final_method,
                amount_tendered=total_tendered,
                payment_breakdown=breakdown,
            ).id

    def _set_frozen_style(self, frozen: bool):
        for widget in (self.cart_table, self.client_label, self.header_widget, self.ticket_title, self.ticket_date, self.cart_input, self.ticket_total_lbl):
            widget.setProperty("frozen", frozen)
            widget.style().unpolish(widget)
            widget.style().polish(widget)

    def _reset_frozen(self):
        """Forgets the paid-ticket breakdown, change and total."""
        self._frozen_breakdown = []
        self._frozen_change    = 0.0
        self._frozen_total     = 0.0

    def _show_paid_view(self):
        """A paid ticket's look: frozen colours, the Total/Change footer in
        place of the input, no running total. Call before _refresh_cart(),
        which draws rows in the frozen colours."""
        self._set_frozen_style(True)
        self._update_payment_footer()
        self.input_stack.setCurrentIndex(1)
        self.ticket_total_lbl.setVisible(False)

    def _show_open_view(self):
        """A ticket being built: normal colours, the input and running total."""
        self._set_frozen_style(False)
        self.input_stack.setCurrentIndex(0)
        self.ticket_total_lbl.setVisible(True)

    def _freeze_ticket(self, breakdown: list[dict], change: float):
        self.sale_finished     = True
        self._clear_open_ticket()  # a real Sale/Invoice row now covers this ticket
        self._frozen_breakdown = breakdown
        self._frozen_change    = change
        self._frozen_total     = self.cart.total
        self.cart_input.clear()
        self._show_paid_view()
        self._refresh_cart(select_last=True)
        self._open_drawer()
        self.cart_table.setFocus()

    def _update_payment_footer(self):
        if not self.cart.entries:
            # Nothing was paid: blank, also on the customer display, which
            # shows these labels whenever the tab is finished.
            self.footer_total_lbl.setText("")
            self.footer_change_lbl.setText("")
            return
        total_str = f"{self._frozen_total:.2f}"
        self.footer_total_lbl.setText(f"Total  {total_str}")
        if self._frozen_change > 0:
            change_str = f"{self._frozen_change:.2f}"
            self.footer_change_lbl.setText(f"Change  -{change_str}")
        else:
            self.footer_change_lbl.setText("")

    def _unfreeze_ticket(self):
        self.sale_finished     = False
        self._reset_frozen()
        self._current_sale_id = None
        self.cart.clear()
        self._show_open_view()
        self.client_label.hide()
        self.client_id = None
        self.is_invoice = False
        self._refresh_cart()
        self.cart_table.setFocus()

    def _reopen_ticket(self):
        """Make the tab's just-frozen sale editable again, reloaded from its DB snapshot."""
        if not self.sale_finished or self._current_sale_id is None:
            return
        if self._reopened_on_another_tab(self._current_sale_id):
            self._show_overlay("Ticket already opened")
            return
        if self._invoice_send_in_progress and self._sending_sale_id == self._current_sale_id:
            # invoice is being sent cant be opened
            self._show_overlay("Invoice is being sent")
            return
        with get_session() as session:
            sale = SalesService.get_by_id(session, self._current_sale_id)
            if not sale:
                self._show_overlay("Sale not found")
                return
            # Unable to open sale or refund if not in the same mode
            if sale.is_refund and not self.cart.is_refund:
                self._show_overlay("Refund can only be opened in refund mode")
                return
            if not sale.is_refund and self.cart.is_refund:
                self._show_overlay("Sale can only be opened outside refund mode")
                return

            if sale.invoice is not None and sale.invoice.sent_at is not None:
                self._show_overlay("This invoice had already been sent")
                return
            self.cart.entries = Cart.from_snapshot(sale.cart_snapshot).entries
            self._attach_sale_client(sale)
            # Lines already on the saved sale keep their quantity; only
            # items added after reopening can be increased/decreased.
            for entry in self.cart.entries:
                if isinstance(entry, CartItem):
                    entry.locked = True

        self.sale_finished = False
        self._reset_frozen()
        # self._current_sale_id stays set: next payment overwrites this sale in place.
        self._show_open_view()
        self._refresh_cart()
        self.cart_table.setFocus()

    def _attach_sale_client(self, sale: Sale):
        """Puts the ticket's client state back to the loaded sale's own: its
        invoice's client (VAT treatment from the country frozen on the
        invoice), or none for a plain receipt. The cart snapshot only holds
        the lines, so without this the previous ticket's client — and whether
        it was domestic — carried over, pricing lines added after a reopen
        wrongly and repaying a receipt as an invoice for that client. The
        saved lines aren't retaxed: they keep what was charged."""
        invoice = sale.invoice
        if invoice is not None:
            self.client_label.setText("INVOICE - " + invoice.client_name)
            self.client_label.show()
        else:
            self.client_label.hide()
        self.is_invoice = invoice is not None
        self.client_id = invoice.client_id if invoice is not None else None
        self.cart.is_domestic = invoice is None or invoice.client_country == BELGIUM

    @staticmethod
    def _todays_sale_ids() -> list[int]:
        """Today's completed sale ids, oldest first. Read fresh on every
        browse, not kept: that way it has every tab's sales, loses the ones
        a Z report purged, and starts over after midnight."""
        with get_session() as session:
            sales = SalesService.get_sales_range(session, date.today(), date.today())
            return [sale.id for sale in reversed(sales)]

    def _browse_index(self, sale_ids: list[int]) -> int:
        """This tab's position within `sale_ids`, for _previous_sale()/
        _next_sale() to step by ±1. len(sale_ids) — one past the end — if
        the currently shown sale isn't in the list: a blank/new ticket, or a
        sale from a previous day."""
        if self._current_sale_id in sale_ids:
            return sale_ids.index(self._current_sale_id)
        return len(sale_ids)

    def _previous_sale(self):
        if self.cart_active and not self.sale_finished:
            self._show_overlay("Sale active")
            return
        sale_ids = self._todays_sale_ids()
        idx = self._browse_index(sale_ids)
        if idx <= 0:
            self._show_overlay("No earlier sales")
            return
        self._show_sale_at(sale_ids[idx - 1])
        self.cart_table.setFocus()

    def _next_sale(self):
        if self.cart_active and not self.sale_finished:
            self._show_overlay("Sale active")
            return
        if not self.sale_finished:
            self._show_overlay("No later sales")
            return
        sale_ids = self._todays_sale_ids()
        idx = self._browse_index(sale_ids)
        if idx >= len(sale_ids) - 1:
            self._show_overlay("No later sales")
            return
        self._show_sale_at(sale_ids[idx + 1])
        self.cart_table.setFocus()

    def _show_sale_at(self, sale_id: int):
        """Loads the given Sale by id into the ticket view —
        used both by prev/next browsing and by anything jumping straight to
        a specific sale"""
        self._current_sale_id = sale_id

        with get_session() as session:
            sale = SalesService.get_by_id(session, self._current_sale_id)
            if not sale:
                self._show_overlay("Sale not found")
                return
            self.cart.entries = Cart.from_snapshot(sale.cart_snapshot).entries
            self._attach_sale_client(sale)

        self.sale_finished      = True
        if sale.payment_breakdown:
            self._frozen_breakdown = json.loads(sale.payment_breakdown)
        else:
            self._frozen_breakdown = [{"method": sale.payment_method, "amount": sale.final_amount + (sale.change_given or 0.0)}]
        self._frozen_change    = sale.change_given or 0.0
        self._frozen_total     = sale.final_amount
        self._show_paid_view()
        self.ticket_date.setText(format_local(sale.created_at, "%d-%m-%Y %H:%M"))
        self._refresh_cart()


    def _print_ticket(self):
        if self._current_sale_id is None:
            return
        with get_session() as session:
            sale = SalesService.get_by_id(session, self._current_sale_id)
            if not sale:
                self._show_overlay("Sale not found")
                return
            try:
                ReceiptService.print_receipt(session, sale)
            except PrinterError as e:
                self._show_overlay(str(e), kind="info" if isinstance(e, PrinterNotResponding) else "error")


    def _send_invoice(self):
        """Transmits the invoice (Peppol) and locks it: SalesService.update_sale()
        refuses to touch a sale once its invoice.sent_at is set, so this is the
        point of no return — corrections after this go through a credit note."""
        if self._invoice_send_in_progress:
            return
        if self._current_sale_id is None:
            return
        if self.reopened_ticket:
            # Sending locks the sale, so the payment that saves these edits
            # would then be refused.
            self._show_overlay("Pay the reopened ticket before sending it")
            return
        if self._reopened_on_another_tab(self._current_sale_id):
            self._show_overlay("Ticket already opened")
            return

        with get_session() as session:
            sale = SalesService.get_by_id(session, self._current_sale_id)
            invoice = sale.invoice if sale is not None else None

            if not invoice:
                self._show_overlay("This sale has no invoice")
                return

            if invoice.sent_at is not None:
                sent_str = format_local(invoice.sent_at, "%d-%m-%Y %H:%M")
                self._show_overlay(f"Already sent at {sent_str}")
                return

            erp_config = get_erp_data(session)
            if not all(erp_config.values()):
                self._show_overlay("ERP is not configured", kind="error")
                return

            if QMessageBox.question(
                self, "Send invoice",
                "Send this invoice?",
            ) != QMessageBox.StandardButton.Yes:
                return

            invoice_data = generate_invoice_data(invoice=invoice)

        # The session above is closed before starting the worker — ErpService's
        # HTTP calls are blocking (create_post_invoice + send_invoice is many
        # sequential round trips) and a SQLAlchemy Session isn't safe to hold
        # open across threads.
        # No overlays from here on: the send runs in the background and the
        # cashier keeps working — InvoiceSendWorker logs the outcome.
        self._invoice_send_in_progress = True
        self._sending_sale_id = self._current_sale_id
        # Peppol is only for Belgian clients; a foreign one gets it by email only.
        is_domestic = invoice_data["to"]["country"] == BELGIUM
        self._invoice_worker = InvoiceSendWorker(ErpService(**erp_config), invoice_data,
                                                 use_peppol=INVOICE_USE_PEPPOL and is_domestic,
                                                 use_email=INVOICE_USE_EMAIL)
        # Bind the sale now: the cashier may switch tab/ticket before the
        # worker finishes, and it's this sale that must be locked.
        self._invoice_worker.succeeded.connect(
            partial(self._on_invoice_send_succeeded, self._current_sale_id)
        )
        self._invoice_worker.failed.connect(
            partial(self._on_invoice_send_failed, invoice_data["inv_num"])
        )
        self._invoice_worker.finished.connect(self._invoice_worker.deleteLater)
        self._invoice_worker.start()

    def _on_invoice_send_succeeded(self, sale_id: int, invoice_id: int, inv_num: str, message: str):
        self._invoice_send_in_progress = False
        try:
            with get_session() as session:
                SalesService.mark_invoice_sent(session, sale_id)
        except ValueError as e:
            logger.error("Invoice %s sent, but sale %s could not be locked: %s", inv_num, sale_id, e)

    def _on_invoice_send_failed(self, inv_num: str, message: str):
        """The one ERROR line of a failed send: it lights the error badge,
        which is how the cashier learns of it (the send runs in the
        background, so there's no overlay). Not locked: Send can retry."""
        self._invoice_send_in_progress = False
        logger.error("Invoice %s NOT sent: %s", inv_num, message)

    def _open_drawer(self):
        with get_session() as session:
            try:
                ReceiptService.open_drawer(session)
            except PrinterError as e:
                self._show_overlay(str(e), kind="info" if isinstance(e, PrinterNotResponding) else "error")

    def _get_selected_entry_index(self) -> int | None:
        """Index into cart.entries for the selected row; None for divider/non-entry rows."""
        if self.sale_finished:
            return None
        row = self.cart_table.currentRow()
        if not 0 <= row < len(self._row_to_entry):
            return None
        return self._row_to_entry[row]

    def _adjustable_selected_item(self) -> CartItem | None:
        """The selected line if + / − may change its quantity: an item with
        a set quantity, not weighed, not a reversal and not locked (already
        saved on a reopened sale). None otherwise, also while a partial
        payment is outstanding (with an overlay saying so)."""
        if self._guard_payment_in_progress():
            return None
        idx = self._get_selected_entry_index()
        if idx is None:
            return None
        entry = self.cart.entries[idx]
        if (not isinstance(entry, CartItem) or entry.locked or entry.quantity is None
                or entry.is_reversal or entry.unit in WEIGHT_UNITS):
            return None
        return entry

    def _increase_product(self):
        entry = self._adjustable_selected_item()
        if entry is None or entry.has_reversal:
            return
        # Grow the line away from zero — more returned on a refund line.
        entry.quantity += -1 if entry.quantity < 0 else 1
        self.cart.sync_promo_discounts()
        self._refresh_cart()

    def _decrease_product(self):
        entry = self._adjustable_selected_item()
        if entry is None or abs(entry.quantity) <= 1:
            return
        entry.quantity -= -1 if entry.quantity < 0 else 1
        self.cart.sync_promo_discounts()
        self._refresh_cart()

    def _read_amount_input(self) -> float | None:
        text = self.cart_input.text().strip()
        if not text:
            return None
        try:
            if text.startswith('-'):
                return min(float(text), 0.0)
            return max(0.0, float(text))
        except ValueError:
            return None

    def _reject_bare_amount(self, query: str) -> bool:
        """A bare "." (or the numpad's "0.", "-0." …) is an unfinished amount,
        not a quantity — float() would choke on it or yield 0. Shows an
        overlay and clears the input; returns True if the caller should stop.
        A lone "-" is let through: it means "take one off", which
        _typed_quantity() resolves once the product is known."""
        if query and query != "-" and not any(ch in "123456789" for ch in query):
            self._show_overlay("Enter a valid amount")
            self.cart_input.clear()
            return True
        return False

    def _refuse_negative_on_invoice(self, quantity: float | None) -> bool:
        """A regular invoice can't take an item back (SalesService refuses it
        at payment too): refused as the line is added, with the reason on
        screen and the input cleared. True if the caller should stop."""
        if self.is_invoice and not self.cart.is_refund and quantity is not None and quantity < 0:
            self._show_overlay(NEGATIVE_INVOICE_LINE_MSG)
            self.cart_input.clear()
            return True
        return False

    def _typed_quantity(self, query: str, product) -> float | None:
        """The line quantity for an amount typed before adding a product.
        Under 1, a weight/volume item takes it as its exact weight; any
        other item just goes in as a single unit (sign kept for refunds).
        A lone "-" is -1, but only for a fixed-price, non-weight item — a
        weight or open-price item needs a real amount, so it's refused:
        overlay shown, input cleared, None returned (the caller stops).
        Open-price items with an amount don't come through here — their
        amount is the price."""
        if query == "-":
            if product.unit in WEIGHT_UNITS or product.is_open_price:
                self._show_overlay("Enter a valid amount")
                self.cart_input.clear()
                return None
            return -1
        amount = float(query)
        if abs(amount) < 1:
            if product.unit in WEIGHT_UNITS:
                return amount
            return -1 if amount < 0 else 1
        return amount if product.unit in WEIGHT_UNITS else int(round(amount))

    def set_admin(self, active: bool):
        """Admin mode is switched on from the Settings screen's Buttons tab;
        POS only needs to know it for its admin-only actions."""
        self.isAdmin = active

    def _show_overlay(self, message: str, kind: str = "info"):
        self.overlay.show_message(message, kind=kind)

    def set_client(self, client_id: int, client_name: str):
        if client_id and client_name:
            # A client of another country changes the prices, so not once part
            # of the total is paid, nor on lines a saved sale already charged.
            if self._guard_payment_in_progress():
                return
            with get_session() as session:
                client = ClientService.get_by_id(session, client_id)
            if client is None:
                self._show_overlay("Client not found", kind="error")
                return
            is_domestic = client.country == BELGIUM
            if self.reopened_ticket and is_domestic != self.cart.is_domestic:
                self._show_overlay("Invoice client cannot change")
                return
            # A finished ticket is cleared by the unfreeze below, so only an
            # open one's negative lines stand in the way of invoicing it.
            if not self.sale_finished and not self.cart.is_refund and self.cart.negative_lines():
                self._show_overlay(NEGATIVE_INVOICE_LINE_MSG)
                return
            if self.sale_finished:
                self._unfreeze_ticket()
            self.client_label.setText("INVOICE — " + client_name)
            self.client_label.show()
            self.client_id = client_id
            self.is_invoice = True
            self.cart.retax_for_client(is_domestic)
            self._refresh_cart(select_last=True)
        self.cart_table.setFocus()

    def add_product_by_id(self, product_id: int):
        if self._barcode_entry_mode:
            # A product tap abandons manual barcode entry first, whatever
            # happens next: the input holds a partial barcode, not a
            # quantity, and must not linger if the tap is then refused.
            self._cancel_barcode_entry()
        if self._guard_payment_in_progress():
            return
        if self._selected_pending_item() is not None:
            self._show_overlay("Enter the pending amount first")
            return

        query = self.cart_input.text().strip()
        if self._reject_bare_amount(query):
            return
        quantity_typed = bool(query)
        with get_session() as session:
            product = ProductService.get_by_id(session, product_id)
            if product is None:
                self.cart_input.clear()
                return
            quantity = self._typed_quantity(query, product) if quantity_typed else 1
            if quantity is None:
                return
            open_price = self._read_amount_input() if product.is_open_price and quantity_typed else None
            if open_price == 0:
                self._show_overlay("Enter a valid amount")
                return
            if self.sale_finished:
                self._unfreeze_ticket()
            if product.unit in WEIGHT_UNITS and not quantity_typed:
                quantity = None
            if open_price is not None:
                # A negative typed price takes the item back off: -1 at the
                # positive price, the same way refunds and reversals do it.
                quantity = -1 if open_price < 0 else 1
                open_price = abs(open_price)
            # After the unfreeze above: a new ticket after a paid invoice isn't one.
            if self._refuse_negative_on_invoice(quantity):
                return
            self.cart.add_product(product, quantity=quantity, price=open_price)
        # Outside the session: this autosaves the ticket through its own session.
        self._refresh_cart(select_last=True)
        self.cart_input.clear()

    def tab_has_open_ticket(self, slot: int) -> bool:
        """Whether V-tab `slot` holds a ticket still being built (lines rung
        up, not yet paid). MainWindow uses it to send RF / CN and show sale to a free tab."""
        s = self._tab_states[slot]
        return (bool(s.cart.entries) or s.is_invoice) and not s.sale_finished

    def set_rf_cn(self, active: bool):
        """Turns refund / credit-note mode on or off for the active tab. While
        on, every product added goes in with a negative quantity, and paying
        pays the (negative) total out. The sale is numbered RF-…, or CN-…
        as an invoice when a client is attached. Stays on across tickets
        until the RF / CN button is pressed again.

        The mode decides the whole ticket's numbering (S/RF, invoice/CN) and
        payment direction, so it must not flip under lines already rung up:
        MainWindow only calls this on a tab without an open ticket, switching
        to a free V-tab first if needed (see MainWindow._toggle_rf_cn())."""
        self._set_rf_cn_mode(active)
        self._refresh_cart()
        self.cart_table.setFocus()

    def show_sale(self, sale_id: int):
        """Shows a sale picked on the Reports screen on the active tab, but
        never over an open ticket. MainWindow switches to a free tab first (see
        MainWindow._show_sale()), so the refusal is only a safety net."""
        if self.tab_has_open_ticket(self._active_tab):
            self._show_overlay(f"V {self._active_tab} is occupied, finish or clear its ticket first")
            return
        self._show_sale_at(sale_id)
