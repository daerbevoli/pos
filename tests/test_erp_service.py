"""Tests for app.core.erp_service.ErpService, with Odoo's API faked."""
from app.core.erp.erp_service import ErpService
from app.core.sale.sales_service import InvoiceLine


def _line(name, rate):
    return InvoiceLine(product_name=name, quantity=1, unit_price_excl_tax=10.0, unit="pcs",
                       tax_rate=rate, line_total_excl_tax=10.0)


def test_invoice_lines_look_up_each_tax_rate_once(monkeypatch):
    erp = ErpService(url="http://odoo", db="db", api_key="key")
    lookups = []
    monkeypatch.setattr(erp, "get_sales_account_id", lambda: 700)
    monkeypatch.setattr(erp, "get_sale_tax_id", lambda rate: lookups.append(rate) or int(rate) + 100)

    lines = erp.create_invoice_lines([_line("A", 6), _line("B", 21), _line("C", 6)])

    assert lookups == [6, 21]
    assert [vals["tax_ids"] for _, _, vals in lines] == [[(6, 0, [106])], [(6, 0, [121])], [(6, 0, [106])]]


# ── A fake Odoo: answers ErpService._call() and records every call ───────

import pytest

from app.core.erp.erp_service import ERPError

CUSTOMER = {"name": "Acme", "street": "Kerkstraat 1", "zip": "2000", "city": "Antwerpen",
            "country": "BE", "vat": "BE 0477.472.701", "phone": None, "email": "acme@example.com"}


class FakeOdoo:
    def __init__(self, partner=None, move=None, email="acme@example.com", peppol="valid", amount_total=24.2,
                 peppol_after_check=None):
        self.partner = partner        # existing res.partner record (dict) or None
        self.move = move              # existing account.move record (dict) or None
        self.email = email
        self.peppol = peppol
        self.peppol_after_check = peppol_after_check  # state once Odoo has checked the partner (None: no answer yet)
        self.amount_total = amount_total  # what Odoo computes for a created invoice
        self.calls = []

    def __call__(self, model, method, payload):
        self.calls.append((model, method, payload))
        if (model, method) == ("res.country", "search"):
            return [32]
        if (model, method) == ("account.journal", "search"):
            return [5]
        if (model, method) == ("account.account", "search"):
            return [700]
        if (model, method) == ("account.tax", "search"):
            return [100 + payload["domain"][1][2]]
        if (model, method) == ("res.partner", "search"):
            return [self.partner["id"]] if self.partner else []
        if (model, method) == ("res.partner", "read"):
            if "peppol_verification_state" in payload["fields"]:
                return [{"email": self.email, "peppol_verification_state": self.peppol}]
            return [self.partner]
        if (model, method) == ("account.move", "search"):
            return [self.move["id"]] if self.move else []
        if (model, method) == ("account.move", "read"):
            return [self.move or {"state": "posted", "partner_id": [9, "Acme"], "peppol_move_state": False,
                                  "amount_total": self.amount_total}]
        if method == "button_account_peppol_check_partner_endpoint" and self.peppol_after_check:
            self.peppol = self.peppol_after_check
        if method == "create":
            return [77]
        return True

    def made(self, model, method):
        return [payload for m, meth, payload in self.calls if (m, meth) == (model, method)]


@pytest.fixture
def erp_with(monkeypatch):
    def _make(odoo):
        erp = ErpService(url="http://odoo", db="db", api_key="key")
        monkeypatch.setattr(erp, "_call", odoo)
        return erp
    return _make


def _invoice_data(price=10.0):
    return {"inv_num": "I-041126-001", "inv_date": "2026-11-04", "due_date": "2026-11-11",
            "to": CUSTOMER, "move_type": "out_invoice", "notes": "", "total": 24.2,
            "items": [InvoiceLine(product_name="A", quantity=2, unit_price_excl_tax=price, unit="pcs",
                                  tax_rate=21, line_total_excl_tax=2 * price)]}


def _move(state="posted", sent=False, amount_total=24.2):
    return {"id": 42, "state": state, "is_move_sent": sent, "peppol_move_state": False,
            "partner_id": [9, "Acme"], "amount_total": amount_total}


def _existing_partner(**changes):
    partner = {"id": 9, "name": "Acme", "street": "Kerkstraat 1", "zip": "2000", "city": "Antwerpen",
               "phone": "+32 3 123 45 67", "email": False, "country_id": [32, "Belgium"]}
    partner.update(changes)
    return partner


def test_partner_is_found_by_the_normalized_vat_number(erp_with):
    odoo = FakeOdoo(partner=_existing_partner())
    erp_with(odoo).get_or_create_partner(CUSTOMER)

    assert odoo.made("res.partner", "search")[0]["domain"] == [["vat", "=", "BE0477472701"]]


def test_found_partner_gets_the_pos_values_that_differ(erp_with):
    odoo = FakeOdoo(partner=_existing_partner(street="Old street 9", country_id=[21, "France"]))

    assert erp_with(odoo).get_or_create_partner(CUSTOMER) == 9

    # email was missing in Odoo, street/country differ; the phone the POS
    # doesn't have stays as Odoo has it.
    assert odoo.made("res.partner", "write") == [
        {"ids": [9], "vals": {"street": "Kerkstraat 1", "email": "acme@example.com", "country_id": 32}},
    ]


def test_found_partner_matching_the_pos_is_left_alone(erp_with):
    odoo = FakeOdoo(partner=_existing_partner(email="acme@example.com"))
    erp_with(odoo).get_or_create_partner(CUSTOMER)

    assert odoo.made("res.partner", "write") == []


def test_existing_invoice_is_logged_and_taken_as_it_is(erp_with, caplog):
    """Same reference and total already in Odoo: not created again nor
    rewritten — only logged."""
    import logging
    odoo = FakeOdoo(partner=_existing_partner(), move=_move())

    with caplog.at_level(logging.INFO):
        assert erp_with(odoo).create_post_invoice(_invoice_data(), use_peppol=True) == (42, False)

    assert odoo.made("account.move", "create") == []
    assert odoo.made("account.move", "write") == []
    assert odoo.made("account.move", "action_post") == []
    assert odoo.made("account.move.line", "read") == []
    assert any("I-041126-001 already exists" in r.getMessage() for r in caplog.records)


def test_existing_draft_invoice_is_posted(erp_with):
    odoo = FakeOdoo(partner=_existing_partner(), move=_move(state="draft"))
    erp_with(odoo).create_post_invoice(_invoice_data(), use_peppol=True)

    assert odoo.made("account.move", "action_post") == [{"ids": [42], "context": {}}]


def test_existing_sent_invoice_reports_sent(erp_with):
    odoo = FakeOdoo(partner=_existing_partner(), move=_move(sent=True))

    assert erp_with(odoo).create_post_invoice(_invoice_data(), use_peppol=True) == (42, True)


def test_existing_cancelled_invoice_is_refused(erp_with):
    odoo = FakeOdoo(partner=_existing_partner(), move=_move(state="cancel"))

    with pytest.raises(ERPError, match="cancelled"):
        erp_with(odoo).create_post_invoice(_invoice_data(), use_peppol=True)


def test_new_invoice_is_created_and_posted(erp_with):
    odoo = FakeOdoo(partner=_existing_partner())

    assert erp_with(odoo).create_post_invoice(_invoice_data(), use_peppol=True) == (77, False)
    vals = odoo.made("account.move", "create")[0]["vals_list"][0]
    assert (vals["ref"], vals["partner_id"], len(vals["invoice_line_ids"])) == ("I-041126-001", 9, 1)
    assert odoo.made("account.move", "action_post") == [{"ids": [77], "context": {}}]


def _sent_with(odoo):
    return odoo.made("account.move.send.wizard", "create")[0]["vals_list"][0]["sending_methods"]


def test_partner_with_email_gets_peppol_and_email(erp_with):
    odoo = FakeOdoo(email="acme@example.com", peppol="valid")

    assert erp_with(odoo).send_invoice(42, use_peppol=True, use_email=True) == (True, "Invoice sent via peppol and email")
    assert _sent_with(odoo) == ["peppol", "email"]


def test_partner_without_email_gets_peppol_only_and_its_logged(erp_with, caplog):
    import logging
    odoo = FakeOdoo(email=False, peppol="valid")

    with caplog.at_level(logging.INFO):
        sent, message = erp_with(odoo).send_invoice(42, use_peppol=True, use_email=True)

    assert sent is True and _sent_with(odoo) == ["peppol"]
    assert "no email address" in message
    assert any("has no email address" in r.getMessage() for r in caplog.records)


def test_partner_not_on_peppol_gets_nothing_not_even_email(erp_with, caplog):
    import logging
    odoo = FakeOdoo(email="acme@example.com", peppol="not_valid")

    with caplog.at_level(logging.WARNING):
        sent, reason = erp_with(odoo).send_invoice(42, use_peppol=True, use_email=True)

    assert (sent, reason) == (False, "Partner is not on Peppol: manual sending required")
    assert odoo.made("account.move.send.wizard", "create") == []
    assert any("manual sending required" in r.getMessage() for r in caplog.records)


def test_unchecked_partner_starts_its_peppol_check_and_sends_nothing(erp_with):
    odoo = FakeOdoo(email="acme@example.com", peppol="not_verified")

    sent, reason = erp_with(odoo).send_invoice(42, use_peppol=True, use_email=True)

    assert sent is False and "send again later" in reason
    assert odoo.made("res.partner", "button_account_peppol_check_partner_endpoint") == [{"ids": [9], "context": {}}]
    assert odoo.made("account.move.send.wizard", "create") == []


def test_peppol_off_sends_email_only_without_checking_peppol(erp_with):
    """Development setting: Peppol isn't used, nor its registration checked."""
    odoo = FakeOdoo(email="acme@example.com", peppol="not_verified")

    assert erp_with(odoo).send_invoice(42, use_peppol=False, use_email=True) == (True, "Invoice sent via email")
    assert _sent_with(odoo) == ["email"]
    assert odoo.made("res.partner", "button_account_peppol_check_partner_endpoint") == []


def test_peppol_off_and_no_email_sends_nothing(erp_with):
    odoo = FakeOdoo(email=False)

    assert erp_with(odoo).send_invoice(42, use_peppol=False, use_email=True) == (False, "Partner has no email address")
    assert odoo.made("account.move.send.wizard", "create") == []


def test_email_off_sends_peppol_only(erp_with):
    odoo = FakeOdoo(email="acme@example.com", peppol="valid")

    assert erp_with(odoo).send_invoice(42, use_peppol=True, use_email=False) == (True, "Invoice sent via peppol")


# ── Company behind the API key (Test ERP) ────────────────────────────────

def test_get_company_reads_the_key_users_company(erp_with):
    def odoo(model, method, payload):
        return {
            ("res.users", "context_get"): {"uid": 2},
            ("res.users", "read"): [{"company_id": [1, "Shop BV"]}],
            ("res.company", "read"): [{"name": "Shop BV", "vat": "BE0477472701"}],
        }[(model, method)]
    assert erp_with(odoo).get_company() == {"name": "Shop BV", "vat": "BE0477472701"}


def test_same_vat_compares_normalized_vat_only():
    from app.core.erp.erp_service import same_vat
    odoo = {"name": "Shop BV", "vat": "BE0477472701"}
    assert same_vat(odoo, "BE 0477.472.701")
    assert not same_vat(odoo, "BE0123456749")
    assert not same_vat({"name": "Shop BV", "vat": False}, "")  # both empty: nothing to identify by


def test_new_invoice_a_rounding_cent_off_is_posted(erp_with):
    """10.00 incl. 21% is 8.26 + 1.73 = 9.99 in Odoo: rounding, so posted."""
    odoo = FakeOdoo(partner=_existing_partner(), amount_total=24.19)

    assert erp_with(odoo).create_post_invoice(_invoice_data(), use_peppol=True) == (77, False)
    assert odoo.made("account.move", "action_post") == [{"ids": [77], "context": {}}]


def test_new_invoice_with_a_real_total_mismatch_is_deleted_not_posted(erp_with):
    odoo = FakeOdoo(partner=_existing_partner(), amount_total=24.50)

    with pytest.raises(ERPError, match="24.50 doesn't match the POS total 24.20"):
        erp_with(odoo).create_post_invoice(_invoice_data(), use_peppol=True)

    assert odoo.made("account.move", "action_post") == []
    assert odoo.made("account.move", "unlink") == [{"ids": [77]}]


def test_existing_draft_with_a_total_mismatch_is_not_posted(erp_with):
    odoo = FakeOdoo(partner=_existing_partner(), move=_move(state="draft", amount_total=30.0))

    with pytest.raises(ERPError, match="doesn't match"):
        erp_with(odoo).create_post_invoice(_invoice_data(), use_peppol=True)

    assert odoo.made("account.move", "action_post") == []
    assert odoo.made("account.move", "unlink") == [{"ids": [42]}]


def test_credit_note_total_is_compared_unsigned(erp_with):
    """generate_invoice_data sends the POS total unsigned; Odoo's
    amount_total of an out_refund is positive too."""
    data = dict(_invoice_data(), move_type="out_refund")
    odoo = FakeOdoo(partner=_existing_partner(), amount_total=24.2)

    assert erp_with(odoo).create_post_invoice(data, use_peppol=True) == (77, False)


# ── Edited in the POS after a failed send ───────────────────────────────

@pytest.mark.parametrize("sent", [False, True])
def test_posted_invoice_with_another_total_is_refused_and_left_alone(erp_with, sent):
    """Posted at 10.00, send failed, edited to 24.20 in the POS: sending the
    old one would lock the POS on an amount the client never got."""
    odoo = FakeOdoo(partner=_existing_partner(), move=_move(sent=sent, amount_total=10.0))

    with pytest.raises(ERPError, match="at 10.00, the POS has 24.20"):
        erp_with(odoo).create_post_invoice(_invoice_data(), use_peppol=True)

    assert odoo.made("account.move", "unlink") == []
    assert odoo.made("account.move", "create") == []


def test_posted_invoice_a_rounding_cent_off_is_still_resumed(erp_with):
    odoo = FakeOdoo(partner=_existing_partner(), move=_move(amount_total=24.19))

    assert erp_with(odoo).create_post_invoice(_invoice_data(), use_peppol=True) == (42, False)


@pytest.mark.parametrize("move", [None, _move(state="draft")])
def test_nothing_is_posted_while_the_peppol_check_is_pending(erp_with, move):
    """Refused before posting, so the invoice can still be edited in the POS."""
    odoo = FakeOdoo(partner=_existing_partner(), move=move, peppol="not_verified")

    with pytest.raises(ERPError, match="send again later"):
        erp_with(odoo).create_post_invoice(_invoice_data(), use_peppol=True)

    assert odoo.made("account.move", "create") == []
    assert odoo.made("account.move", "action_post") == []


def test_unchecked_partner_found_on_peppol_right_away_is_invoiced(erp_with):
    odoo = FakeOdoo(partner=_existing_partner(), peppol="not_verified", peppol_after_check="valid")

    assert erp_with(odoo).create_post_invoice(_invoice_data(), use_peppol=True) == (77, False)
    assert len(odoo.made("res.partner", "button_account_peppol_check_partner_endpoint")) == 1


@pytest.mark.parametrize("peppol, after_check", [("not_valid", None), ("not_verified", "not_valid")])
def test_partner_not_on_peppol_still_gets_its_invoice_posted(erp_with, peppol, after_check):
    """It's sent by hand from Odoo, so it has to be there."""
    odoo = FakeOdoo(partner=_existing_partner(), peppol=peppol, peppol_after_check=after_check)
    erp = erp_with(odoo)

    assert erp.create_post_invoice(_invoice_data(), use_peppol=True) == (77, False)
    assert erp.send_invoice(77, use_peppol=True, use_email=True) == (
        False, "Partner is not on Peppol: manual sending required")


def test_peppol_off_creates_the_invoice_without_checking_peppol(erp_with):
    odoo = FakeOdoo(partner=_existing_partner(), peppol="not_verified")

    assert erp_with(odoo).create_post_invoice(_invoice_data(), use_peppol=False) == (77, False)
    assert odoo.made("res.partner", "button_account_peppol_check_partner_endpoint") == []
