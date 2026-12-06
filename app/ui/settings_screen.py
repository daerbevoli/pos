"""
Settings Screen
Store info, receipt printer, label printer configuration.
Catalog for add/edit/delete categories, shortcuts and promos.
ERP details and connection
Update: version, checking for and installing updates
Logs
"""
import logging

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtGui import QPixmap
from PyQt6.QtWidgets import (
    QApplication,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from app.__version__ import __version__
from app.constants import (
    COLOR_LOGO_PREVIEW_BORDER,
    LOGO_PREVIEW_SIZE,
    MARGIN_SETTINGS,
    SETTINGS_BUTTON_HEIGHT,
    SPACING_MD,
    SPACING_XS,
)
from app.constants.screens import SCREENS
from app.core import update_service
from app.core.admin import admin_code_problem, check_admin_code, set_admin_code
from app.core.database import get_session
from app.core.erp.erp_service import ErpService, same_vat
from app.core.inventory.label_service import LabelPrinterService
from app.core.inventory.product_service import ProductService
from app.core.sale.receipt_service import PrinterError, PrinterNotResponding, ReceiptService
from app.core.settings_service import SettingsService
from app.ui.dialogs.backup_dialog import BackupDialog
from app.ui.dialogs.category_dialog import CategoryDialog
from app.ui.dialogs.numpad_dialog import NumpadDialog
from app.ui.dialogs.promo_dialog import PromoDialog
from app.ui.dialogs.shortcut_dialog import ShortcutDialog
from app.ui.widgets.log_panel import LogPanel
from app.utils.utils import FunctionButton, TapToDismissOverlay

logger = logging.getLogger(__name__)

class SettingsScreen(QWidget):

    settings_saved = pyqtSignal()               # Signal when settings is saved
    navigate = pyqtSignal(int)                  # Navigate through screens
    salesperson_changed = pyqtSignal(str)       # cashier name update for header
    admin_changed = pyqtSignal(bool)            # admin mode toggled, for POS's admin-only actions
    rf_cn_requested = pyqtSignal()              # admin pressed RF / CN: toggle it on the active POS ticket
    customer_display_requested = pyqtSignal()   # show/hide the customer display window
    update_check_requested = pyqtSignal()       # MainWindow runs the (single) update check
    update_now_requested = pyqtSignal()         # MainWindow checks for open tickets, then installs

    is_admin = False

    def __init__(self):
        super().__init__()
        self.overlay = TapToDismissOverlay(parent=self)
        self._logo_path = ""
        self._build_ui()
        self._load()

    def _build_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(*MARGIN_SETTINGS)
        layout.setSpacing(SPACING_MD)

        self.tabs = QTabWidget()    # tabs for logs, general etc
        layout.addWidget(self.tabs)

        general_tab = QWidget()
        left_col = QVBoxLayout(general_tab)

        printers_tab = QWidget()
        printers_row = QHBoxLayout(printers_tab)
        printers_row.setSpacing(15)

        catalog_tab = QWidget()
        catalog_row = QHBoxLayout(catalog_tab)
        catalog_row.setSpacing(15)

        erp_tab = QWidget()
        erp_row = QHBoxLayout(erp_tab)
        erp_row.setSpacing(15)

        update_tab = QWidget()
        update_col = QVBoxLayout(update_tab)

        sc_col = QVBoxLayout()
        cats_col = QVBoxLayout()
        promos_col = QVBoxLayout()

        catalog_row.addLayout(sc_col, 1)
        catalog_row.addLayout(cats_col, 1)
        catalog_row.addLayout(promos_col, 1)

        self.tabs.addTab(catalog_tab, "Catalog")
        self.tabs.addTab(printers_tab, "Connections")
        self.tabs.addTab(erp_tab, "ERP")
        self.tabs.addTab(general_tab, "General")
        self.tabs.addTab(update_tab, "Version")
        self.log_panel = LogPanel()
        self.tabs.addTab(self.log_panel, "Logs")

        # Admin-only tabs: viewable but disabled
        self._admin_pages = (catalog_tab, printers_tab, erp_tab, general_tab, update_tab)
        for page in self._admin_pages:
            page.setObjectName("adminLocked")

        # ── Store info ────────────────────────────────────────────────────────
        store_group = QGroupBox("Store Information")
        store_form = QFormLayout(store_group)

        self.company_name = QLineEdit()
        self.trade_name = QLineEdit()
        self.trade_name.setPlaceholderText("Store name on receipts without a logo")
        self.store_address = QLineEdit()
        self.store_vat = QLineEdit()
        self.store_phone = QLineEdit()
        self.store_email = QLineEdit()
        self.currency = QLineEdit()
        self.currency.setPlaceholderText("e.g. €")
        self.receipt_footer = QLineEdit()
        self.browse_logo = QPushButton("Browse Logo")
        self.browse_logo.clicked.connect(self._load_logo)

        self.logo_preview = QLabel()
        self.logo_preview.setFixedSize(*LOGO_PREVIEW_SIZE)
        self.logo_preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.logo_preview.setStyleSheet(f"border: 1px solid {COLOR_LOGO_PREVIEW_BORDER};")

        logo_row = QHBoxLayout()
        logo_row.addWidget(self.browse_logo)
        logo_row.addWidget(self.logo_preview)
        logo_row.addStretch()

        store_form.addRow("Company Name:", self.company_name)
        store_form.addRow("Trade Name:", self.trade_name)
        store_form.addRow("Address:", self.store_address)
        store_form.addRow("Phone:", self.store_phone)
        store_form.addRow("Vat Number:", self.store_vat)
        store_form.addRow("Email: ", self.store_email)
        store_form.addRow("Currency Symbol:", self.currency)
        store_form.addRow("Receipt Footer:", self.receipt_footer)
        store_form.addRow("Logo:", logo_row)
        left_col.addWidget(store_group)

        admin_group = QGroupBox("Admin")
        admin_row = QHBoxLayout(admin_group)
        self.btn_admin_code = QPushButton("Change Admin Code")
        self.btn_admin_code.clicked.connect(self._change_admin_code)
        admin_row.addWidget(self.btn_admin_code)
        admin_row.addStretch()
        left_col.addWidget(admin_group)

        left_col.addStretch()

        # ── Update tab: about + updates ──────────────────────────────────────
        about_group = QGroupBox("About")
        about_row = QHBoxLayout(about_group)
        self.version_label = QLabel(f"SuperPOS version {__version__}")
        about_row.addWidget(self.version_label)
        about_row.addStretch()
        update_col.addWidget(about_group)

        update_group = QGroupBox("Update")
        update_layout = QVBoxLayout(update_group)
        self.update_status = QLabel()
        self.btn_check_update = QPushButton("Check for Updates")
        self.btn_check_update.clicked.connect(self._check_update)
        self.btn_update_now = QPushButton("Update Now")
        self.btn_update_now.clicked.connect(self.update_now_requested.emit)
        update_btn_row = QHBoxLayout()
        update_btn_row.addWidget(self.btn_check_update)
        update_btn_row.addWidget(self.btn_update_now)
        update_btn_row.addStretch()
        update_layout.addWidget(self.update_status)
        update_layout.addLayout(update_btn_row)
        update_col.addWidget(update_group)
        update_col.addStretch()
        if update_service.enabled():
            self.show_update_result(update_service.downloaded_update())
        else:
            self.btn_check_update.setEnabled(False)
            self.btn_update_now.hide()
            self.update_status.setText("Updates only work in the installed Windows version.")

        # ── Categories ─────────────────────────────────────────────
        cats_group = QGroupBox("Categories")
        cats_layout = QVBoxLayout(cats_group)
        self.categories_list = QListWidget()
        self.categories_list.setSelectionBehavior(QListWidget.SelectionBehavior.SelectRows)
        cats_layout.addWidget(self.categories_list)
        cats_col.addWidget(cats_group)
        self._reload_categories()
        btn_add = FunctionButton("Add")
        btn_add.clicked.connect(self._on_add_cat)
        btn_remove = FunctionButton("Remove")
        btn_remove.clicked.connect(self._on_remove_cat)
        btn_edit = FunctionButton("Edit")
        btn_edit.clicked.connect(self._on_edit_cat)
        cats_btn_layout = QHBoxLayout()
        cats_btn_layout.addWidget(btn_add)
        cats_btn_layout.addWidget(btn_edit)
        cats_btn_layout.addWidget(btn_remove)
        cats_col.addLayout(cats_btn_layout)

        # ── Promos ─────────────────────────────────────────────────
        promos_group = QGroupBox("Promos")
        promos_layout = QVBoxLayout(promos_group)
        self.promos_list = QListWidget()
        self.promos_list.setSelectionBehavior(QListWidget.SelectionBehavior.SelectRows)
        promos_layout.addWidget(self.promos_list)
        promos_col.addWidget(promos_group)
        self._reload_promos()
        btn_add_promo = FunctionButton("Add")
        btn_add_promo.clicked.connect(self._on_add_promo)
        btn_edit_promo = FunctionButton("Edit")
        btn_edit_promo.clicked.connect(self._on_edit_promo)
        btn_remove_promo = FunctionButton("Remove")
        btn_remove_promo.clicked.connect(self._on_remove_promo)
        promos_btn_layout = QHBoxLayout()
        promos_btn_layout.addWidget(btn_add_promo)
        promos_btn_layout.addWidget(btn_edit_promo)
        promos_btn_layout.addWidget(btn_remove_promo)
        promos_col.addLayout(promos_btn_layout)


        # ── Shortcuts ─────────────────────────────────────────────────
        sc_group = QGroupBox("Shortcuts")
        sc_layout = QVBoxLayout(sc_group)
        self.shortcuts_list = QListWidget()
        self.shortcuts_list.setSelectionBehavior(QListWidget.SelectionBehavior.SelectRows)
        sc_layout.addWidget(self.shortcuts_list)
        sc_col.addWidget(sc_group)
        self._reload_shortcuts()
        btn_add_sc = FunctionButton("Add")
        btn_add_sc.clicked.connect(self._on_add_sc)
        btn_edit_sc = FunctionButton("Edit")
        btn_edit_sc.clicked.connect(self._on_edit_sc)
        btn_remove_sc = FunctionButton("Remove")
        btn_remove_sc.clicked.connect(self._on_remove_sc)
        sc_btn_layout = QHBoxLayout()
        sc_btn_layout.addWidget(btn_add_sc)
        sc_btn_layout.addWidget(btn_edit_sc)
        sc_btn_layout.addWidget(btn_remove_sc)
        sc_col.addLayout(sc_btn_layout)

        # ── Receipt printer config ────────────────────────────────────────────────────
        printer_group = QGroupBox("Receipt Printer (USB)")
        printer_form = QFormLayout(printer_group)

        self.receipt_vendor = QLineEdit()
        self.receipt_vendor.setPlaceholderText("e.g. 0x04b8")
        self.receipt_product = QLineEdit()
        self.receipt_product.setPlaceholderText("e.g. 0x0202")

        printer_form.addRow("Vendor ID:", self.receipt_vendor)
        printer_form.addRow("Product ID:", self.receipt_product)

        test_btn = QPushButton("Test Print")
        test_btn.clicked.connect(self._test_print)
        printer_form.addRow("", test_btn)
        printers_row.addWidget(printer_group, 1)

        # ── Label printer config ─────────────────────────────────────────────
        label_group = QGroupBox("Label Printer (USB)")
        label_form = QFormLayout(label_group)

        self.label_vendor = QLineEdit()
        self.label_vendor.setPlaceholderText("e.g. 0x1504")
        self.label_product = QLineEdit()
        self.label_product.setPlaceholderText("e.g. 0x0037")

        label_form.addRow("Vendor ID:", self.label_vendor)
        label_form.addRow("Product ID:", self.label_product)

        label_test_btn = QPushButton("Test Print")
        label_test_btn.clicked.connect(self._test_print_label)
        label_form.addRow("", label_test_btn)
        printers_row.addWidget(label_group, 1)

        # ── Customer display ─────────────────────────────────────────────────
        display_group = QGroupBox("Customer Display")
        display_form = QFormLayout(display_group)
        self.display_size = QSpinBox()
        self.display_size.setRange(30, 200)
        self.display_size.setSingleStep(10)
        self.display_size.setSuffix(" %")
        self.display_size.setToolTip("Text size on the customer display, on top of fitting it to its screen")
        display_form.addRow("Size:", self.display_size)
        printers_row.addWidget(display_group, 1)

        # ── ERP ─────────────────────────────────────────────
        erp_group = QGroupBox("ERP Information")
        erp_form = QFormLayout(erp_group)

        self.erp_url = QLineEdit()
        self.erp_url.setPlaceholderText("https://mycompany.odoo.com")
        self.erp_db = QLineEdit()
        self.erp_api_key = QLineEdit()
        self.erp_api_key.setEchoMode(QLineEdit.EchoMode.Password)

        erp_form.addRow("URL:", self.erp_url)
        erp_form.addRow("Database:", self.erp_db)
        erp_form.addRow("API Key:", self.erp_api_key)

        erp_test_btn = QPushButton("Test ERP")
        erp_test_btn.clicked.connect(self._test_erp_connection)
        erp_form.addRow("", erp_test_btn)
        erp_row.addWidget(erp_group)

        # ── Buttons ─────────
        buttons_group = QGroupBox("Buttons")
        buttons_layout = QHBoxLayout(buttons_group)
        buttons_layout.setSpacing(SPACING_XS)
        self.btn_admin   = FunctionButton("Admin", "secFunc")
        self.btn_rf_cn   = FunctionButton("Refund / Creditnote", "secFunc")
        self.btn_reports = FunctionButton("Reports", "secFunc")
        self.btn_backup = FunctionButton("Backup", "secFunc")
        self.btn_customer_display = FunctionButton("Customer Display", "secFunc")
        self.btn_close_pos = FunctionButton("Close POS", "closePosBtn")
        self.btn_admin.clicked.connect(self._admin)
        self.btn_rf_cn.clicked.connect(self._rf_cn)
        self.btn_reports.clicked.connect(self._open_reports)
        self.btn_backup.clicked.connect(self._backup)
        self.btn_customer_display.clicked.connect(self._customer_display)
        self.btn_close_pos.clicked.connect(self._close_pos)
        for btn in (self.btn_admin, self.btn_rf_cn, self.btn_reports, self.btn_backup,
                    self.btn_customer_display, self.btn_close_pos):
            buttons_layout.addWidget(btn, 1)
        layout.addWidget(buttons_group)

        ok_btn = FunctionButton("OK", "okBtn")
        ok_btn.clicked.connect(self._on_ok)
        layout.addWidget(ok_btn)
        layout.addStretch()

        # One height for every button on this screen, whichever tab it is on
        for btn in self.findChildren(QPushButton):
            btn.setFixedHeight(SETTINGS_BUTTON_HEIGHT)

        self._apply_admin_lock()

    def _apply_admin_lock(self):
        """Disable admin pages if not admin"""
        for page in self._admin_pages:
            page.setEnabled(self.is_admin)

    def _show_logo_preview(self, path: str):
        pixmap = QPixmap(path)
        if not pixmap.isNull():
            pixmap = pixmap.scaled(
                self.logo_preview.size(),
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            self.logo_preview.setPixmap(pixmap)

    def _load_logo(self):
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Select Logo",
            "",
            "Images (*.png *.jpg *.jpeg *.bmp *.gif *.webp)"
        )
        if path:
            self._logo_path = path
            self._show_logo_preview(path)

    def _load(self):
        with get_session() as session:
            s = SettingsService.get_all(session)
        self.company_name.setText(s.get("company_name", ""))
        self.trade_name.setText(s.get("trade_name", ""))
        self.store_address.setText(s.get("store_address", ""))
        self.store_vat.setText(s.get("store_vat", ""))
        self.store_phone.setText(s.get("store_phone", ""))
        self.store_email.setText(s.get("store_email", ""))
        self.currency.setText(s.get("currency_symbol", "€"))
        self.receipt_footer.setText(s.get("receipt_footer", ""))
        self.receipt_vendor.setText(s.get("receipt_printer_vendor_id", ""))
        self.receipt_product.setText(s.get("receipt_printer_product_id", ""))
        self.label_vendor.setText(s.get("label_printer_vendor_id", ""))
        self.label_product.setText(s.get("label_printer_product_id", ""))
        self.display_size.setValue(int(s.get("customer_display_size_pct", "100")))
        self.erp_url.setText(s.get("erp_url", ""))
        self.erp_db.setText(s.get("erp_db", ""))
        self.erp_api_key.setText(s.get("erp_api_key", ""))
        self._logo_path = s.get("logo_path", "")
        if self._logo_path:
            self._show_logo_preview(self._logo_path)

    def _reload_categories(self):
        """Repopulate the list from the DB, stashing each category id on its item."""
        self.categories_list.clear()
        with get_session() as session:
            for cat in ProductService.get_all_categories(session):
                item = QListWidgetItem(cat.name)
                item.setData(Qt.ItemDataRole.UserRole, cat.id)
                self.categories_list.addItem(item)

    def _selected_category(self):
        """Return (id, name) of the selected category, or (None, None)."""
        item = self.categories_list.currentItem()
        if item is None:
            return None, None
        return item.data(Qt.ItemDataRole.UserRole), item.text()

    def _category_names(self):
        return [self.categories_list.item(i).text() for i in range(self.categories_list.count())]

    def _on_add_cat(self):
        dialog = CategoryDialog(parent=self, existing_names=self._category_names())
        if not dialog.exec():
            return
        with get_session() as session:
            created = ProductService.create_category(session, dialog.cat_name)
        if created is None:
            self._show_overlay("Category already exists")
        self._reload_categories()

    def _on_edit_cat(self):
        cat_id, cat_name = self._selected_category()
        if cat_id is None:
            return
        dialog = CategoryDialog(parent=self, cat_name=cat_name, existing_names=self._category_names())
        if not dialog.exec() or dialog.cat_name == cat_name:
            return
        with get_session() as session:
            renamed = ProductService.rename_category(session, cat_id, dialog.cat_name)
        if renamed is None:
            self._show_overlay("Category name already exist")
        self._reload_categories()

    def _on_remove_cat(self):
        cat_id, cat_name = self._selected_category()
        if cat_id is None:
            return
        confirm = QMessageBox.question(
            self,
            "Remove Category",
            f"Remove “{cat_name}”?\nProducts in this category will be left uncategorized.",
        )
        if confirm != QMessageBox.StandardButton.Yes:
            return
        with get_session() as session:
            ProductService.delete_category(session, cat_id)
        self._reload_categories()

    def _reload_promos(self):
        """Repopulate the list from the DB, stashing each promo id on its item."""
        self.promos_list.clear()
        with get_session() as session:
            for promo in ProductService.get_all_promos(session):
                count = len(ProductService.get_promo_items(session, promo.id))
                products_text = f"{count} product{'s' if count != 1 else ''}"
                dates_text = f"{promo.start_date } → {promo.end_date}" if promo.end_date else "Indefinite"
                label = f"{promo.name} — {products_text} — {dates_text}"
                if not promo.is_active:
                    label += " (inactive)"
                elif not promo.is_current:
                    label += " (finished)"
                item = QListWidgetItem(label)
                item.setData(Qt.ItemDataRole.UserRole, promo.id)
                self.promos_list.addItem(item)

    def _selected_promo_id(self):
        item = self.promos_list.currentItem()
        if item is None:
            return None
        return item.data(Qt.ItemDataRole.UserRole)

    def _promo_names(self):
        """Raw promo names for uniqueness checks — the list widget shows a
        formatted label (with discount/active info), not the bare name."""
        with get_session() as session:
            return [p.name for p in ProductService.get_all_promos(session)]

    def _on_add_promo(self):
        dialog = PromoDialog(parent=self, existing_names=self._promo_names())
        if not dialog.exec():
            return
        with get_session() as session:
            created = ProductService.create_promo(
                session, dialog.promo_name, dialog.start_date,
                dialog.end_date, dialog.is_active,
            )
            if created is None:
                self._show_overlay("Promo already exists")
            else:
                ProductService.set_promo_items(session, created.id, dialog.items)
        self._reload_promos()

    def _on_edit_promo(self):
        promo_id = self._selected_promo_id()
        if promo_id is None:
            return
        with get_session() as session:
            promo = next((p for p in ProductService.get_all_promos(session) if p.id == promo_id), None)
            if not promo:
                return
            items = [
                {
                    "product_id": pi.product_id,
                    "discount_type": pi.discount_type,
                    "discount_value": pi.discount_value,
                }
                for pi in ProductService.get_promo_items(session, promo_id)
            ]
            promo_name, start_date, end_date, is_active = (
                promo.name, promo.start_date, promo.end_date, promo.is_active,
            )
        dialog = PromoDialog(
            parent=self, promo_name=promo_name, start_date=start_date,
            end_date=end_date, is_active=is_active,
            existing_names=self._promo_names(), items=items,
        )
        if not dialog.exec():
            return
        with get_session() as session:
            updated = ProductService.update_promo(
                session, promo_id, dialog.promo_name, dialog.start_date,
                dialog.end_date, dialog.is_active,
            )
            if updated is None:
                self._show_overlay("Promo name already in use")
            else:
                ProductService.set_promo_items(session, promo_id, dialog.items)
        self._reload_promos()

    def _on_remove_promo(self):
        promo_id = self._selected_promo_id()
        if promo_id is None:
            return
        confirm = QMessageBox.question(
            self,
            "Remove Promo",
            "Remove this promo?",
        )
        if confirm != QMessageBox.StandardButton.Yes:
            return
        with get_session() as session:
            ProductService.delete_promo(session, promo_id)
        self._reload_promos()

    def _reload_shortcuts(self):
        """Repopulate the list from the DB, stashing each shortcut id on its item."""
        self.shortcuts_list.clear()
        with get_session() as session:
            for sc in ProductService.get_all_shortcuts(session):
                item = QListWidgetItem(sc.name)
                item.setData(Qt.ItemDataRole.UserRole, sc.id)
                self.shortcuts_list.addItem(item)

    def _selected_shortcut(self):
        """Return (id, name) of the selected shortcut, or (None, None)."""
        item = self.shortcuts_list.currentItem()
        if item is None:
            return None, None
        return item.data(Qt.ItemDataRole.UserRole), item.text()

    def _shortcut_names(self):
        return [self.shortcuts_list.item(i).text() for i in range(self.shortcuts_list.count())]

    def _on_add_sc(self):
        dialog = ShortcutDialog(parent=self, existing_names=self._shortcut_names())
        if not dialog.exec():
            return
        with get_session() as session:
            created = ProductService.create_shortcut(session, dialog.sc_name)
            if created is None:
                self._show_overlay("Shortcut already exists")
            else:
                ProductService.set_shortcut_items(session, created.id, dialog.product_ids)
        self._reload_shortcuts()

    def _on_edit_sc(self):
        sc_id, sc_name = self._selected_shortcut()
        if sc_id is None:
            return
        with get_session() as session:
            product_ids = ProductService.get_shortcut_product_ids(session, sc_id)
        dialog = ShortcutDialog(
            parent=self,
            sc_name=sc_name,
            product_ids=product_ids,
            existing_names=self._shortcut_names(),
        )
        if not dialog.exec():
            return
        with get_session() as session:
            if dialog.sc_name != sc_name:
                renamed = ProductService.rename_shortcut(session, sc_id, dialog.sc_name)
                if renamed is None:
                    self._show_overlay("Shortcut name already in use")
                    return
            ProductService.set_shortcut_items(session, sc_id, dialog.product_ids)
        self._reload_shortcuts()

    def _on_remove_sc(self):
        sc_id, sc_name = self._selected_shortcut()
        if sc_id is None:
            return
        confirm = QMessageBox.question(
            self,
            "Remove Shortcut",
            f"Remove “{sc_name}”?\nThe products themselves are not affected.",
        )
        if confirm != QMessageBox.StandardButton.Yes:
            return
        with get_session() as session:
            ProductService.delete_shortcut(session, sc_id)
        self._reload_shortcuts()

    def _save(self):
        with get_session() as session:
            SettingsService.set(session, "company_name", self.company_name.text())
            SettingsService.set(session, "trade_name", self.trade_name.text())
            SettingsService.set(session, "store_address", self.store_address.text())
            SettingsService.set(session, "store_phone", self.store_phone.text())
            SettingsService.set(session, "store_vat", self.store_vat.text())
            SettingsService.set(session, "store_email", self.store_email.text())
            SettingsService.set(session, "currency_symbol", self.currency.text())
            SettingsService.set(session, "receipt_footer", self.receipt_footer.text())
            SettingsService.set(session, "receipt_printer_vendor_id", self.receipt_vendor.text())
            SettingsService.set(session, "receipt_printer_product_id", self.receipt_product.text())
            SettingsService.set(session, "label_printer_vendor_id", self.label_vendor.text())
            SettingsService.set(session, "label_printer_product_id", self.label_product.text())
            SettingsService.set(session, "customer_display_size_pct", str(self.display_size.value()))
            SettingsService.set(session, "erp_url", self.erp_url.text().strip().rstrip("/"))
            SettingsService.set(session, "erp_db", self.erp_db.text().strip())
            SettingsService.set(session, "erp_api_key", self.erp_api_key.text().strip())
            if getattr(self, "_logo_path", ""):
                SettingsService.set(session, "logo_path", self._logo_path)
        self.settings_saved.emit()

    def _on_ok(self):
        self._save()
        self.tabs.setCurrentIndex(0)
        self.navigate.emit(SCREENS["pos"])

    def _admin(self):
        """Toggles admin mode: switching it on takes the admin code, switching
        it off doesn't."""
        if self.is_admin:
            self.is_admin = False
            logger.info("Admin mode disabled")
            self._apply_admin_lock()
            self.admin_changed.emit(False)
            with get_session() as session:
                cashier = SettingsService.get(session, "cashier_name", "Cashier")
            self.salesperson_changed.emit(cashier)
            return
        dialog = NumpadDialog(title="Admin code", parent=self, masked=True)
        if not dialog.exec():
            return
        if not check_admin_code(dialog.value):
            logger.warning("Admin mode refused: code incorrect")
            self._show_overlay("Code incorrect")
            return
        self.is_admin = True
        logger.info("Admin mode enabled")
        self._apply_admin_lock()
        self.admin_changed.emit(True)
        self.salesperson_changed.emit("Admin")

    def _ask_code(self, title: str) -> str | None:
        dialog = NumpadDialog(title=title, parent=self, masked=True)
        return dialog.value if dialog.exec() else None

    def _change_admin_code(self):
        """Admin only: the new code typed twice, so a typo can't lock the
        admin out."""
        if not self.is_admin:
            self._show_overlay("Only admin")
            logger.info("Admin code change refused: not in admin mode")
            return
        code = self._ask_code("New admin code")
        if code is None:
            return
        problem = admin_code_problem(code)
        if problem:
            self._show_overlay(problem)
            return
        if self._ask_code("Repeat new admin code") != code:
            self._show_overlay("Codes do not match")
            return
        set_admin_code(code)
        self._show_overlay("Admin code changed")

    def _rf_cn(self):
        """Asks MainWindow to toggle refund / credit-note mode on the active
        POS ticket (see MainWindow._toggle_rf_cn())."""
        if not self.is_admin:
            self._show_overlay("Only admin")
            logger.info("RF/CN refused: not in admin mode")
            return
        self.tabs.setCurrentIndex(0)
        self.rf_cn_requested.emit()

    def _open_reports(self):
        if not self.is_admin:
            self._show_overlay("Only admin")
            logger.info("Reports refused: not in admin mode")
            return
        self.tabs.setCurrentIndex(0)
        self.navigate.emit(SCREENS["reports"])

    def _customer_display(self):
        if not self.is_admin:
            self._show_overlay("Only admin")
            logger.info("Customer display refused: not in admin mode")
            return
        self.customer_display_requested.emit()

    def _backup(self):
        if not self.is_admin:
            self._show_overlay("Only admin")
            logger.info("Backup refused: not in admin mode")
            return
        BackupDialog(parent=self, is_admin=self.is_admin).exec()

    def _close_pos(self):
        """The app runs full screen without a title bar, so this is the
        in-app way to quit. Open tickets survive it: they're autosaved and
        restored on the next launch."""
        if not self.is_admin:
            self._show_overlay("Only admin")
            logger.info("Close POS refused: not in admin mode")
            return
        if QMessageBox.question(self, "Close POS", "Are you sure you want to close the POS?") \
                != QMessageBox.StandardButton.Yes:
            return
        logger.info("Close POS confirmed by admin")
        QApplication.quit()

    def _test_print(self):
        try:
            ReceiptService.test_print(self.receipt_vendor.text(), self.receipt_product.text())
        except PrinterNotResponding as e:
            self._show_overlay(str(e))
        except PrinterError:
            self._show_overlay("Test Print Failed", kind="error")
        else:
            self._show_overlay("Test Print Success")

    def _test_print_label(self):
        try:
            LabelPrinterService.test_print(self.label_vendor.text(), self.label_product.text())
        except PrinterNotResponding as e:
            self._show_overlay(str(e))
        except PrinterError:
            self._show_overlay("Test Print Failed", kind="error")
        else:
            self._show_overlay("Test Print Success")

    def _test_erp_connection(self):
        """Tests the values currently typed in the form, before they're saved."""
        try:
            erp = ErpService(
                url=self.erp_url.text().strip().rstrip("/"),
                db=self.erp_db.text().strip(),
                api_key=self.erp_api_key.text().strip()
            )
            erp.connect()
            company = erp.get_company()
        except Exception as e:
            logger.warning("ERP connection test failed: %s", e)
            self._show_overlay("Test ERP connection Failed", kind="error")
            return
        # Invoices go out as the key's Odoo company, not as what the POS says.
        if not same_vat(company, self.store_vat.text()):
            self._show_overlay(
                f"Connected, but invoices will be issued by Odoo company {company['name']!r} "
                f"with VAT {company['vat'] or '(none)'}, not the Vat Number here",
                kind="error")
        else:
            self._show_overlay(f"Test ERP connection Success: invoices issued by {company['name']}")

    def _check_update(self):
        self.update_status.setText("Checking for updates…")
        self.btn_check_update.setEnabled(False)
        self.btn_update_now.hide()
        self.update_check_requested.emit()

    def show_update_result(self, setup, error: str | None = None):
        """Shows the outcome of an update check: `setup` is the downloaded
        installer's Path (update ready) or None (up to date / failed)."""
        self.btn_check_update.setEnabled(True)
        self.btn_update_now.setVisible(setup is not None)
        if error:
            self.update_status.setText(f"Could not check for updates: {error}")
        elif setup is not None:
            version = update_service.SETUP_NAME.fullmatch(setup.name).group(1)
            self.update_status.setText(f"SuperPOS {version} is ready to install.")
        else:
            self.update_status.setText(f"SuperPOS {__version__} is up to date.")

    def show_logs(self):
        self.tabs.setCurrentWidget(self.log_panel)

    def _show_overlay(self, message: str, kind: str = "info"):
        self.overlay.show_message(message, kind=kind)
