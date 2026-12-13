"""
Tests for app.ui.main_window.MainWindow: screen wiring, V-tab switching,
and cross-screen signal plumbing (client/product selection into POS).
"""
import logging

import pytest

from app.constants.screens import SCREENS
from app.ui.main_window import MainWindow, MAX_VTABS
from app.core.inventory.product_service import ProductService
from app.core.client.client_service import ClientService
from app.core.database import get_session


class _FakeNumpad:
    """Stands in for the admin-code NumpadDialog: "types" `code` and presses OK."""
    code = "2060"

    def __init__(self, *args, **kwargs):
        self.value = None

    def exec(self):
        self.value = _FakeNumpad.code
        return True


@pytest.fixture(autouse=True)
def _admin_code_typed(monkeypatch):
    """Settings' Admin button asks for the code; type the right one unless a
    test sets _FakeNumpad.code to something else."""
    monkeypatch.setattr("app.ui.settings_screen.NumpadDialog", _FakeNumpad)
    monkeypatch.setattr(_FakeNumpad, "code", "2060")


@pytest.fixture
def window(qtbot, patched_db):
    w = MainWindow()
    qtbot.addWidget(w)
    return w


def test_construction_wires_all_screens(window):
    assert window.stack.count() == 5
    assert window.stack.currentIndex() == SCREENS["pos"]


def test_clock_box_sits_in_the_vtab_bar_after_the_tabs(window):
    tab_bar = window._vtab_buttons[1].parentWidget()
    assert window.clock_label.parentWidget().parentWidget() is tab_bar
    assert window.salesperson_label.parentWidget() is window.clock_label.parentWidget()
    assert window.error_badge.parentWidget() is tab_bar


def test_vtab_buttons_created_and_tab_one_checked(window):
    assert len(window._vtab_buttons) == MAX_VTABS
    assert window._vtab_buttons[1].isChecked() is True


def test_switch_vtab_updates_active_tab_and_pos_screen(window):
    window._switch_vtab(3)
    assert window._active_vtab == 3
    assert window.pos_screen._active_tab == 3
    assert window._vtab_buttons[3].isChecked() is True


def test_overlay_covers_whole_window_including_vtab_bar(window):
    window.pos_screen.overlay.show_message("msg")
    overlay = window.pos_screen.overlay
    assert overlay.parentWidget() is window
    assert overlay.geometry() == window.rect()
    tab_btn = window._vtab_buttons[2]
    centre = tab_btn.mapTo(window, tab_btn.rect().center())
    assert window.childAt(centre) in (overlay, overlay.card, overlay.message_label)


def test_switch_to_same_tab_is_noop(window):
    window._switch_vtab(1)
    assert window._active_vtab == 1


def test_navigate_switches_stack_screen(window):
    window._navigate(SCREENS["clients"])
    assert window.stack.currentIndex() == SCREENS["clients"]


def test_navigate_back_to_pos_activates_current_vtab(window):
    window._switch_vtab(2)
    window._navigate(SCREENS["inventory"])
    window._navigate(SCREENS["pos"])
    assert window.stack.currentIndex() == SCREENS["pos"]
    assert window.pos_screen._active_tab == 2


def test_client_screen_navigate_signal_switches_stack(window):
    window.client_screen.navigate.emit(SCREENS["pos"])
    assert window.stack.currentIndex() == SCREENS["pos"]


def test_inventory_screen_navigate_signal_switches_stack(window):
    window.inventory_screen.navigate.emit(SCREENS["pos"])
    assert window.stack.currentIndex() == SCREENS["pos"]


def test_reports_screen_navigate_signal_switches_stack(window):
    window.reports_screen.navigate.emit(SCREENS["pos"])
    assert window.stack.currentIndex() == SCREENS["pos"]


def test_selected_client_signal_sets_pos_screen_client(window):
    with get_session() as session:
        client = ClientService.create(
            session, name="Acme", vatNumber="V1", street="1 Main St", zip_code="1000", city="Brussels",
        )
        client_id = client.id

    window.client_screen.selected_client.emit(client_id, "Acme")

    assert window.pos_screen.client_id == client_id
    assert window.pos_screen.is_invoice is True


def test_selected_product_signal_adds_to_pos_cart(window):
    with get_session() as session:
        product = ProductService.create(session, name="Widget", price=2.0, stock_quantity=10)
        product_id = product.id

    window.inventory_screen.selected_product.emit(product_id)

    assert len(window.pos_screen.cart.entries) == 1
    assert window.pos_screen.cart.entries[0].product_id == product_id


def test_settings_saved_signal_refreshes_salesperson(window):
    with get_session() as session:
        from app.core.settings_service import SettingsService
        SettingsService.set(session, "cashier_name", "Alice")

    window.settings_screen.settings_saved.emit()

    assert window.salesperson_label.text() == "Alice"


def test_pos_screen_tab_updated_relabels_vtab_button(window):
    window.pos_screen.tab_updated.emit(1, "12.50")
    assert window._vtab_buttons[1].text() == "V 1\n12.50"


def test_settings_screen_salesperson_changed_updates_label(window):
    window.settings_screen.salesperson_changed.emit("Admin")
    assert window.salesperson_label.text() == "Admin"


def test_update_clock_sets_readable_text(window):
    window._update_clock()
    assert window.clock_label.text() != ""


def test_rf_cn_mode_shows_suffix_next_to_salesperson(window):
    window.settings_screen.salesperson_changed.emit("Admin")
    window.pos_screen.rf_cn_mode_changed.emit(True)
    assert window.salesperson_label.text() == "Admin (RF / CN)"
    window.pos_screen.rf_cn_mode_changed.emit(False)
    assert window.salesperson_label.text() == "Admin"


def test_settings_admin_button_enables_admin_on_pos(window):
    window.settings_screen._admin()
    assert window.pos_screen.isAdmin is True
    assert window.salesperson_label.text() == "Admin"


def test_settings_rf_cn_button_toggles_pos_mode_and_returns_to_pos(window):
    window._navigate(SCREENS["settings"])
    window.settings_screen._admin()
    window.settings_screen._rf_cn()
    assert window.stack.currentIndex() == SCREENS["pos"]
    assert window._active_vtab == 1
    assert window.pos_screen.cart.is_refund is True


def _ring_up_item(window, barcode):
    with get_session() as session:
        p = ProductService.create(session, name="Item", price=5.0, tax=0, stock_quantity=100, unit="pcs", barcode=barcode)
        pid = p.id
    window.pos_screen.add_product_by_id(pid)


def test_rf_cn_with_open_ticket_switches_to_free_vtab(window):
    _ring_up_item(window, "rfmw1")
    window.settings_screen._admin()
    window.settings_screen._rf_cn()

    assert window._active_vtab == 2
    assert window.pos_screen.cart.is_refund is True
    window._switch_vtab(1)
    assert window.pos_screen.cart.is_refund is False
    assert len(window.pos_screen.cart.entries) == 1


def test_rf_cn_with_every_vtab_open_shows_overlay(window):
    for i in range(1, MAX_VTABS + 1):
        window._switch_vtab(i)
        _ring_up_item(window, f"rfmw{i}0")
    window.settings_screen._admin()
    window.settings_screen._rf_cn()

    assert window._active_vtab == MAX_VTABS
    assert window.pos_screen.cart.is_refund is False
    assert not window.pos_screen.overlay.isHidden()


def _paid_sale_id(window, barcode):
    """Rings up and pays one item on the active V-tab, then clears it."""
    _ring_up_item(window, barcode)
    window.pos_screen._open_payment("cash")
    sale_id = window.pos_screen._current_sale_id
    window.pos_screen._clear_cart(override=True)
    return sale_id


def test_sale_from_reports_opens_on_free_active_vtab(window):
    sale_id = _paid_sale_id(window, "rep1")
    window._navigate(SCREENS["reports"])

    window.reports_screen.sale_selected.emit(sale_id)

    assert window.stack.currentIndex() == SCREENS["pos"]
    assert window._active_vtab == 1
    assert window.pos_screen._current_sale_id == sale_id


def test_sale_from_reports_moves_to_free_vtab_when_active_is_busy(window):
    sale_id = _paid_sale_id(window, "rep2")
    _ring_up_item(window, "rep3")  # V 1 now has a ticket being built
    window._navigate(SCREENS["reports"])

    window.reports_screen.sale_selected.emit(sale_id)

    assert window._active_vtab == 2
    assert window._vtab_buttons[2].isChecked() is True
    assert window.pos_screen._current_sale_id == sale_id
    window._switch_vtab(1)
    assert len(window.pos_screen.cart.entries) == 1  # V 1's ticket untouched
    assert window.pos_screen.sale_finished is False


def test_sale_from_reports_with_every_vtab_busy_shows_overlay(window):
    sale_id = _paid_sale_id(window, "rep4")
    for i in range(1, MAX_VTABS + 1):
        window._switch_vtab(i)
        _ring_up_item(window, f"rep5{i}")
    window._navigate(SCREENS["reports"])

    window.reports_screen.sale_selected.emit(sale_id)

    assert window.stack.currentIndex() == SCREENS["pos"]
    assert window._active_vtab == MAX_VTABS
    assert window.pos_screen.sale_finished is False
    assert window.pos_screen.overlay.message_label.text() == "All V-tabs are active"


def test_error_badge_opens_logs_and_acknowledges(window):
    window.error_badge._on_record("ERROR printer failed", logging.ERROR)
    window.error_badge.click()
    assert window.stack.currentWidget() is window.settings_screen
    assert window.settings_screen.tabs.currentWidget() is window.settings_screen.log_panel
    assert not window.error_badge.active and window.error_badge.count == 0


@pytest.fixture
def ready_update(monkeypatch, tmp_path):
    """A downloaded 9.9.9 setup; records install() instead of running it."""
    from PyQt6.QtWidgets import QApplication, QMessageBox

    from app.core import update_service
    setup = tmp_path / "SuperPOS-9.9.9-setup.exe"
    setup.write_bytes(b"x")
    installed = []
    monkeypatch.setattr(update_service, "downloaded_update", lambda: setup)
    monkeypatch.setattr(update_service, "install", installed.append)
    monkeypatch.setattr(QMessageBox, "question", staticmethod(lambda *a, **k: QMessageBox.StandardButton.Yes))
    monkeypatch.setattr(QApplication, "quit", staticmethod(lambda: None))
    return installed


def test_update_tab_is_admin_only(window):
    tabs = window.settings_screen.tabs
    update_tab = next(tabs.widget(i) for i in range(tabs.count()) if tabs.tabText(i) == "Version")
    assert not update_tab.isEnabled()
    window.settings_screen._admin()
    assert update_tab.isEnabled()


def test_update_now_refused_while_a_vtab_has_an_open_ticket(window, ready_update):
    _ring_up_item(window, "upd1")
    window.settings_screen.update_now_requested.emit()
    assert ready_update == []


def test_update_now_installs_when_every_vtab_is_empty(window, ready_update):
    window.settings_screen.update_now_requested.emit()
    assert [p.name for p in ready_update] == ["SuperPOS-9.9.9-setup.exe"]


def test_update_result_shows_update_now_only_when_ready(window, tmp_path):
    s = window.settings_screen
    s.show_update_result(tmp_path / "SuperPOS-9.9.9-setup.exe")
    assert not s.btn_update_now.isHidden() and "9.9.9" in s.update_status.text()
    s.show_update_result(None)
    assert s.btn_update_now.isHidden() and "up to date" in s.update_status.text()


# ── After a Z report ─────────────────────────────────────────────────────

def test_z_report_clears_the_paid_tickets_left_on_the_vtabs(window):
    """The Z report deletes the sales and their ids are used again: a tab left
    on an old sale would reopen or print somebody else's."""
    from app.core.database import get_session
    from app.core.inventory.product_service import ProductService
    from app.core.sale.report_service import XZReportService

    pos = window.pos_screen
    with get_session() as session:
        pid = ProductService.create(session, name="Item", price=5.0, tax=0, stock_quantity=10, unit="pcs").id
    old_ids = []
    for slot in (1, 2):
        window._switch_vtab(slot)
        pos.add_product_by_id(pid)
        pos._open_payment("cash")
        old_ids.append(pos._current_sale_id)
    window._switch_vtab(3)
    pos.set_rf_cn(True)
    window._switch_vtab(2)

    with get_session() as session:
        XZReportService.close_z_report(session)
    window.reports_screen.z_report_closed.emit()

    # A sale made now gets an old id again...
    window._switch_vtab(4)
    pos.add_product_by_id(pid)
    pos._open_payment("cash")
    assert pos._current_sale_id in old_ids
    # ...but no other tab leads to it.
    for slot in (1, 2):
        window._switch_vtab(slot)
        assert pos.cart.entries == []
        assert pos._current_sale_id is None
        pos._reopen_ticket()
        assert pos.sale_finished is True and pos.cart.entries == []
    window._switch_vtab(3)
    assert pos.cart.is_refund is True


def test_clearing_paid_tickets_leaves_an_open_one_alone(window):
    from app.core.database import get_session
    from app.core.inventory.product_service import ProductService

    pos = window.pos_screen
    with get_session() as session:
        pid = ProductService.create(session, name="Item", price=5.0, tax=0, stock_quantity=10, unit="pcs").id
    for slot in (1, 2):
        window._switch_vtab(slot)
        pos.add_product_by_id(pid)

    pos.clear_finished_tabs()

    assert len(pos.cart.entries) == 1
    window._switch_vtab(1)
    assert len(pos.cart.entries) == 1
