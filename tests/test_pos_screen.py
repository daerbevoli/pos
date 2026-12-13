"""
Tests for app.ui.pos_screen.POSScreen: the core checkout/cart feature.

Covers scanning/adding items (incl. pending weight items), discounts,
subtotal sections, payment (full/partial/mixed/invoice), freeze/unfreeze,
ticket reopen + reversal lines, tab-state persistence, and sale browsing.
"""
import json

import pytest
from PyQt6.QtWidgets import QMessageBox

from app.ui.pos_screen import POSScreen
from app.core.inventory.product_service import ProductService
from app.core.client.client_service import ClientService
from app.core.sale.cart import Cart, CartItem, DiscountEntry, PaymentEntry, SubtotalMarker
from app.core.sale.sales_service import SalesService
from app.core.database import get_session
from app.models.models import Sale


@pytest.fixture(autouse=True)
def _auto_confirm_message_boxes(monkeypatch):
    """_clear_cart() and friends pop a real QMessageBox.question() unless
    called with override=True; default every test to "Yes" so accidental
    calls don't hang, while still letting individual tests override this."""
    monkeypatch.setattr(QMessageBox, "question", staticmethod(lambda *a, **kw: QMessageBox.StandardButton.Yes))


@pytest.fixture
def screen(qtbot, patched_db):
    s = POSScreen()
    qtbot.addWidget(s)
    return s


def _make_product(session, **overrides):
    data = {"name": "Item", "price": 5.0, "tax": 0, "stock_quantity": 100, "unit": "pcs"}
    data.update(overrides)
    return ProductService.create(session, **data)


def _add_product(**overrides):
    with get_session() as session:
        p = _make_product(session, **overrides)
        return p.id, p.barcode, p.unit


def _scan(screen, text):
    """Drives the Barcode-button flow: types a quantity prefix (if `text`
    looks like one followed by a 13/14-digit barcode), presses Barcode
    (which carries that quantity over), then types the barcode and confirms."""
    prefix, barcode = "", text
    for barcode_len in (14, 13):
        if len(text) <= barcode_len:
            continue
        candidate_prefix, candidate_barcode = text[:-barcode_len], text[-barcode_len:]
        try:
            float(candidate_prefix)
        except ValueError:
            continue
        prefix, barcode = candidate_prefix, candidate_barcode
        break

    if prefix:
        screen.cart_input.setText(prefix)
    screen._open_barcode()
    screen.cart_input.setText(barcode)
    screen._on_barcode_enter()


def _selected_entry(screen):
    idx = screen._get_selected_entry_index()
    return screen.cart.entries[idx] if idx is not None else None


# ── Scanning / adding items ──────────────────────────────────────────────

def test_scan_known_barcode_adds_item(screen):
    pid, barcode, _ = _add_product(barcode="1234567890123", price=2.5)
    _scan(screen, barcode)

    assert len(screen.cart.entries) == 1
    item = screen.cart.entries[0]
    assert item.product_id == pid
    assert item.quantity == 1
    assert item.unit_price == 2.5
    assert screen.cart_input.text() == ""


def test_manual_barcode_typed_key_by_key_is_not_length_limited(screen):
    """Typed amounts are capped at 7 digits before the decimal point; the
    Barcode button swaps in a digits-only, unlimited validator so a full
    13-digit barcode typed digit by digit still gets through."""
    pid, barcode, _ = _add_product(barcode="5411234567890")
    screen._open_barcode()
    assert screen.cart_input.text() == ""
    assert screen.cart_input.placeholderText() == "Manual barcode"
    for ch in barcode:
        screen._on_ticket_text(ch)
    screen._on_barcode_enter()

    assert len(screen.cart.entries) == 1
    assert screen.cart.entries[0].product_id == pid
    assert screen.cart_input.text() == ""
    assert screen.cart_input.placeholderText() == ""


def test_manual_barcode_keeps_typed_quantity_out_of_the_input(screen):
    pid, barcode, _ = _add_product(barcode="5411234567890")
    screen._on_ticket_text("3")
    screen._open_barcode()
    assert screen.cart_input.text() == ""
    for ch in barcode:
        screen._on_ticket_text(ch)
    screen._on_barcode_enter()

    assert screen.cart.entries[0].product_id == pid
    assert screen.cart.entries[0].quantity == 3


def test_lone_minus_adds_fixed_price_item_as_minus_one(screen):
    pid, barcode, _ = _add_product(barcode="5411234567890")
    screen.isAdmin = True

    screen._on_ticket_text("-")
    screen.add_product_by_id(pid)
    screen._on_ticket_text("-")
    screen._on_barcode_scan(barcode)
    screen._on_ticket_text("-")
    screen._open_barcode()
    for ch in barcode:
        screen._on_ticket_text(ch)
    screen._on_barcode_enter()

    assert [e.quantity for e in screen.cart.entries] == [-1, -1, -1]
    assert screen.cart_input.text() == ""


@pytest.mark.parametrize("overrides", [
    {"unit": "kg"},
    {"price": 0.0, "is_open_price": True},
])
def test_lone_minus_is_refused_for_weight_and_open_price_items(screen, overrides):
    pid, barcode, _ = _add_product(barcode="5411234567890", **overrides)
    screen.isAdmin = True

    screen._on_ticket_text("-")
    screen.add_product_by_id(pid)
    screen._on_ticket_text("-")
    screen._on_barcode_scan(barcode)

    assert screen.cart.entries == []
    assert not screen.overlay.isHidden()
    assert screen.cart_input.text() == ""


def test_sale_cannot_be_reopened_in_refund_mode(screen):
    pid, _, _ = _add_product()
    screen.isAdmin = True
    screen.add_product_by_id(pid)
    screen._open_payment("cash")
    screen.set_rf_cn(True)

    screen._reopen_ticket()

    assert screen.sale_finished is True
    assert not screen.overlay.isHidden()


def test_refund_cannot_be_reopened_outside_refund_mode(screen):
    pid, _, _ = _add_product()
    screen.isAdmin = True
    screen.set_rf_cn(True)
    screen.add_product_by_id(pid)
    screen._open_payment("cash")
    screen.set_rf_cn(False)  # back to normal mode

    screen._reopen_ticket()

    assert screen.sale_finished is True
    assert not screen.overlay.isHidden()


def test_fully_reversed_reopened_refund_settles_at_zero(screen):
    pid, _, _ = _add_product(price=10.0)
    screen.isAdmin = True
    screen.set_rf_cn(True)
    screen.add_product_by_id(pid)
    screen._open_payment("cash")
    sale_id = screen._current_sale_id

    screen._reopen_ticket()
    screen._select_cart_row(0)
    screen._remove_selected()  # appends the reversal line
    assert screen.cart.total == 0
    screen._open_payment("cash")

    assert screen.sale_finished is True
    with get_session() as session:
        sale = session.get(Sale, sale_id)
        assert sale.sale_number.startswith("RF-")
        assert sale.final_amount == 0


def test_reversed_refund_line_changes_revenue_but_is_not_a_mistake(screen):
    """Sale of 2 x 10, then a refund of 1 x 10 + 1 x 5 that's reopened and
    has its 5 line reversed: revenue ends at 20 - 10 = 10, and the reversal
    doesn't show up under mistakes."""
    from app.core.sale.report_service import XZReportService

    ten, _, _ = _add_product(name="Ten", price=10.0)
    five, _, _ = _add_product(name="Five", price=5.0)
    screen.isAdmin = True
    screen.cart_input.setText("2")
    screen.add_product_by_id(ten)
    screen._open_payment("cash")

    screen.set_rf_cn(True)
    screen.add_product_by_id(ten)
    screen.add_product_by_id(five)
    screen._open_payment("cash")
    with get_session() as session:
        assert XZReportService.generate_x_report(session)["final_amount"] == 5.0

    screen._reopen_ticket()
    five_row = screen._row_to_entry.index(1)
    screen._select_cart_row(five_row)
    screen._remove_selected()  # reversal of the -1 x 5 line
    screen._open_payment("cash")

    with get_session() as session:
        report = XZReportService.generate_x_report(session)
        assert report["final_amount"] == 10.0
        assert report["transaction_count"] == 2
        assert report["mistakes"] == []
        assert ProductService.get_by_id(session, five).stock_quantity == 100


def test_new_refund_with_zero_total_is_still_refused(screen):
    pid, _, _ = _add_product(price=0.0)
    screen.isAdmin = True
    screen.set_rf_cn(True)
    screen.add_product_by_id(pid)

    screen._open_payment("cash")

    assert screen.sale_finished is False
    assert not screen.overlay.isHidden()


def test_typed_amount_is_capped_at_7_digits_and_3_decimals(screen):
    for ch in "12345678":
        screen._on_ticket_text(ch)
    assert screen.cart_input.text() == "1234567"
    for ch in ".1234":
        screen._on_ticket_text(ch)
    assert screen.cart_input.text() == "1234567.123"


def test_product_tap_during_manual_barcode_entry_cancels_it(screen):
    pid, _, _ = _add_product()
    screen._open_barcode()
    screen._on_ticket_text("5")
    screen.add_product_by_id(pid)

    assert screen._barcode_entry_mode is False
    assert len(screen.cart.entries) == 1
    assert screen.cart.entries[0].quantity == 1


def test_refused_product_tap_still_cancels_manual_barcode_entry(screen):
    """A tap refused because an item awaits its weight still drops the
    manual barcode first, so it doesn't linger in the input."""
    kg, _, _ = _add_product(name="Kg", unit="kg")
    other, _, _ = _add_product(name="Other")
    screen.add_product_by_id(kg)  # awaits its weight
    # The Barcode button itself is refused while a weight is pending, so
    # enter the mode directly to reach the refused-tap path.
    screen._set_barcode_entry_mode(True)
    screen._on_ticket_text("5")

    screen.add_product_by_id(other)

    assert screen._barcode_entry_mode is False
    assert screen.cart_input.text() == ""
    assert screen.cart_input.placeholderText() == ""
    assert len(screen.cart.entries) == 1


def test_scan_unknown_barcode_shows_overlay(screen):
    _scan(screen, "0000000000000")
    assert not screen.overlay.isHidden()
    assert screen.cart.entries == []


def test_scan_typing_unfreezes_a_finished_ticket(screen):
    assert screen.sale_finished is True
    pid, barcode, _ = _add_product(barcode="111")
    _scan(screen, barcode)
    assert screen.sale_finished is False


def test_scan_with_quantity_prefix(screen):
    pid, barcode, _ = _add_product(barcode="1234567890123")
    _scan(screen, f"3{barcode}")
    assert screen.cart.entries[0].quantity == 3


def test_scan_weight_unit_without_quantity_creates_pending_item(screen):
    pid, barcode, unit = _add_product(barcode="222", unit="kg", price=3.0)
    _scan(screen, barcode)

    item = screen.cart.entries[0]
    assert item.quantity is None
    assert item.unit == "kg"


def test_scanner_weight_unit_without_quantity_creates_pending_item(screen):
    """The hardware scanner path must wait for a weight too, not add 1 kg."""
    pid, barcode, unit = _add_product(barcode="2220000000000", unit="kg", price=3.0)
    screen._on_barcode_scan(barcode)

    item = screen.cart.entries[0]
    assert item.quantity is None
    assert screen._selected_pending_item() is item


def _fill_pending(screen, typed):
    for ch in typed:
        screen._on_ticket_text(ch)
    screen._handle_pending_or_guards()


def test_negative_weight_takes_weighed_item_back(screen):
    pid, _, _ = _add_product(unit="kg", price=3.0)
    screen.isAdmin = True
    screen.add_product_by_id(pid)  # awaits its weight

    _fill_pending(screen, "-1.5")

    item = screen.cart.entries[0]
    assert item.quantity == -1.5
    assert screen.cart.total == pytest.approx(-4.5)


def test_negative_open_price_takes_pending_item_back(screen):
    pid, _, _ = _add_product(price=0.0, is_open_price=True)
    screen.isAdmin = True
    screen.add_product_by_id(pid)  # awaits its price

    _fill_pending(screen, "-10")

    item = screen.cart.entries[0]
    assert (item.quantity, item.unit_price) == (-1, 10.0)
    assert screen.cart.total == pytest.approx(-10.0)


@pytest.mark.parametrize("typed", ["-10", "10"])
def test_refund_pending_amount_is_negative_either_way(screen, typed):
    weight, _, _ = _add_product(unit="kg", price=1.0)
    open_price, _, _ = _add_product(price=0.0, is_open_price=True)
    screen.isAdmin = True
    screen.set_rf_cn(True)

    screen.add_product_by_id(weight)
    _fill_pending(screen, typed)
    screen.add_product_by_id(open_price)
    _fill_pending(screen, typed)

    assert [(e.quantity, e.unit_price) for e in screen.cart.entries] == [(-10, 1.0), (-1, 10.0)]


@pytest.mark.parametrize("overrides", [{"unit": "kg", "price": 3.0}, {"price": 0.0, "is_open_price": True}])
def test_invoice_refuses_negative_pending_amount(screen, overrides):
    pid, _, _ = _add_product(**overrides)
    screen.isAdmin = True
    screen.set_client(_make_client_id(), "Acme")
    screen.add_product_by_id(pid)

    _fill_pending(screen, "-10")

    assert screen.cart.entries[0].pending
    assert not screen.overlay.isHidden()
    assert screen.cart_input.text() == ""


def test_scanner_unit_product_without_quantity_adds_one(screen):
    pid, barcode, unit = _add_product(barcode="2230000000000", price=3.0)
    screen._on_barcode_scan(barcode)
    assert screen.cart.entries[0].quantity == 1


def test_scan_weight_unit_with_typed_quantity_is_not_pending(screen):
    # Quantity-prefix parsing only kicks in for realistic 13/14-digit
    # barcodes (see _resolve_scan's docstring) — a short test barcode
    # wouldn't trigger it.
    pid, barcode, unit = _add_product(barcode="3330000000000", unit="kg")
    _scan(screen, f"2{barcode}")
    assert screen.cart.entries[0].quantity == 2


def test_entering_amount_resolves_pending_item(screen):
    pid, barcode, unit = _add_product(barcode="444", unit="kg", price=2.0)
    _scan(screen, barcode)
    assert screen._selected_pending_item() is not None

    screen.cart_input.setText("1.5")
    screen._on_barcode_enter()

    assert screen.cart.entries[0].quantity == 1.5
    assert screen._selected_pending_item() is None


def test_pending_item_blocks_long_scan_attempt(screen):
    pid, barcode, unit = _add_product(barcode="555", unit="kg")
    _scan(screen, barcode)

    _scan(screen, "9999999999999")  # looks like a barcode scan, > 6 chars

    assert screen.cart.entries[0].quantity is None  # still pending
    assert not screen.overlay.isHidden()


def test_add_product_by_id_from_inventory_navigation(screen):
    pid, barcode, unit = _add_product(name="Direct Add", price=4.0)
    screen.add_product_by_id(pid)

    assert len(screen.cart.entries) == 1
    assert screen.cart.entries[0].product_id == pid


def test_add_product_by_id_with_typed_quantity(screen):
    pid, barcode, unit = _add_product()
    screen.cart_input.setText("5")
    screen.add_product_by_id(pid)
    assert screen.cart.entries[0].quantity == 5


# ── Increase / decrease / remove ─────────────────────────────────────────

def test_increase_and_decrease_selected_item(screen):
    pid, barcode, _ = _add_product(barcode="666")
    _scan(screen, barcode)

    screen._increase_product()
    assert screen.cart.entries[0].quantity == 2

    screen._decrease_product()
    assert screen.cart.entries[0].quantity == 1


def test_decrease_stops_at_one(screen):
    pid, barcode, _ = _add_product(barcode="777")
    _scan(screen, barcode)
    screen._decrease_product()
    assert screen.cart.entries[0].quantity == 1


def test_increase_decrease_ignored_for_weight_units(screen):
    pid, barcode, _ = _add_product(barcode="8880000000000", unit="kg")
    _scan(screen, f"2{barcode}")
    screen._increase_product()
    assert screen.cart.entries[0].quantity == 2


def test_remove_selected_backspaces_input_text_first(screen):
    screen.cart_input.setText("123")
    screen._remove_selected()
    assert screen.cart_input.text() == "12"


def test_remove_selected_in_manual_barcode_entry_edits_barcode_before_cart(screen):
    pid, barcode, _ = _add_product(barcode="999")
    _scan(screen, barcode)
    screen._on_ticket_text("3")
    screen._open_barcode()  # "3" stashed as the quantity
    screen._on_ticket_text("12")

    screen._remove_selected()
    screen._remove_selected()
    assert screen.cart_input.text() == ""
    assert screen._barcode_entry_mode is True

    screen._remove_selected()  # leaves barcode entry, quantity comes back
    assert screen._barcode_entry_mode is False
    assert screen.cart_input.text() == "3"
    assert len(screen.cart.entries) == 1

    screen._remove_selected()  # backspaces the quantity
    assert screen.cart_input.text() == ""
    assert len(screen.cart.entries) == 1

    screen._remove_selected()  # only now the cart line goes
    assert screen.cart.entries == []


def test_remove_selected_right_after_barcode_button_keeps_cart(screen):
    pid, barcode, _ = _add_product(barcode="999")
    _scan(screen, barcode)
    screen._open_barcode()

    screen._remove_selected()
    assert screen._barcode_entry_mode is False
    assert screen.cart_input.placeholderText() == ""
    assert len(screen.cart.entries) == 1


def test_remove_selected_removes_cart_item_without_prior_sale(screen):
    pid, barcode, _ = _add_product(barcode="999")
    _scan(screen, barcode)
    assert len(screen.cart.entries) == 1

    screen._remove_selected()
    assert screen.cart.entries == []


def test_remove_selected_on_finished_ticket_is_noop(screen):
    screen._remove_selected()  # sale_finished True, nothing to do
    assert screen.cart.entries == []


# ── Discounts ─────────────────────────────────────────────────────────────

def test_percent_discount_applies_to_last_item(screen):
    pid, barcode, _ = _add_product(barcode="d1", price=10.0)
    _scan(screen, barcode)  # line_total = 10.0

    screen.cart_input.setText("10")
    screen._apply_percent_discount()

    discounts = [e for e in screen.cart.entries if isinstance(e, DiscountEntry)]
    assert len(discounts) == 1
    assert discounts[0].amount == 1.0
    # The "MANUAL DISCOUNT" prefix is what invoice_lines() keys on to send
    # it to the ERP, so it's part of the contract, not just display text.
    assert discounts[0].label == "MANUAL DISCOUNT 10%"


def test_amount_discount_capped_at_base(screen):
    pid, barcode, _ = _add_product(barcode="d2", price=10.0)
    _scan(screen, barcode)

    screen.cart_input.setText("999")
    screen._apply_amount_discount()

    discount = next(e for e in screen.cart.entries if isinstance(e, DiscountEntry))
    assert discount.amount == 10.0


def test_discount_without_amount_shows_overlay(screen):
    pid, barcode, _ = _add_product(barcode="d3")
    _scan(screen, barcode)
    screen.cart_input.setText("")
    screen._apply_percent_discount()
    assert not screen.overlay.isHidden()
    assert not any(isinstance(e, DiscountEntry) for e in screen.cart.entries)


@pytest.mark.parametrize("typed", ["-5", "0"])
@pytest.mark.parametrize("kind", ["percent", "amount"])
def test_negative_or_zero_discount_is_refused(screen, typed, kind):
    pid, barcode, _ = _add_product(barcode="d4", price=10.0)
    _scan(screen, barcode)
    screen.cart_input.setText(typed)

    getattr(screen, f"_apply_{kind}_discount")()

    assert not screen.overlay.isHidden()
    assert not any(isinstance(e, DiscountEntry) for e in screen.cart.entries)
    assert screen.cart.total == 10.0
    assert screen.cart_input.text() == ""


def test_numbers_are_right_aligned(screen):
    from PyQt6.QtCore import Qt
    pid, _, _ = _add_product()
    screen.isAdmin = True
    screen.add_product_by_id(pid)
    screen._on_ticket_text("-")
    screen.add_product_by_id(pid)

    right = Qt.AlignmentFlag.AlignRight
    for row in range(screen.cart_table.rowCount()):
        for col in (0, 2, 3):
            assert screen.cart_table.item(row, col).textAlignment() & right.value
        assert not screen.cart_table.item(row, 1).textAlignment() & right.value


def test_numpad_minus_is_admin_only_and_starts_the_amount(screen):
    screen._unfreeze_ticket()
    screen._numpad_press("-")
    assert screen.cart_input.text() == ""
    assert not screen.overlay.isHidden()

    screen.isAdmin = True
    for key in ("-", "1", "0", "-"):  # a second "-" is refused by the validator
        screen._numpad_press(key)
    assert screen.cart_input.text() == "-10"


def test_discount_on_empty_cart_shows_overlay(screen):
    screen._unfreeze_ticket()
    screen.cart_input.setText("10")
    screen._apply_percent_discount()
    assert not screen.overlay.isHidden()


def test_section_discount_applies_after_subtotal(screen):
    p1, b1, _ = _add_product(barcode="s1", price=10.0)
    p2, b2, _ = _add_product(barcode="s2", price=5.0)
    _scan(screen, b1)
    _scan(screen, b2)
    screen._show_subtotal()  # section total = 15.0

    screen.cart_input.setText("10")
    screen._apply_amount_discount()

    discount = next(e for e in screen.cart.entries if isinstance(e, DiscountEntry))
    assert discount.amount == 10.0


# ── Subtotal sections ─────────────────────────────────────────────────────

def test_show_subtotal_inserts_marker(screen):
    pid, barcode, _ = _add_product(barcode="sub1")
    _scan(screen, barcode)
    screen._show_subtotal()
    assert any(isinstance(e, SubtotalMarker) for e in screen.cart.entries)


def test_subtotal_rows_show_their_own_block(screen):
    _, b1, _ = _add_product(barcode="sub2", price=10.0)
    _, b2, _ = _add_product(barcode="sub3", price=5.0)
    _scan(screen, b1)
    screen._show_subtotal()
    screen.cart_input.setText("10")
    screen._apply_percent_discount()  # 10% off the first block, under its subtotal
    _scan(screen, b2)
    screen._show_subtotal()

    rows = [[screen.cart_table.item(r, c).text() for c in range(4)]
            for r in range(screen.cart_table.rowCount())]
    subtotal_rows = [row for row in rows if row[1] == "SUBTOTAL"]
    assert subtotal_rows == [["1", "SUBTOTAL", "", "10.00"], ["1", "SUBTOTAL", "", "5.00"]]


def test_show_subtotal_on_empty_section_is_noop(screen):
    screen._unfreeze_ticket()
    screen._show_subtotal()
    assert screen.cart.entries == []


# ── Payment: guards ──────────────────────────────────────────────────────

def test_payment_on_finished_ticket_shows_no_sale_overlay(screen):
    screen._open_payment("cash")
    assert not screen.overlay.isHidden()


def test_payment_with_empty_cart_shows_overlay(screen):
    screen._unfreeze_ticket()
    screen._open_payment("cash")
    assert not screen.overlay.isHidden()


def test_payment_with_pending_item_blocked(screen):
    pid, barcode, unit = _add_product(barcode="pend1", unit="kg")
    _scan(screen, barcode)
    screen._open_payment("cash")
    assert not screen.overlay.isHidden()


# ── Payment: full settlement ─────────────────────────────────────────────

def test_full_cash_payment_finalizes_sale(screen):
    pid, barcode, _ = _add_product(barcode="pay1", price=10.0)
    _scan(screen, barcode)

    screen._open_payment("cash")

    assert screen.sale_finished is True
    assert screen._current_sale_id is not None
    with get_session() as session:
        sale = session.query(Sale).filter_by(id=screen._current_sale_id).first()
    assert sale.status == "completed"
    assert sale.final_amount == 10.0
    assert sale.payment_method == "cash"


def test_full_payment_with_overpayment_shows_change(screen):
    pid, barcode, _ = _add_product(barcode="pay2", price=10.0)
    _scan(screen, barcode)

    screen.cart_input.setText("20")
    screen._open_payment("cash")

    assert screen._frozen_change == 10.0
    assert "Change" in screen.footer_change_lbl.text()


def test_overpayment_breakdown_records_amount_tendered_not_remaining(screen):
    """Regression: the breakdown row must record what was actually handed
    over (e.g. 20 tendered for a 10 balance), not just the balance owed —
    change is derived separately and was already correct even when this
    was broken."""
    import json

    pid, barcode, _ = _add_product(barcode="pay2b", price=10.0)
    _scan(screen, barcode)

    screen.cart_input.setText("20")
    screen._open_payment("cash")

    with get_session() as session:
        sale = session.query(Sale).filter_by(id=screen._current_sale_id).first()
        breakdown = json.loads(sale.payment_breakdown)

    assert breakdown == [{"method": "cash", "amount": 20.0}]
    assert sale.change_given == 10.0


def test_payment_deducts_stock(screen):
    pid, barcode, _ = _add_product(barcode="pay3", price=1.0, stock_quantity=50)
    _scan(screen, barcode)
    screen._open_payment("cash")

    with get_session() as session:
        product = ProductService.get_by_id(session, pid)
    assert product.stock_quantity == 49


def test_underpayment_creates_partial_payment_entry(screen):
    pid, barcode, _ = _add_product(barcode="pay4", price=20.0)
    _scan(screen, barcode)

    screen.cart_input.setText("5")
    screen._open_payment("cash")

    assert screen.sale_finished is False
    payments = [e for e in screen.cart.entries if isinstance(e, PaymentEntry)]
    assert len(payments) == 1
    assert payments[0].amount == 5.0
    assert screen.cart.remaining == 15.0


def test_second_partial_payment_merges_same_method(screen):
    pid, barcode, _ = _add_product(barcode="pay5", price=20.0)
    _scan(screen, barcode)
    screen.cart_input.setText("5")
    screen._open_payment("cash")

    screen.cart_input.setText("5")
    screen._open_payment("cash")

    payments = [e for e in screen.cart.entries if isinstance(e, PaymentEntry)]
    assert len(payments) == 1
    assert payments[0].amount == 10.0


def test_mixed_payment_completes_sale_with_mixed_method(screen):
    pid, barcode, _ = _add_product(barcode="pay6", price=20.0)
    _scan(screen, barcode)

    screen.cart_input.setText("5")
    screen._open_payment("cash")  # partial cash

    screen.cart_input.setText("15")
    screen._open_payment("card")  # rest via card -> settles

    assert screen.sale_finished is True
    with get_session() as session:
        sale = session.query(Sale).filter_by(id=screen._current_sale_id).first()
    assert sale.payment_method == "mixed"
    assert sale.change_given == 0.0
    breakdown = {leg["method"]: leg["amount"] for leg in screen._frozen_breakdown}
    assert breakdown == {"cash": 5.0, "card": 15.0}


def test_mixed_payment_gives_change_from_cash(screen):
    pid, barcode, _ = _add_product(barcode="pay6b", price=20.0)
    _scan(screen, barcode)

    screen.cart_input.setText("15")
    screen._open_payment("card")  # partial card

    screen.cart_input.setText("10")
    screen._open_payment("cash")  # 10 cash for the last 5 -> 5 change

    assert screen.sale_finished is True
    assert screen._frozen_change == 5.0
    with get_session() as session:
        sale = session.query(Sale).filter_by(id=screen._current_sale_id).first()
    assert sale.payment_method == "mixed"
    assert sale.change_given == 5.0


def test_card_cannot_exceed_amount_due(screen):
    pid, barcode, _ = _add_product(barcode="pay6c", price=20.0)
    _scan(screen, barcode)

    screen.cart_input.setText("5")
    screen._open_payment("cash")  # 15 left

    screen.cart_input.setText("20")
    screen._open_payment("card")  # more than due -> refused

    assert screen.sale_finished is False
    assert not screen.overlay.isHidden()
    payments = [e for e in screen.cart.entries if isinstance(e, PaymentEntry)]
    assert [(p.method, p.amount) for p in payments] == [("cash", 5.0)]


def test_payment_guard_blocks_cart_mutation_mid_payment(screen):
    pid, barcode, _ = _add_product(barcode="pay7", price=20.0)
    _scan(screen, barcode)
    screen.cart_input.setText("5")
    screen._open_payment("cash")  # partial payment outstanding

    screen._increase_product()  # should be blocked
    assert screen.cart.entries[0].quantity == 1
    assert not screen.overlay.isHidden()


def test_payment_zero_amount_shows_overlay(screen):
    pid, barcode, _ = _add_product(barcode="pay8", price=10.0)
    _scan(screen, barcode)
    screen.cart_input.setText("0")
    screen._open_payment("cash")
    assert not screen.overlay.isHidden()
    assert screen.sale_finished is False  # never settled


# ── Invoices ─────────────────────────────────────────────────────────────

def test_set_client_marks_invoice_and_shows_label(screen):
    with get_session() as session:
        client = ClientService.create(
            session, name="Acme", vatNumber="V1", street="1 Main St", zip_code="1000", city="Brussels",
        )
        client_id = client.id

    screen.set_client(client_id, "Acme")

    assert screen.is_invoice is True
    assert screen.client_id == client_id
    assert not screen.client_label.isHidden()
    assert "Acme" in screen.client_label.text()


def _make_client_id():
    with get_session() as session:
        return ClientService.create(
            session, name="Acme", vatNumber="V1", street="1 Main St", zip_code="1000", city="Brussels",
        ).id


def test_invoice_refuses_negative_line_as_it_is_added(screen):
    pid, barcode, _ = _add_product(barcode="5411234567890")
    screen.isAdmin = True
    screen.set_client(_make_client_id(), "Acme")
    screen.add_product_by_id(pid)

    screen._on_ticket_text("-")
    screen.add_product_by_id(pid)
    screen._on_ticket_text("-3")
    screen._on_barcode_scan(barcode)
    _scan(screen, "-2" + barcode)

    assert [e.quantity for e in screen.cart.entries] == [1]
    assert not screen.overlay.isHidden()
    assert screen.cart_input.text() == ""


def test_invoice_refuses_negative_open_price(screen):
    pid, _, _ = _add_product(price=0.0, is_open_price=True)
    screen.isAdmin = True
    screen.set_client(_make_client_id(), "Acme")

    screen._on_ticket_text("-4")
    screen.add_product_by_id(pid)

    assert screen.cart.entries == []
    assert not screen.overlay.isHidden()


def test_set_client_refused_while_ticket_has_negative_line(screen):
    pid, _, _ = _add_product()
    screen.isAdmin = True
    screen.add_product_by_id(pid)
    screen._on_ticket_text("-")
    screen.add_product_by_id(pid)

    screen.set_client(_make_client_id(), "Acme")

    assert screen.is_invoice is False
    assert screen.client_id is None
    assert not screen.overlay.isHidden()


def test_credit_note_still_takes_negative_lines(screen):
    pid, _, _ = _add_product()
    screen.isAdmin = True
    screen.set_rf_cn(True)
    screen.add_product_by_id(pid)
    screen.set_client(_make_client_id(), "Acme")
    screen._on_ticket_text("-")
    screen.add_product_by_id(pid)

    assert screen.is_invoice is True
    assert [e.quantity for e in screen.cart.entries] == [-1, -1]


def test_set_client_unknown_id_is_refused(screen):
    screen.set_client(999999, "Ghost")

    assert screen.is_invoice is False
    assert screen.client_id is None
    assert screen.client_label.isHidden()
    assert not screen.overlay.isHidden()


def test_set_client_foreign_country_zeroes_tax_and_nets_price_on_existing_items(screen):
    pid, barcode, _ = _add_product(barcode="tax1", price=10.0, tax=21)
    _scan(screen, barcode)
    assert screen.cart.entries[0].tax_rate == 21
    assert screen.cart.entries[0].unit_price == 10.0

    with get_session() as session:
        client = ClientService.create(
            session, name="Foreign Co", vatNumber="FR1", street="1 Rue", zip_code="75000", city="Paris", country="FR",
        )
        client_id = client.id

    screen.set_client(client_id, "Foreign Co")

    entry = screen.cart.entries[0]
    assert entry.tax_rate == 0
    assert entry.base_tax_rate == 21
    assert entry.unit_price == 8.26  # 10.0 / 1.21, netted of the 21% VAT
    assert entry.base_unit_price == 10.0


def test_set_client_domestic_country_keeps_normal_tax_and_price(screen):
    pid, barcode, _ = _add_product(barcode="tax2", price=10.0, tax=21)
    _scan(screen, barcode)

    with get_session() as session:
        client = ClientService.create(
            session, name="Belgian Co", vatNumber="BE1", street="1 Straat", zip_code="2000", city="Antwerpen", country="BE",
        )
        client_id = client.id

    screen.set_client(client_id, "Belgian Co")

    entry = screen.cart.entries[0]
    assert entry.tax_rate == 21
    assert entry.unit_price == 10.0


def test_switching_from_foreign_to_domestic_client_restores_tax_and_price(screen):
    pid, barcode, _ = _add_product(barcode="tax3", price=10.0, tax=21)
    _scan(screen, barcode)

    with get_session() as session:
        foreign = ClientService.create(
            session, name="Foreign Co", vatNumber="FR1", street="1 Rue", zip_code="75000", city="Paris", country="FR",
        )
        domestic = ClientService.create(
            session, name="Belgian Co", vatNumber="BE1", street="1 Straat", zip_code="2000", city="Antwerpen", country="BE",
        )
        foreign_id, domestic_id = foreign.id, domestic.id

    screen.set_client(foreign_id, "Foreign Co")
    assert screen.cart.entries[0].tax_rate == 0
    assert screen.cart.entries[0].unit_price == 8.26

    screen.set_client(domestic_id, "Belgian Co")
    assert screen.cart.entries[0].tax_rate == 21
    assert screen.cart.entries[0].unit_price == 10.0


def test_open_price_item_entered_after_foreign_client_is_netted(screen):
    pid, barcode, _ = _add_product(barcode="tax4", price=0.0, tax=21, is_open_price=True)

    with get_session() as session:
        client = ClientService.create(
            session, name="Foreign Co", vatNumber="FR1", street="1 Rue", zip_code="75000", city="Paris", country="FR",
        )
        client_id = client.id
    screen.set_client(client_id, "Foreign Co")

    _scan(screen, barcode)
    entry = screen.cart.entries[0]
    assert entry.pending

    screen.cart_input.setText("10.00")
    screen._on_barcode_enter()

    assert entry.base_unit_price == 10.0
    assert entry.unit_price == 8.26
    assert entry.tax_rate == 0


@pytest.fixture
def file_db(monkeypatch, tmp_path):
    """Like patched_db, but a real on-disk SQLite file in WAL mode, as in
    production: separate sessions get separate connections, so a write left
    pending in one really does lock out the others (the shared in-memory
    connection of patched_db can never reproduce that). A short timeout
    makes a lock fail fast instead of after SQLite's default 5s."""
    import app.core.database as database
    from sqlalchemy import create_engine, event
    from sqlalchemy.orm import sessionmaker
    from app.models.models import Base

    engine = create_engine(f"sqlite:///{tmp_path / 'pos.db'}", connect_args={"timeout": 0.2})
    event.listen(engine, "connect", lambda conn, _: conn.execute("PRAGMA journal_mode=WAL"))
    Base.metadata.create_all(engine)
    monkeypatch.setattr(database, "SessionFactory", sessionmaker(bind=engine, autoflush=True))
    monkeypatch.setattr(database, "ENGINE", engine)
    database._seed_defaults()
    yield
    engine.dispose()


def test_open_price_typed_before_adding_does_not_lock_or_change_product(qtbot, file_db):
    """Regression: the typed price used to be assigned to product.price
    inside the lookup session, which autoflushed an UPDATE and held the
    write lock while the ticket autosave tried to commit in its own
    session -> "database is locked". It also rounded 2.50 to 3."""
    from app.models.models import OpenTicket, Product
    pid, _, _ = _add_product(name="Food", price=0.0, tax=6, is_open_price=True)
    screen = POSScreen()
    qtbot.addWidget(screen)

    screen.cart_input.setText("2.50")
    screen.add_product_by_id(pid)  # raised OperationalError before the fix

    entry = screen.cart.entries[-1]
    assert entry.unit_price == 2.5 and entry.quantity == 1
    with get_session() as session:
        assert session.get(Product, pid).price == 0.0  # catalogue price untouched
        assert session.query(OpenTicket).count() == 1   # autosave went through


def test_open_price_zero_typed_before_adding_waits_for_its_price(screen):
    pid, _, _ = _add_product(name="Food", price=0.0, tax=6, is_open_price=True)

    screen.cart_input.setText("0")
    screen.add_product_by_id(pid)

    assert screen.cart.entries[-1].pending
    assert screen.cart_input.text() == ""


@pytest.mark.parametrize("typed, quantity", [(".", 1), ("0.", 1), ("0", 1), ("-0.", -1)])
def test_zero_or_unfinished_amount_adds_one(screen, typed, quantity):
    pid, barcode, _ = _add_product(barcode="5411234567890")

    screen.cart_input.setText(typed)
    screen.add_product_by_id(pid)
    screen.cart_input.setText(typed)
    screen._on_barcode_scan(barcode)

    assert [e.quantity for e in screen.cart.entries] == [quantity, quantity]
    assert screen.cart_input.text() == ""


@pytest.mark.parametrize("typed", [".", "0.", "0"])
@pytest.mark.parametrize("how", ["tap", "scan", "manual barcode"])
def test_zero_or_unfinished_amount_leaves_weighed_item_waiting(screen, typed, how):
    pid, barcode, _ = _add_product(barcode="5411234567890", unit="kg")

    screen.cart_input.setText(typed)
    if how == "tap":
        screen.add_product_by_id(pid)
    elif how == "scan":
        screen._on_barcode_scan(barcode)
    else:
        screen._open_barcode()
        screen.cart_input.setText(barcode)
        screen._on_barcode_enter()

    [entry] = screen.cart.entries
    assert entry.pending and entry.quantity is None


def test_negative_open_price_typed_before_adding_becomes_minus_one_at_positive_price(screen):
    pid, _, _ = _add_product(name="Food", price=0.0, tax=6, is_open_price=True)

    screen.cart_input.setText("-5")
    screen.add_product_by_id(pid)

    entry = screen.cart.entries[-1]
    assert entry.quantity == -1
    assert entry.unit_price == 5.0 and entry.base_unit_price == 5.0
    assert not entry.pending


def test_invoice_payment_creates_invoice_record(screen):
    with get_session() as session:
        client = ClientService.create(
            session, name="Acme", vatNumber="V1", street="1 Main St", zip_code="1000", city="Brussels",
        )
        client_id = client.id
    pid, barcode, _ = _add_product(barcode="inv1", price=8.0)

    screen.set_client(client_id, "Acme")
    _scan(screen, barcode)
    screen._open_payment("cash")

    with get_session() as session:
        sale = session.query(Sale).filter_by(id=screen._current_sale_id).first()
        assert sale.invoice is not None
        assert sale.invoice.client_id == client_id


# ── Freeze / unfreeze / clear ─────────────────────────────────────────────

def test_clear_cart_override_resets_everything(screen):
    pid, barcode, _ = _add_product(barcode="clr1")
    _scan(screen, barcode)
    screen.set_client(1, "Someone")

    screen._clear_cart(override=True)

    assert screen.cart.entries == []
    assert screen.sale_finished is True
    assert screen.is_invoice is False
    assert screen.client_id is None
    assert screen.client_label.isHidden()


def test_clear_cart_noop_when_nothing_active(screen):
    screen._clear_cart(override=False)
    assert screen.cart.entries == []


def test_clear_cart_clears_finished_ticket_without_asking(screen, monkeypatch):
    pid, barcode, _ = _add_product(barcode="clr2", price=5.0)
    _scan(screen, barcode)
    screen._open_payment("cash")  # freeze via full payment
    assert screen.sale_finished is True and screen.cart.entries

    def _fail(*a, **kw):
        raise AssertionError("a finished ticket must clear without asking")
    monkeypatch.setattr(QMessageBox, "question", staticmethod(_fail))
    screen.btn_clear.click()

    assert screen.cart.entries == []
    assert screen.sale_finished is True


def test_clear_cart_asks_for_open_ticket(screen, monkeypatch):
    pid, barcode, _ = _add_product(barcode="clr3")
    _scan(screen, barcode)
    monkeypatch.setattr(QMessageBox, "question",
                        staticmethod(lambda *a, **kw: QMessageBox.StandardButton.No))
    screen.btn_clear.click()

    assert len(screen.cart.entries) == 1
    assert screen.sale_finished is False


def test_unfreeze_ticket_clears_previous_cart(screen):
    pid, barcode, _ = _add_product(barcode="uf1", price=5.0)
    _scan(screen, barcode)
    screen._open_payment("cash")  # freeze via full payment
    assert screen.sale_finished is True

    screen._unfreeze_ticket()

    assert screen.sale_finished is False
    assert screen.cart.entries == []
    assert screen._current_sale_id is None


# ── Reopen ticket + reversal lines ───────────────────────────────────────

def test_reopen_ticket_restores_snapshot_without_clearing(screen):
    pid, barcode, _ = _add_product(barcode="reopen1", price=5.0)
    _scan(screen, barcode)
    screen._open_payment("cash")
    sale_id = screen._current_sale_id

    screen._reopen_ticket()

    assert screen.sale_finished is False
    assert screen._current_sale_id == sale_id
    assert len(screen.cart.entries) == 1
    assert screen.cart.entries[0].product_id == pid


def test_reopen_ticket_noop_when_not_finished(screen):
    pid, barcode, _ = _add_product(barcode="reopen2")
    _scan(screen, barcode)  # unfreezes -> sale_finished False
    screen._reopen_ticket()  # should be a no-op
    assert screen._current_sale_id is None


def test_reopen_ticket_allowed_when_invoice_not_sent(screen):
    """An invoice is editable right up until it's actually sent — reopening
    the sale it came from must be allowed while invoice.sent_at is still
    None (see SalesService.mark_invoice_sent)."""
    with get_session() as session:
        client = ClientService.create(
            session, name="Acme", vatNumber="V1", street="1 Main St", zip_code="1000", city="Brussels",
        )
        client_id = client.id
    pid, barcode, _ = _add_product(barcode="reopen3", price=5.0)

    screen.set_client(client_id, "Acme")
    _scan(screen, barcode)
    screen._open_payment("cash")
    sale_id = screen._current_sale_id

    screen._reopen_ticket()

    assert screen.sale_finished is False  # reopened successfully
    assert screen._current_sale_id == sale_id
    with get_session() as session:
        sale = session.query(Sale).filter_by(id=sale_id).first()
        assert sale.invoice is not None
        assert sale.invoice.sent_at is None


def test_reopen_ticket_blocked_once_invoice_sent(screen):
    """Once SalesService.mark_invoice_sent() has locked the invoice, the
    sale it came from must stay immutable — reopening is refused."""
    with get_session() as session:
        client = ClientService.create(
            session, name="Acme", vatNumber="V1", street="1 Main St", zip_code="1000", city="Brussels",
        )
        client_id = client.id
    pid, barcode, _ = _add_product(barcode="reopen4", price=5.0)

    screen.set_client(client_id, "Acme")
    _scan(screen, barcode)
    screen._open_payment("cash")
    sale_id = screen._current_sale_id
    assert screen.sale_finished is True

    with get_session() as session:
        SalesService.mark_invoice_sent(session, sale_id)

    screen._reopen_ticket()

    assert screen.sale_finished is True  # still frozen — reopen was refused
    assert screen._current_sale_id == sale_id
    assert not screen.overlay.isHidden()
    with get_session() as session:
        sale = session.query(Sale).filter_by(id=sale_id).first()
        assert sale.invoice is not None
        assert sale.invoice.sent_at is not None
        assert sale.status == "completed"  # untouched by the refused reopen


def test_removing_item_after_reopen_appends_reversal_line(screen):
    pid, barcode, _ = _add_product(barcode="rev1", price=5.0, stock_quantity=50)
    _scan(screen, barcode)
    screen._open_payment("cash")
    screen._reopen_ticket()

    original_row = screen._row_to_entry.index(0)
    screen.cart_table.selectRow(original_row)
    screen._remove_selected()

    assert len(screen.cart.entries) == 2
    original = screen.cart.entries[0]
    reversal = screen.cart.entries[1]
    assert original.has_reversal is True
    assert reversal.is_reversal is True
    assert reversal.quantity == -1


def test_reversal_line_copies_original_tax_rate(screen):
    pid, barcode, _ = _add_product(barcode="rev_tax", price=10.0, tax=21, stock_quantity=50)
    _scan(screen, barcode)
    screen._open_payment("cash")
    screen._reopen_ticket()

    original_row = screen._row_to_entry.index(0)
    screen.cart_table.selectRow(original_row)
    screen._remove_selected()

    original, reversal = screen.cart.entries
    assert original.tax_rate == 21
    assert reversal.tax_rate == 21
    assert reversal.base_tax_rate == 21


def test_adding_a_promo_item_selects_the_item_not_its_promo_line(screen):
    pid, barcode, _ = _add_product(barcode="promo_sel", price=10.0)
    with get_session() as session:
        promo = ProductService.create_promo(session, "New Year Promo")
        ProductService.set_promo_items(
            session, promo.id, [{"product_id": pid, "discount_type": "percent", "discount_value": 15.0}]
        )
    _scan(screen, barcode)
    assert len(screen.cart.entries) == 2  # CartItem + its promo DiscountEntry
    assert screen._get_selected_entry_index() == 0


def test_remove_selected_on_promo_discount_removes_the_product_line(screen):
    """Selecting the promo's DiscountEntry row (not the product row) and
    deleting it removes the product line too — the discount isn't a
    standalone thing you can drop while keeping the item."""
    pid, barcode, _ = _add_product(barcode="promo1", price=10.0)
    with get_session() as session:
        promo = ProductService.create_promo(session, "New Year Promo")
        ProductService.set_promo_items(
            session, promo.id, [{"product_id": pid, "discount_type": "percent", "discount_value": 15.0}]
        )
    _scan(screen, barcode)
    assert len(screen.cart.entries) == 2  # CartItem + its promo DiscountEntry

    discount_idx = 1
    screen.cart_table.selectRow(screen._row_to_entry.index(discount_idx))
    screen._remove_selected()

    assert screen.cart.entries == []


def test_remove_selected_on_promo_discount_after_reopen_reverses_the_product_line(screen):
    """Same, but on a reopened (already-paid) ticket: deleting the promo
    discount row reverses the underlying product line, same as deleting the
    product row itself would — and the discount line disappears rather than
    getting an offsetting entry."""
    pid, barcode, _ = _add_product(barcode="promo2", price=10.0, stock_quantity=50)
    with get_session() as session:
        promo = ProductService.create_promo(session, "New Year Promo")
        ProductService.set_promo_items(
            session, promo.id, [{"product_id": pid, "discount_type": "percent", "discount_value": 15.0}]
        )
    _scan(screen, barcode)
    screen._open_payment("cash")
    screen._reopen_ticket()
    assert len(screen.cart.entries) == 2  # CartItem + its promo DiscountEntry

    discount_idx = 1
    screen.cart_table.selectRow(screen._row_to_entry.index(discount_idx))
    screen._remove_selected()

    assert len(screen.cart.entries) == 2  # original (voided) + reversal line — discount gone
    original, reversal = screen.cart.entries
    assert isinstance(original, CartItem) and original.has_reversal is True
    assert isinstance(reversal, CartItem) and reversal.is_reversal is True
    assert screen.cart.total == 0.0


def test_reversal_capped_at_one_per_line(screen):
    pid, barcode, _ = _add_product(barcode="rev2", price=5.0, stock_quantity=50)
    _scan(screen, barcode)
    screen._open_payment("cash")
    screen._reopen_ticket()

    original_idx = 0
    screen.cart_table.selectRow(screen._row_to_entry.index(original_idx))
    screen._remove_selected()  # first reversal — ok
    assert len(screen.cart.entries) == 2

    # Select the (now capped) original again and try to reverse it a second time.
    screen.cart_table.selectRow(screen._row_to_entry.index(original_idx))
    screen._remove_selected()

    assert len(screen.cart.entries) == 2  # blocked — no second reversal appended


def test_removing_the_reversal_line_uncaps_the_original(screen):
    pid, barcode, _ = _add_product(barcode="rev3", price=5.0, stock_quantity=50)
    _scan(screen, barcode)
    screen._open_payment("cash")
    screen._reopen_ticket()

    screen.cart_table.selectRow(screen._row_to_entry.index(0))
    screen._remove_selected()  # creates reversal at index 1
    assert screen.cart.entries[0].has_reversal is True

    reversal_idx = 1
    screen.cart_table.selectRow(screen._row_to_entry.index(reversal_idx))
    screen._remove_selected()  # removes the reversal line itself

    assert len(screen.cart.entries) == 1
    assert screen.cart.entries[0].has_reversal is False



def test_void_and_unvoid_survive_any_number_of_reopen_cycles(screen):
    """Reopen → void → pay → reopen → delete the reversal → pay → … as many
    times as needed: the reversal's link to its original is saved with the
    sale, so deleting it after a reopen still un-voids the original."""
    pid, barcode, _ = _add_product(barcode="rev_cycle", price=5.0, stock_quantity=50)
    _scan(screen, barcode)
    screen._open_payment("cash")

    for _ in range(3):
        screen._reopen_ticket()
        screen.cart_table.selectRow(screen._row_to_entry.index(0))
        screen._remove_selected()  # void the original
        assert [e.quantity for e in screen.cart.entries] == [1, -1]
        screen._open_payment("cash")
        assert screen.cart.total == 0.0

        screen._reopen_ticket()
        screen.cart_table.selectRow(screen._row_to_entry.index(1))
        screen._remove_selected()  # delete the reversal again
        assert len(screen.cart.entries) == 1
        assert screen.cart.entries[0].has_reversal is False
        screen._open_payment("cash")
        assert screen.cart.total == 5.0

    with get_session() as session:
        assert session.query(Sale).filter_by(status="completed").count() == 1


def test_unvoid_after_reopen_restores_the_promo_discount(screen):
    pid, barcode, _ = _add_product(barcode="rev_promo", price=10.0, stock_quantity=50)
    with get_session() as session:
        promo = ProductService.create_promo(session, "Promo")
        ProductService.set_promo_items(
            session, promo.id, [{"product_id": pid, "discount_type": "percent", "discount_value": 10.0}]
        )
    _scan(screen, barcode)
    screen._open_payment("cash")
    screen._reopen_ticket()
    screen.cart_table.selectRow(screen._row_to_entry.index(0))
    screen._remove_selected()
    screen._open_payment("cash")

    screen._reopen_ticket()
    reversal_idx = next(i for i, e in enumerate(screen.cart.entries) if isinstance(e, CartItem) and e.is_reversal)
    screen.cart_table.selectRow(screen._row_to_entry.index(reversal_idx))
    screen._remove_selected()

    assert screen.cart.total == 9.0  # original back, with its 10% promo line

def test_repaying_a_reopened_ticket_overwrites_the_same_sale(screen):
    pid, barcode, _ = _add_product(barcode="rev4", price=5.0, stock_quantity=50)
    _scan(screen, barcode)
    screen._open_payment("cash")
    sale_id = screen._current_sale_id

    screen._reopen_ticket()
    _scan(screen, barcode)  # second line, total now 10.0
    screen._open_payment("cash")

    assert screen._current_sale_id == sale_id
    with get_session() as session:
        assert session.query(Sale).filter_by(status="completed").count() == 1
        sale = session.query(Sale).filter_by(id=sale_id).first()
    assert sale.final_amount == 10.0


def test_send_invoice_refused_while_ticket_is_reopened(screen, monkeypatch):
    """Sending locks the sale; the payment saving the reopened edits would then fail."""
    client_id = _make_client("Acme", "BE", "BE0234567873")
    pid, barcode, _ = _add_product(barcode="send1", price=5.0)
    screen.set_client(client_id, "Acme")
    _scan(screen, barcode)
    screen._open_payment("cash")
    screen._reopen_ticket()
    started = []
    monkeypatch.setattr("app.ui.pos_screen.InvoiceSendWorker", lambda *a, **kw: started.append(a))

    screen._send_invoice()

    assert started == []
    assert "reopened" in screen.overlay.message_label.text()


class _FakeSendWorker:
    """Stands in for InvoiceSendWorker: never runs, so the send stays in
    progress until the test calls the screen's result slot itself."""
    started = []
    methods = []  # the use_peppol / use_email each was started with

    class _Signal:
        def connect(self, slot):
            pass

    def __init__(self, erp, invoice_data, **kwargs):
        self.invoice_data = invoice_data
        self.methods.append(kwargs)
        self.succeeded = self.failed = self.finished = self._Signal()

    def start(self):
        self.started.append(self.invoice_data)

    def deleteLater(self):
        pass


@pytest.fixture
def fake_send(monkeypatch):
    """Send invoice starts a _FakeSendWorker; returns the payloads sent."""
    monkeypatch.setattr(_FakeSendWorker, "started", [])
    monkeypatch.setattr(_FakeSendWorker, "methods", [])
    monkeypatch.setattr("app.ui.pos_screen.InvoiceSendWorker", _FakeSendWorker)
    monkeypatch.setattr("app.ui.pos_screen.ErpService", lambda **kw: None)
    monkeypatch.setattr("app.ui.pos_screen.get_erp_data", lambda session: {"url": "x"})
    return _FakeSendWorker.started


def _paid_invoice(screen, barcode):
    """Rings up and pays a 5.00 invoice on the active tab; returns its sale id."""
    screen.set_client(_make_client("Acme", "BE", "BE0234567873"), "Acme")
    _add_product(barcode=barcode, price=5.0)
    _scan(screen, barcode)
    screen._open_payment("cash")
    return screen._current_sale_id


@pytest.mark.parametrize("country, vat, peppol_on, use_peppol", [
    ("BE", "BE0234567873", True, True),
    ("LU", "LU36682556", True, False),   # foreign: email only
    ("BE", "BE0234567873", False, False),
])
def test_peppol_is_only_used_for_domestic_clients(screen, fake_send, monkeypatch, country, vat, peppol_on, use_peppol):
    monkeypatch.setattr("app.ui.pos_screen.INVOICE_USE_PEPPOL", peppol_on)
    monkeypatch.setattr("app.ui.pos_screen.INVOICE_USE_EMAIL", True)
    screen.set_client(_make_client("Acme", country, vat), "Acme")
    _add_product(barcode="peppol1", price=5.0)
    _scan(screen, "peppol1")
    screen._open_payment("cash")

    screen._send_invoice()

    assert _FakeSendWorker.methods == [{"use_peppol": use_peppol, "use_email": True}]


def test_invoice_cannot_be_reopened_while_it_is_being_sent(screen, fake_send):
    """An edit meanwhile would lock the POS on other amounts than the ERP got."""
    sale_id = _paid_invoice(screen, "send3")
    screen._send_invoice()
    assert len(fake_send) == 1

    screen._reopen_ticket()
    assert screen.sale_finished is True
    assert "being sent" in screen.overlay.message_label.text()

    # Nor from another tab showing the same sale.
    screen.set_active_tab(2)
    screen.show_sale(sale_id)
    screen._reopen_ticket()
    assert screen.sale_finished is True

    # A failed send leaves the invoice editable again.
    screen._on_invoice_send_failed("I-1", "no connection")
    screen._reopen_ticket()
    assert screen.sale_finished is False


def test_another_sale_can_be_reopened_while_an_invoice_is_being_sent(screen, fake_send):
    _paid_invoice(screen, "send4")
    screen._send_invoice()
    _add_product(barcode="other1", price=3.0)
    _scan(screen, "other1")
    screen._open_payment("cash")

    screen._reopen_ticket()

    assert screen.sale_finished is False


def test_invoice_reopened_on_another_tab_cannot_be_sent(screen, fake_send):
    sale_id = _paid_invoice(screen, "send5")
    screen._reopen_ticket()
    screen.set_active_tab(2)
    screen.show_sale(sale_id)

    screen._send_invoice()

    assert fake_send == []
    assert screen.overlay.message_label.text() == "Ticket already opened"


def test_ticket_cannot_be_reopened_on_two_tabs(screen):
    """Both tabs would overwrite the same sale; the last one paid would win."""
    _add_product(barcode="twice1", price=5.0)
    _scan(screen, "twice1")
    screen._open_payment("cash")
    sale_id = screen._current_sale_id
    screen._reopen_ticket()

    screen.set_active_tab(2)
    screen.show_sale(sale_id)
    screen._reopen_ticket()
    assert screen.sale_finished is True
    assert screen.overlay.message_label.text() == "Ticket already opened"

    # Once the first tab has paid, the second can reopen it, with its edits.
    screen.set_active_tab(1)
    _scan(screen, "twice1")
    screen._open_payment("cash")
    screen.set_active_tab(2)
    screen._reopen_ticket()
    assert screen.sale_finished is False
    assert screen.cart.total == 10.0


def test_repaying_reopened_ticket_after_invoice_sent_keeps_ticket_open(screen):
    """If the invoice got locked meanwhile, paying shows why and keeps the
    ticket and its partial payments, instead of the generic crash dialog."""
    client_id = _make_client("Acme", "BE", "BE0234567873")
    pid, barcode, _ = _add_product(barcode="send2", price=5.0)
    screen.set_client(client_id, "Acme")
    _scan(screen, barcode)
    screen._open_payment("cash")
    sale_id = screen._current_sale_id
    screen._reopen_ticket()
    _scan(screen, barcode)  # total now 10.00
    screen.cart_input.setText("4")
    screen._open_payment("cash")  # partial
    with get_session() as session:
        SalesService.mark_invoice_sent(session, sale_id)

    screen._open_payment("cash")  # pays the remaining 6.00

    assert screen.sale_finished is False
    assert "already been sent" in screen.overlay.message_label.text()
    assert [e.amount for e in screen.cart.entries if isinstance(e, PaymentEntry)] == [4.0]
    with get_session() as session:
        assert session.get(Sale, sale_id).final_amount == 5.0


def test_reopened_ticket_recovered_after_crash_keeps_saved_lines_locked(screen, qtbot):
    """The saved lines of a reopened sale must still be reversed, not deleted,
    after the POS restarts with the ticket open (they'd vanish from the Z
    report's mistakes otherwise)."""
    pid, barcode, _ = _add_product(barcode="lock1", price=5.0, stock_quantity=50)
    _scan(screen, barcode)
    screen._open_payment("cash")
    screen._reopen_ticket()
    _scan(screen, barcode)  # a new, unlocked line; autosaves the open ticket

    restarted = POSScreen()
    qtbot.addWidget(restarted)

    assert [e.locked for e in restarted.cart.entries] == [True, False]
    restarted.cart_table.selectRow(0)
    restarted._remove_selected()
    items = [e for e in restarted.cart.entries if isinstance(e, CartItem)]
    assert len(items) == 3 and items[2].is_reversal and items[2].reversal_of is items[0]


def test_client_cannot_change_once_part_is_paid(screen):
    client_id = _make_client("Euro", "NL", "NL123456789B01")
    pid, barcode, _ = _add_product(barcode="cl1", price=12.10, tax=21)
    _scan(screen, barcode)
    screen.cart_input.setText("5")
    screen._open_payment("cash")  # partial

    screen.set_client(client_id, "Euro")

    assert screen.is_invoice is False
    assert screen.cart.total == 12.10


def test_reopened_receipt_cannot_switch_to_a_foreign_client(screen):
    """Its saved lines were charged with VAT; zero-rating them in place would
    change what was already charged."""
    foreign = _make_client("Euro", "NL", "NL123456789B01")
    pid, barcode, _ = _add_product(barcode="cl2", price=12.10, tax=21)
    _scan(screen, barcode)
    screen._open_payment("cash")
    screen._reopen_ticket()

    screen.set_client(foreign, "Euro")

    assert screen.is_invoice is False
    assert screen.cart.total == 12.10
    assert screen.overlay.message_label.text() == "Invoice client cannot change"


def test_reopened_receipt_can_become_an_invoice_for_a_domestic_client(screen):
    domestic = _make_client("Acme", "BE", "BE0234567873")
    pid, barcode, _ = _add_product(barcode="cl3", price=12.10, tax=21)
    _scan(screen, barcode)
    screen._open_payment("cash")
    screen._reopen_ticket()

    screen.set_client(domestic, "Acme")

    assert screen.is_invoice is True and screen.client_id == domestic
    assert screen.cart.total == 12.10


def test_reopened_ticket_blocks_quantity_changes(screen):
    pid, barcode, _ = _add_product(barcode="rev5", price=5.0, stock_quantity=50)
    _scan(screen, barcode)
    screen._increase_product()  # quantity 1 -> 2, before the sale is ever frozen
    screen._open_payment("cash")

    screen._reopen_ticket()
    entry = _selected_entry(screen)
    assert entry.quantity == 2

    screen._increase_product()
    assert entry.quantity == 2

    screen._decrease_product()
    assert entry.quantity == 2


# ── Tab state persistence ────────────────────────────────────────────────

def test_switching_tabs_preserves_independent_carts(screen):
    pid, barcode, _ = _add_product(barcode="tab1", price=5.0)
    _scan(screen, barcode)
    assert len(screen.cart.entries) == 1

    screen.set_active_tab(2)
    assert screen.cart.entries == []  # fresh tab 2 cart

    pid2, barcode2, _ = _add_product(barcode="tab2", price=3.0)
    _scan(screen, barcode2)

    screen.set_active_tab(1)
    assert len(screen.cart.entries) == 1
    assert screen.cart.entries[0].product_barcode == "tab1"

    screen.set_active_tab(2)
    assert len(screen.cart.entries) == 1
    assert screen.cart.entries[0].product_barcode == "tab2"


def test_switching_to_an_unused_tab_shows_no_zero_total(screen):
    """A fresh tab is "finished" but has nothing paid: it must look like a
    cleared tab (frozen input row), not a paid ticket saying "Total 0.00"."""
    _, barcode, _ = _add_product(barcode="tab0", price=5.0)
    _scan(screen, barcode)

    screen.set_active_tab(2)

    assert screen.input_stack.currentWidget() is screen.cart_input
    assert screen.ticket_total_lbl.isHidden()
    assert screen.footer_total_lbl.text() == ""


def test_switching_back_to_a_paid_tab_still_shows_its_total(screen):
    _, barcode, _ = _add_product(barcode="tabpaid", price=5.0)
    _scan(screen, barcode)
    screen._open_payment("cash")

    screen.set_active_tab(2)
    screen.set_active_tab(1)

    assert screen.input_stack.currentWidget() is screen.payment_footer
    assert screen.footer_total_lbl.text() == "Total  5.00"


def test_clearing_a_paid_ticket_blanks_the_paid_total(screen):
    _, barcode, _ = _add_product(barcode="tabclr", price=5.0)
    _scan(screen, barcode)
    screen._open_payment("cash")

    screen._clear_cart(override=True)

    assert screen.footer_total_lbl.text() == ""


def test_switching_to_same_tab_is_noop(screen):
    pid, barcode, _ = _add_product(barcode="tab3")
    _scan(screen, barcode)
    screen.set_active_tab(1)  # already active
    assert len(screen.cart.entries) == 1


# ── Sale browsing (previous/next) ────────────────────────────────────────

def test_previous_sale_with_no_sales_shows_overlay(screen):
    screen._previous_sale()
    assert not screen.overlay.isHidden()


def test_next_sale_when_on_latest_shows_overlay(screen):
    pid, barcode, _ = _add_product(barcode="nav1", price=5.0)
    _scan(screen, barcode)
    screen._open_payment("cash")  # first sale of the (fresh) day

    screen._next_sale()
    assert not screen.overlay.isHidden()


def test_previous_sale_loads_earlier_sale(screen):
    pid, barcode, _ = _add_product(barcode="nav2", price=5.0)
    _scan(screen, barcode)
    screen._open_payment("cash")
    first_sale_id = screen._current_sale_id

    screen._clear_cart(override=True)
    pid2, barcode2, _ = _add_product(barcode="nav3", price=7.0)
    _scan(screen, barcode2)
    screen._open_payment("cash")

    screen._previous_sale()

    assert screen._current_sale_id == first_sale_id
    assert screen.cart.entries[0].product_barcode == "nav2"


def test_previous_then_next_returns_to_the_same_sale(screen):
    """_browse_index() derives position from _current_sale_id on demand
    rather than a maintained cursor — stepping back and forth must still
    land on the sale you started from."""
    pid, barcode, _ = _add_product(barcode="nav5", price=5.0)
    _scan(screen, barcode)
    screen._open_payment("cash")

    screen._clear_cart(override=True)
    pid2, barcode2, _ = _add_product(barcode="nav5b", price=6.0)
    _scan(screen, barcode2)
    screen._open_payment("cash")
    second_sale_id = screen._current_sale_id

    screen._previous_sale()  # steps to the first of the two sales above
    screen._next_sale()      # and back

    assert screen._current_sale_id == second_sale_id


def test_browsing_sees_sales_made_after_the_screen_was_built(screen):
    """Regression: the list of today's sales was read once at startup."""
    pid, barcode, _ = _add_product(barcode="nav7", price=5.0)
    with get_session() as session:
        product = ProductService.get_by_id(session, pid)
        cart = Cart()
        cart.add_product(product)
        elsewhere = SalesService.finalize_sale(session, cart, payment_method="cash").id

    screen._previous_sale()

    assert screen._current_sale_id == elsewhere


def test_browsing_skips_sales_purged_by_a_z_report(screen):
    pid, barcode, _ = _add_product(barcode="nav8", price=5.0)
    _scan(screen, barcode)
    screen._open_payment("cash")
    first = screen._current_sale_id
    screen._clear_cart(override=True)
    _scan(screen, barcode)
    screen._open_payment("cash")
    second = screen._current_sale_id
    with get_session() as session:
        session.delete(session.get(Sale, first))  # as the Z report's purge does
        session.commit()

    screen._previous_sale()

    assert screen._current_sale_id == second  # stays put: nothing earlier
    assert screen.overlay.message_label.text() == "No earlier sales"


def test_show_sale_jumps_directly_to_sale_by_id(screen):
    """show_sale() takes a Sale.id (e.g. from ReportsScreen.sale_selected),
    not a table row or list position — it must load exactly that sale
    regardless of where it sits in sale_ids."""
    pid, barcode, _ = _add_product(barcode="nav6", price=5.0)
    _scan(screen, barcode)
    screen._open_payment("cash")
    target_sale_id = screen._current_sale_id

    screen._clear_cart(override=True)
    pid2, barcode2, _ = _add_product(barcode="nav7", price=9.0)
    _scan(screen, barcode2)
    screen._open_payment("cash")

    screen.show_sale(target_sale_id)

    assert screen._current_sale_id == target_sale_id
    assert screen.cart.entries[0].product_barcode == "nav6"


def test_browsing_blocked_while_sale_active(screen):
    pid, barcode, _ = _add_product(barcode="nav4", price=5.0)
    _scan(screen, barcode)  # active, unfinished sale

    screen._previous_sale()
    assert not screen.overlay.isHidden()


# ── Admin ─────────────────────────────────────────────────────────────

def test_set_admin_sets_admin_flag(screen):
    screen.set_admin(True)
    assert screen.isAdmin is True


# ── Refund / credit-note (RF / CN) mode ──────────────────────────────────

def test_tab_has_open_ticket_only_while_building(screen):
    pid, _, _ = _add_product(barcode="rf0")
    assert screen.tab_has_open_ticket(1) is False
    screen.add_product_by_id(pid)
    assert screen.tab_has_open_ticket(1) is True
    assert screen.tab_has_open_ticket(2) is False
    screen._open_payment("cash")
    assert screen.tab_has_open_ticket(1) is False


def _press_rf_cn(screen):
    """The RF / CN button lives on the Settings screen, which does the admin
    check; MainWindow then flips the active tab's mode via set_rf_cn()."""
    screen.set_rf_cn(not screen.cart.is_refund)


def test_rf_cn_mode_adds_products_with_negative_quantity(screen, qtbot):
    pid, barcode, _ = _add_product(barcode="rf1", price=5.0)
    with qtbot.waitSignal(screen.rf_cn_mode_changed, timeout=1000) as blocker:
        _press_rf_cn(screen)
    assert blocker.args == [True]
    assert screen.cart.is_refund is True

    screen.cart_input.setText("3")
    screen.add_product_by_id(pid)

    assert screen.cart.entries[0].quantity == -3
    assert screen.cart.total == -15.0


def test_rf_cn_pending_weight_amount_goes_negative(screen):
    pid, _, _ = _add_product(barcode="rf3", unit="kg", price=10.0)
    _press_rf_cn(screen)
    screen.add_product_by_id(pid)
    screen.cart_input.setText("0.5")
    screen._on_barcode_enter()
    assert screen.cart.entries[0].quantity == -0.5
    assert screen.cart.total == -5.0


def test_rf_cn_plus_minus_move_away_from_and_toward_zero(screen):
    pid, _, _ = _add_product(barcode="rf4")
    _press_rf_cn(screen)
    screen.add_product_by_id(pid)
    screen._increase_product()
    assert screen.cart.entries[0].quantity == -2
    screen._decrease_product()
    assert screen.cart.entries[0].quantity == -1


def test_rf_cn_payment_saves_rf_sale_pays_out_and_stays_in_mode(screen):
    pid, _, _ = _add_product(barcode="rf5", price=5.0, stock_quantity=10)
    _press_rf_cn(screen)
    screen.cart_input.setText("2")
    screen.add_product_by_id(pid)
    screen._open_payment("cash")

    assert screen.sale_finished is True
    assert screen.cart.is_refund is True
    with get_session() as session:
        sale = session.query(Sale).filter_by(id=screen._current_sale_id).one()
        assert sale.sale_number.startswith("RF-")
        assert sale.is_refund
        assert sale.final_amount == -10.0
        assert sale.change_given == 0.0
        assert json.loads(sale.payment_breakdown) == [{"method": "cash", "amount": -10.0}]
        assert ProductService.get_by_id(session, pid).stock_quantity == 12


def test_rf_cn_with_client_creates_credit_note(screen):
    pid, _, _ = _add_product(barcode="rf6", price=5.0)
    with get_session() as session:
        client = ClientService.create(
            session, name="Acme", vatNumber="V1", street="1 Main St", zip_code="1000", city="Brussels",
        )
        client_id = client.id
    _press_rf_cn(screen)
    screen.set_client(client_id, "Acme")
    screen.add_product_by_id(pid)
    screen._open_payment("card")

    with get_session() as session:
        sale = session.query(Sale).filter_by(id=screen._current_sale_id).one()
        assert sale.sale_number.startswith("RF-")
        assert sale.invoice.invoice_number.startswith("CN-")
        assert sale.invoice.is_credit_note


def test_rf_cn_mode_survives_clear_cart(screen):
    pid, _, _ = _add_product(barcode="rf8")
    _press_rf_cn(screen)
    screen.add_product_by_id(pid)
    screen._clear_cart()
    assert screen.cart.is_refund is True


def test_rf_cn_mode_carries_into_next_ticket_until_button_pressed(screen):
    pid, _, _ = _add_product(barcode="rf9", price=5.0)
    _press_rf_cn(screen)
    screen.add_product_by_id(pid)
    screen._open_payment("cash")

    screen.add_product_by_id(pid)  # starts the next ticket
    assert screen.cart.entries[0].quantity == -1

    screen._clear_cart()
    _press_rf_cn(screen)  # pressed again: leave the mode
    assert screen.cart.is_refund is False
    screen.add_product_by_id(pid)
    assert screen.cart.entries[0].quantity == 1


def test_rf_cn_mode_is_per_tab(screen):
    _press_rf_cn(screen)
    screen.set_active_tab(2)
    assert screen.cart.is_refund is False
    screen.set_active_tab(1)
    assert screen.cart.is_refund is True


def test_reopen_and_browse_do_not_change_rf_cn_mode(screen):
    pid, _, _ = _add_product(barcode="rf7")
    _press_rf_cn(screen)
    screen.add_product_by_id(pid)
    screen._open_payment("cash")

    screen._previous_sale()
    assert screen.cart.is_refund is True
    screen._reopen_ticket()
    assert screen.cart.is_refund is True


def test_adding_past_visible_rows_scrolls_last_row_fully_into_view(screen, qtbot):
    screen.resize(1000, 700)
    screen.show()
    qtbot.waitExposed(screen)
    for i in range(40):
        pid, _, _ = _add_product(name=f"P{i}", barcode=f"BC{i:04d}")
        screen.add_product_by_id(pid)
    qtbot.wait(20)  # let the deferred scroll run

    table = screen.cart_table
    last = table.model().index(table.rowCount() - 1, 0)
    rect = table.visualRect(last)
    assert table.verticalScrollBar().value() > 0
    assert rect.top() >= 0
    assert rect.bottom() <= table.viewport().height()


def test_send_invoice_ignored_while_previous_send_in_progress(screen, monkeypatch):
    shown = []
    monkeypatch.setattr(screen, "_show_overlay", lambda *a, **kw: shown.append(a))
    screen._invoice_send_in_progress = True

    screen.btn_send_invoice.click()

    assert screen.btn_send_invoice.isEnabled()
    assert shown == []  # returned before even checking for a ticket


def test_send_invoice_result_clears_in_progress(screen):
    screen._invoice_send_in_progress = True
    screen._on_invoice_send_failed("I-0001", "boom")
    assert screen._invoice_send_in_progress is False


# ── Client VAT treatment survives browsing / reopening / recovery ────────

def _make_client(name, country, vat):
    with get_session() as session:
        return ClientService.create(
            session, name=name, vatNumber=vat, street=f"1 {name} St", zip_code="1000", city="City", country=country,
        ).id


def test_reopening_a_browsed_foreign_invoice_keeps_new_lines_zero_rated(screen):
    """Regression: browsing back to an EU invoice and reopening it reset the
    cart to domestic, so a line added then got Belgian VAT and price."""
    client_id = _make_client("Foreign Co", "FR", "FR1")
    _, barcode, _ = _add_product(barcode="dom1", price=10.0, tax=21)
    _scan(screen, barcode)
    screen.set_client(client_id, "Foreign Co")
    screen._open_payment("card")
    invoice_sale_id = screen._current_sale_id

    screen._clear_cart(override=True)
    _scan(screen, barcode)
    screen._open_payment("card")  # a later receipt, so there's something to browse back from
    screen._previous_sale()
    assert screen._current_sale_id == invoice_sale_id

    screen._reopen_ticket()
    _scan(screen, barcode)

    added = screen.cart.entries[-1]
    assert (added.tax_rate, added.unit_price) == (0, 8.26)
    assert (screen.is_invoice, screen.client_id) == (True, client_id)


def test_reopening_a_browsed_receipt_after_an_invoice_stays_a_domestic_receipt(screen):
    """Regression: the frozen invoice's client stayed attached while browsing
    back to an earlier receipt, so reopening and repaying it turned the
    receipt into an invoice for that client, with zero-rated new lines."""
    client_id = _make_client("Foreign Co", "FR", "FR1")
    _, barcode, _ = _add_product(barcode="dom2", price=10.0, tax=21)
    _scan(screen, barcode)
    screen._open_payment("cash")
    receipt_id = screen._current_sale_id

    screen._clear_cart(override=True)
    _scan(screen, barcode)
    screen.set_client(client_id, "Foreign Co")
    screen._open_payment("card")

    screen._previous_sale()
    assert screen._current_sale_id == receipt_id
    screen._reopen_ticket()
    _scan(screen, barcode)
    added = screen.cart.entries[-1]
    assert (added.tax_rate, added.unit_price) == (21, 10.0)
    assert (screen.is_invoice, screen.client_id) == (False, None)

    screen._open_payment("cash")
    with get_session() as session:
        assert session.get(Sale, receipt_id).invoice is None


# ── Cart table rendering: every row type ────────────────────────────────

def _rendered(screen):
    """(texts, background, bold, divider) per drawn row, as the customer display gets them."""
    return [(r["texts"], r["background"], r["bold"], r["divider"]) for r in screen._display_rows()]


def _line(name, qty, price, unit="pcs", **kw):
    return CartItem(product_id=1, product_name=name, product_barcode="", unit_price=price,
                    quantity=qty, tax_rate=21, unit=unit, **kw)


def test_cart_rows_render_every_entry_type(screen):
    from app.constants.colors import (
        COLOR_ROW_DIVIDER, COLOR_ROW_PAYMENT, COLOR_ROW_PENDING, COLOR_ROW_SUMMARY,
    )
    screen.sale_finished = False
    screen._set_frozen_style(False)
    screen.cart.entries = [
        _line("Cola", 2, 5.0),
        _line("Apples", 1.25, 3.0, unit="kg"),
        _line("Pears", None, 2.0, unit="kg"),             # weighed, awaiting its weight
        _line("Misc", 1, 0.0, is_open_price=True),        # open price, awaiting its price
        _line("Gift", 1, 7.5, is_open_price=True),
        _line("Ham", -0.5, 10.0, unit="kg"),              # weighed refund line
    ]
    screen.cart.add_subtotal()
    screen.cart.apply_percent_discount(10)
    screen._refresh_cart(select_last=True)

    assert screen.ticket_total_lbl.text() == "Total  14.63"
    item_rows = [
        (["2", "Cola", "5.00", "10.00"], None, False, False),
        (["1", "Apples  ·  1.25kg", "3.00/kg", "3.75"], None, False, False),
        (["1", "Pears  ·  ?", "2.00/kg", "?"], COLOR_ROW_PENDING, False, False),
        (["1", "Misc", "?", "?"], COLOR_ROW_PENDING, False, False),
        (["1", "Gift", "7.50", "7.50"], None, False, False),
        (["-1", "Ham  ·  0.5kg", "10.00/kg", "-5.00"], None, False, False),
        (["3", "SUBTOTAL", "", "16.25"], COLOR_ROW_SUMMARY, True, False),
        (["", "MANUAL DISCOUNT 10%", "", "-1.62"], COLOR_ROW_SUMMARY, True, False),
    ]
    assert _rendered(screen) == item_rows
    assert screen._row_to_entry == list(range(8))
    assert screen.cart_table.currentRow() == 7

    # Partial payments: a divider above the first, one row each, any method name.
    screen.cart.entries.append(PaymentEntry(method="cash", amount=5.0))
    screen.cart.entries.append(PaymentEntry(method="voucher", amount=1.0))
    screen._refresh_cart(select_last=True)
    assert screen.ticket_total_lbl.text() == "Remaining  8.63"
    assert _rendered(screen) == item_rows + [
        (["", "", "", ""], COLOR_ROW_DIVIDER, False, True),
        (["", "PAID  Cash", "", "-5.00"], COLOR_ROW_PAYMENT, True, False),
        (["", "PAID  Voucher", "", "-1.00"], COLOR_ROW_PAYMENT, True, False),
    ]
    assert screen._row_to_entry == [0, 1, 2, 3, 4, 5, 6, 7, None, 8, 9]
    assert screen.cart_table.currentRow() == 10

    # Without select_last, the selected line stays selected across a redraw.
    screen._select_cart_row(1)
    screen._refresh_cart()
    assert screen.cart_table.currentRow() == 1


def test_cart_rows_of_a_paid_ticket_show_breakdown_and_change(screen):
    from app.constants.colors import COLOR_ROW_DIVIDER_FROZEN, COLOR_ROW_FROZEN
    _, barcode, _ = _add_product(barcode="rows1", price=20.0)
    _scan(screen, barcode)
    screen.cart_input.setText("5")
    screen._open_payment("cash")
    screen.cart_input.setText("10")
    screen._open_payment("card")
    screen.cart_input.setText("10")
    screen._open_payment("cash")  # 5 change

    assert _rendered(screen) == [
        (["1", "Item", "20.00", "20.00"], None, False, False),
        (["", "", "", ""], COLOR_ROW_DIVIDER_FROZEN, False, True),
        (["", "Cash", "", "15.00"], COLOR_ROW_FROZEN, True, False),
        (["", "Card", "", "10.00"], COLOR_ROW_FROZEN, True, False),
        (["", "Change", "", "-5.00"], COLOR_ROW_FROZEN, True, False),
    ]
    assert screen._row_to_entry == [0, None, None, None, None]
    assert screen.cart_table.currentRow() == 4
    assert screen.ticket_total_lbl.text() == ""


def test_empty_cart_renders_no_rows(screen):
    screen.sale_finished = False
    screen._set_frozen_style(False)
    screen.cart.entries = []
    screen._refresh_cart()
    assert _rendered(screen) == []
    assert screen.ticket_total_lbl.text() == "Total  0.00"


def test_refund_with_a_positive_total_is_refused(screen):
    """A refund pays money out: a ticket in RF mode that adds up to a
    positive amount isn't one, and must not be saved."""
    screen.set_rf_cn(True)
    screen.sale_finished = False
    screen.cart.entries = [_line("Cola", 1, 5.0)]

    screen._open_payment("cash")

    assert screen.sale_finished is False
    assert screen._current_sale_id is None
    assert screen.overlay.message_label.text() == "Nothing to refund"


def test_failed_invoice_send_is_one_error_naming_the_invoice(screen, caplog):
    """That one ERROR line is what lights the error badge for the cashier."""
    import logging
    with caplog.at_level(logging.WARNING):
        screen._on_invoice_send_failed("I-041126-007", "Partner has no email address")

    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert [r.getMessage() for r in errors] == ["Invoice I-041126-007 NOT sent: Partner has no email address"]
