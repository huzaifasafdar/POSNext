"""Move GSPT supplier balances from the shared Creditors ledger."""
from collections import Counter

import frappe

COMPANY = "GOLDEN SMASHING PRICE TRADING COMPANY"
PARENT = "Accounts Payable - GSPT"
SOURCE = "Creditors - GSPT"


def run(apply=False):
    """Preview by default. Apply on a backed-up site during a maintenance window."""
    parent = frappe.get_doc("Account", PARENT)
    source = frappe.get_doc("Account", SOURCE)
    if not parent.is_group or parent.company != COMPANY or (
        source.is_group or source.company != COMPANY or source.account_type != "Payable"
        or source.parent_account != PARENT or source.account_currency != parent.account_currency
    ):
        frappe.throw("Unexpected GSPT chart of accounts.")

    suppliers = frappe.get_all("Supplier", fields=["name", "supplier_name"])
    accounts = {}
    for supplier in suppliers:
        ledger = supplier.supplier_name.strip() + " - GSPT"
        if ledger in accounts.values() or ledger in (PARENT, SOURCE):
            frappe.throw(f"Supplier ledger name collision: {ledger}")
        accounts[supplier.name] = ledger

    entries = frappe.get_all(
        "GL Entry",
        filters={"company": COMPANY, "account": SOURCE, "is_cancelled": 0},
        fields=["voucher_type", "voucher_no", "party_type", "party"],
    )
    invoices = {}
    for entry in entries:
        if entry.voucher_type != "Purchase Invoice" or entry.party_type != "Supplier":
            frappe.throw(f"Review unsupported posting {entry.voucher_type} {entry.voucher_no}.")
        invoices[entry.voucher_no] = entry.party

    plan = {"suppliers": len(accounts), "creditors_gl_rows": len(entries), "purchase_invoices": len(invoices)}
    if not apply:
        return plan

    try:
        _apply(accounts, invoices, parent.account_currency)
    except Exception:
        frappe.db.rollback()
        raise
    return plan


def _apply(accounts, invoices, currency):
    from erpnext.accounts.doctype.repost_accounting_ledger.repost_accounting_ledger import (
        validate_docs_for_deferred_accounting,
    )
    from erpnext.accounts.general_ledger import make_reverse_gl_entries

    validate_docs_for_deferred_accounting([], list(invoices))
    closed_through = frappe.db.get_value(
        "Period Closing Voucher", {"company": COMPANY, "docstatus": 1},
        "period_end_date", order_by="period_end_date desc",
    )
    documents = []
    for name, supplier in sorted(invoices.items()):
        invoice = frappe.get_doc("Purchase Invoice", name, for_update=True)
        if (
            invoice.docstatus != 1 or invoice.company != COMPANY or invoice.supplier != supplier
            or supplier not in accounts or invoice.credit_to != SOURCE or invoice.is_paid
            or invoice.is_return or invoice.write_off_amount or invoice.advances
            or (closed_through and invoice.posting_date <= closed_through)
        ):
            frappe.throw(f"Review unsupported or closed Purchase Invoice {name}.")
        linked = frappe.db.exists("Payment Ledger Entry", {
            "company": COMPANY, "against_voucher_type": "Purchase Invoice",
            "against_voucher_no": name, "voucher_no": ["!=", name], "delinked": 0,
        })
        if linked:
            frappe.throw(f"Review payment allocations before migrating {name}.")
        documents.append(invoice)

    for supplier, ledger in accounts.items():
        account = frappe.db.get_value(
            "Account", ledger, ["company", "parent_account", "account_type", "account_currency", "is_group"],
            as_dict=True,
        )
        if account and (
            account.company != COMPANY or account.parent_account != PARENT
            or account.account_type != "Payable" or account.account_currency != currency or account.is_group
        ):
            frappe.throw(f"Existing ledger {ledger} does not match the expected supplier account.")
        if not account:
            frappe.get_doc({
                "doctype": "Account", "account_name": ledger.removesuffix(" - GSPT"),
                "company": COMPANY, "parent_account": PARENT, "account_type": "Payable",
                "account_currency": currency, "is_group": 0,
            }).insert()

        party = frappe.get_doc("Supplier", supplier, for_update=True)
        rows = [row for row in party.accounts if row.company == COMPANY]
        if len(rows) > 1 or (rows and rows[0].account not in (None, "", SOURCE, ledger)):
            frappe.throw(f"Review the existing payable account for {supplier}.")
        if not rows:
            party.append("accounts", {"company": COMPANY, "account": ledger})
            party.save()
        elif rows[0].account != ledger:
            rows[0].account = ledger
            party.save()

    frappe.flags.through_repost_accounting_ledger = True
    for invoice in documents:
        target = accounts[invoice.supplier]
        expected = _gl_signature(invoice.name, target)
        previous_outstanding = invoice.outstanding_amount
        make_reverse_gl_entries(voucher_type=invoice.doctype, voucher_no=invoice.name, update_outstanding="No")
        frappe.db.set_value(invoice.doctype, invoice.name, "credit_to", target)
        invoice.reload()
        invoice.make_gl_entries(from_repost=True)
        invoice.reload()
        if _gl_signature(invoice.name) != expected or invoice.outstanding_amount != previous_outstanding:
            frappe.throw(f"Ledger totals or outstanding changed for {invoice.name}; migration rolled back.")
        if not frappe.db.exists("Payment Ledger Entry", {
            "company": COMPANY, "voucher_type": invoice.doctype, "voucher_no": invoice.name,
            "party": invoice.supplier, "account": target, "delinked": 0,
        }):
            frappe.throw(f"Supplier payment ledger was not rebuilt for {invoice.name}.")


def _gl_signature(invoice, replacement=None):
    fields = ["account", "party_type", "party", "debit", "credit",
              "debit_in_account_currency", "credit_in_account_currency", "cost_center", "project"]
    rows = frappe.get_all(
        "GL Entry", filters={"company": COMPANY, "voucher_type": "Purchase Invoice",
                             "voucher_no": invoice, "is_cancelled": 0},
        fields=fields,
    )
    return Counter(
        tuple(replacement if field == "account" and row[field] == SOURCE and replacement else row[field]
              for field in fields)
        for row in rows
    )



def make_creditors_parent(apply=False):
    """Nest GSPT supplier ledgers under Creditors after migrating shared postings."""
    creditors = frappe.get_doc("Account", SOURCE)
    if creditors.company != COMPANY or creditors.parent_account != PARENT:
        frappe.throw("Unexpected Creditors account or parent.")

    legacy_name = "Creditors Legacy - GSPT"
    shared_ledger = legacy_name if creditors.is_group else SOURCE
    active = frappe.db.count("GL Entry", {"account": shared_ledger, "is_cancelled": 0})
    active_payment = frappe.db.count("Payment Ledger Entry", {"account": shared_ledger, "delinked": 0})
    links = frappe.get_all(
        "Party Account", filters={"parenttype": "Supplier", "company": COMPANY}, pluck="account",
    )
    candidates = frappe.get_all(
        "Account", filters={"name": ["in", sorted(set(filter(None, links)))],
                            "company": COMPANY, "account_type": "Payable", "is_group": 0,
                            "parent_account": PARENT}, pluck="name",
    )
    ledgers = sorted(set(candidates) - {SOURCE, legacy_name})
    result = {"ledgers_to_move": len(ledgers), "shared_active_gl": active,
              "shared_active_payment_ledger": active_payment}
    if not apply:
        return result
    if active or active_payment or shared_ledger in links:
        frappe.throw("Finish migrating the shared Creditors postings and supplier links before moving ledgers.")
    try:
        if not creditors.is_group:
            # Keep the old ledger and its audit trail, including any cancelled rows.
            if frappe.db.exists("Account", legacy_name):
                frappe.throw(f"Review existing account {legacy_name} before renaming Creditors.")
            from erpnext.accounts.doctype.account.account import update_account_number

            if update_account_number(SOURCE, "Creditors Legacy") != legacy_name:
                frappe.throw("Could not rename the original Creditors ledger.")
            frappe.get_doc({
                "doctype": "Account", "account_name": "Creditors", "company": COMPANY,
                "parent_account": PARENT, "account_currency": creditors.account_currency, "is_group": 1,
            }).insert()
        for name in ledgers:
            account = frappe.get_doc("Account", name)
            account.parent_account = SOURCE
            account.save()
        if any(frappe.db.get_value("Account", name, "parent_account") != SOURCE for name in ledgers):
            frappe.throw("Supplier account parent verification failed.")
    except Exception:
        frappe.db.rollback()
        raise
    return result
