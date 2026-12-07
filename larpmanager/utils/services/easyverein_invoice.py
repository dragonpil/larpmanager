# LarpManager - https://larpmanager.com
# Copyright (C) 2025 Scanagatta Mauro
#
# This file is part of LarpManager and is dual-licensed:
#
# 1. Under the terms of the GNU Affero General Public License (AGPL) version 3,
#    as published by the Free Software Foundation. You may use, modify, and
#    distribute this file under those terms.
#
# 2. Under a commercial license, allowing use in closed-source or proprietary
#    environments without the obligations of the AGPL.
#
# If you have obtained this file under the AGPL, and you make it available over
# a network, you must also make the complete source code available under the same license.
#
# For more information or to purchase a commercial license, contact:
# commercial@larpmanager.com
#
# SPDX-License-Identifier: AGPL-3.0-or-later OR Proprietary

"""Registration invoices in EasyVerein, and payments reconciled there.

Each registration gets an EasyVerein invoice with one item per ticket, donation,
option, discount and surcharge. When the registration changes, the invoice is
cancelled and a new one is issued. EasyVerein is the only source of payments:
the amounts it reconciles on the invoices are booked as registration payments.

The invoices of a registration are tracked as a JSON member config
``easyverein_invoice_<registration uuid>``.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
from decimal import Decimal, InvalidOperation
from io import BytesIO
from typing import Any
from urllib.parse import urlparse

import qrcode
import requests
from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone, translation
from django.utils.html import escape, format_html, linebreaks
from django.utils.safestring import mark_safe
from django.utils.translation import gettext as _

from larpmanager.cache.basic import get_run_basic_cache
from larpmanager.cache.config import (
    get_association_config,
    get_member_config,
    reset_element_configs,
    save_single_config,
)
from larpmanager.models.accounting import AccountingItemDiscount, AccountingItemPayment, PaymentChoices
from larpmanager.models.association import AssociationConfig
from larpmanager.models.form import BaseQuestionType, RegistrationChoice
from larpmanager.models.member import Member, MemberConfig
from larpmanager.models.registration import Registration
from larpmanager.templatetags.show_tags import _sanitize_html
from larpmanager.utils.larpmanager.tasks import background_auto
from larpmanager.utils.services.easyverein import EasyvereinClient, EasyvereinError, is_easyverein_active
from larpmanager.utils.services.easyverein_member import country_name

logger = logging.getLogger(__name__)

INVOICE_CONFIG_PREFIX = "easyverein_invoice_"
SEQUENCE_CONFIG_PREFIX = "easyverein_invoice_sequence_"
INVOICE_QUERY = "{id,invNumber,totalPrice,paymentDifference}"
BILLING_ACCOUNT_CACHE_SECONDS = 24 * 60 * 60
EPC_QR_PLACEHOLDER = "{epc_qr}"
# EasyVerein is a German service: invoice texts do not depend on who triggers them
INVOICE_LANGUAGE = "de"
BANK_ACCOUNT_PLACEHOLDERS = ("{iban}", "{bic}", "{account_holder}")
# Formatting of the rich text editor kept in the payment instructions (alignment, table layout)
PAYMENT_INFO_EXTRA_ATTRS = {
    "*": {"style"},
    "table": {"border", "cellpadding", "cellspacing", "width"},
    "td": {"align", "valign", "width"},
    "th": {"align", "valign", "width"},
}
INVOICE_PDF_MAX_SIZE = 10 * 1024 * 1024
INVOICE_PDF_TIMEOUT = 30


def is_easyverein_invoicing(association_id: int) -> bool:
    """Return whether registration invoices are issued in EasyVerein for the organization."""
    return is_easyverein_active(association_id) and bool(get_association_config(association_id, "easyverein_invoices"))


def _decimal(value: Any) -> Decimal:
    """Convert a value to Decimal, defaulting to zero."""
    try:
        return Decimal(str(value or 0))
    except InvalidOperation:
        return Decimal(0)


def next_invoice_number(association_id: int, prefix: str) -> str:
    """Return the next invoice number of the organization: prefix, year and a yearly running number."""
    year = timezone.localdate().year
    with transaction.atomic():
        config, _created = AssociationConfig.objects.select_for_update().get_or_create(
            association_id=association_id,
            name=f"{SEQUENCE_CONFIG_PREFIX}{year}",
            deleted=None,
            defaults={"value": "0"},
        )
        sequence = int(_decimal(config.value)) + 1
        config.value = str(sequence)
        config.save()
    reset_element_configs(association_id, "association")
    return f"{prefix}{year}-{sequence}"


def _config_name(registration: Registration) -> str:
    """Return the member config name tracking the invoices of a registration."""
    return f"{INVOICE_CONFIG_PREFIX}{registration.uuid}"


def get_invoice_state(registration: Registration) -> dict:
    """Return the tracked EasyVerein invoices of a registration."""
    raw = get_member_config(registration.member_id, _config_name(registration))
    try:
        state = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        state = {}
    state.setdefault("invoices", [])
    return state


def _save_invoice_state(registration: Registration, state: dict) -> None:
    """Store the tracked EasyVerein invoices of a registration."""
    member = Member.objects.get(pk=registration.member_id)
    save_single_config(member, _config_name(registration), json.dumps(state))


def _current_invoice(state: dict) -> dict | None:
    """Return the current (not cancelled) invoice of a tracked state."""
    for invoice in reversed(state["invoices"]):
        if not invoice.get("cancelled"):
            return invoice
    return None


def get_current_invoice(registration: Registration) -> dict | None:
    """Return the current (not cancelled) EasyVerein invoice of a registration."""
    return _current_invoice(get_invoice_state(registration))


def build_invoice_items(
    registration: Registration, association_id: int, language: str = INVOICE_LANGUAGE
) -> list[dict]:
    """Build the invoice items of a registration; their total matches the registration fee.

    Each item has a "key" naming its source (ticket, option, discount...): changes are
    detected on keys and amounts, never on the titles, which are translated. The key
    is removed and the billing account added when sending, as it needs an API lookup.
    """
    with translation.override(language):
        return _build_invoice_items(registration, association_id)


def _build_invoice_items(registration: Registration, association_id: int) -> list[dict]:
    """Build the invoice items of a registration in the active language."""
    # VAT rates of the VAT feature: one for the ticket, one for the registration options
    ticket_tax = float(_decimal(get_association_config(association_id, "vat_ticket")))
    options_tax = float(_decimal(get_association_config(association_id, "vat_options")))
    defaults: dict[str, Any] = {"taxRate": ticket_tax, "gross": True}
    sphere = get_association_config(association_id, "easyverein_sphere")
    if sphere:
        defaults["sphere"] = int(sphere)

    event_name = str(registration.run)
    items = []

    if registration.ticket and registration.ticket.price:
        items.append(
            {
                "key": f"ticket:{registration.ticket.uuid}",
                "title": f"{event_name}: {registration.ticket.name}"[:300],
                "quantity": 1 + (registration.additionals or 0),
                "unitPrice": float(registration.ticket.price),
            }
        )

    if registration.pay_what:
        items.append(
            {
                "key": "pay_what",
                "title": _("Voluntary donation"),
                "quantity": 1,
                "unitPrice": float(registration.pay_what),
            }
        )

    choices = RegistrationChoice.objects.filter(
        registration=registration,
        question__typ__in=[BaseQuestionType.SINGLE, BaseQuestionType.MULTIPLE],
        option__price__gt=0,
    ).select_related("question", "option")
    items.extend(
        {
            "key": f"option:{choice.option.uuid}",
            "taxRate": options_tax,
            "title": f"{choice.question.name}: {choice.option.name}"[:300],
            "quantity": 1,
            "unitPrice": float(choice.option.price),
        }
        for choice in choices.order_by("question__order", "option__order")
    )

    if not registration.redeem_code:
        discounts = AccountingItemDiscount.objects.filter(registration=registration).select_related("disc")
        items.extend(
            {
                "key": f"discount:{item.disc_id}",
                "title": (_("Discount") + f": {item.disc.name}")[:300],
                "quantity": 1,
                "unitPrice": -float(item.disc.value),
            }
            for item in discounts
        )

    if registration.surcharge:
        items.append(
            {"key": "surcharge", "title": _("Surcharge"), "quantity": 1, "unitPrice": float(registration.surcharge)}
        )

    return [{**defaults, **item} for item in items]


def get_billing_account_id(client: EasyvereinClient, account_number: str) -> int | None:
    """Return the EasyVerein id of a billing account given its number (cached for a day)."""
    if not account_number:
        return None
    cache_key = f"easyverein_billing_account_{client.association_id}_{account_number}"
    account_id = cache.get(cache_key)
    if account_id:
        return account_id
    results = client.get_all(
        "billing-account",
        {"number__gte": account_number, "number__lte": account_number, "query": "{id,number}"},
    )
    account_id = next((data["id"] for data in results if str(data.get("number")) == account_number), None)
    if not account_id:
        msg = f"EasyVerein billing account {account_number} not found"
        raise EasyvereinError(msg)
    cache.set(cache_key, account_id, BILLING_ACCOUNT_CACHE_SECONDS)
    return account_id


def get_bank_account_id(client: EasyvereinClient, value: str) -> int | None:
    """Return the EasyVerein id of a bank account given its id, IBAN, name or short name (cached for a day)."""
    value = (value or "").strip()
    if not value:
        return None
    if value.isdigit():
        return int(value)
    cache_key = f"easyverein_bank_account_{client.association_id}_{value}"
    account_id = cache.get(cache_key)
    if account_id:
        return account_id
    iban = re.sub(r"\s+", "", value).upper()
    for data in client.get_all("bank-account", {"query": "{id,IBAN,name,short}"}):
        if re.sub(r"\s+", "", data.get("IBAN") or "").upper() == iban or value in (data.get("name"), data.get("short")):
            account_id = data["id"]
            break
    if not account_id:
        msg = f"EasyVerein bank account {value} not found"
        raise EasyvereinError(msg)
    cache.set(cache_key, account_id, BILLING_ACCOUNT_CACHE_SECONDS)
    return account_id


def _items_total(items: list[dict]) -> Decimal:
    """Return the gross total of invoice items."""
    return sum((_decimal(item["unitPrice"]) * item["quantity"] for item in items), Decimal(0))


def _items_hash(items: list[dict]) -> str:
    """Return a stable hash of invoice items."""
    return hashlib.sha256(json.dumps(items, sort_keys=True).encode()).hexdigest()


def _strip_keys(items: list[dict]) -> list[dict]:
    """Return the items as sent to EasyVerein, without their source key."""
    return [{name: value for name, value in item.items() if name != "key"} for item in items]


def _items_fingerprint(items: list[dict], member_id: int) -> str:
    """Return the fingerprint of an invoice: who is invoiced, for which items and amounts.

    Only a change of these issues a new invoice; titles (translated) and accounting
    settings (tax rate, billing account...) do not.
    """
    if not items:
        return _items_hash([])
    data = [{name: item.get(name) for name in ("key", "quantity", "unitPrice")} for item in items]
    return _items_hash([*data, {"member": member_id}])


def _matches_legacy_hash(registration: Registration, association_id: int, stored_hash: str | None) -> bool:
    """Return whether an invoice issued before the fingerprint matches the registration.

    Those invoices stored a hash including the titles, built in the language active
    when they were issued: the default one for the background task.
    """
    if registration.deleted or registration.cancellation_date:
        return False
    account_number = str(get_association_config(association_id, "easyverein_billing_account") or "").strip()
    for language in dict.fromkeys([settings.LANGUAGE_CODE, translation.get_language(), INVOICE_LANGUAGE]):
        if not language:
            continue
        items = _strip_keys(build_invoice_items(registration, association_id, language))
        if items and _items_hash([*items, {"billingAccount": account_number}]) == stored_hash:
            return True
    return False


def _is_current(current: dict | None, fingerprint: str, registration: Registration, association_id: int) -> bool:
    """Return whether the current invoice matches the expected items."""
    if not current:
        return False
    if "fingerprint" in current:
        return current["fingerprint"] == fingerprint
    return _matches_legacy_hash(registration, association_id, current.get("hash"))


@translation.override(INVOICE_LANGUAGE)
def _invoice_payload(
    registration: Registration, contact_id: int, number: str, items: list[dict], bank_account_id: int | None
) -> dict:
    """Build the create-invoice payload of a registration invoice."""
    today = timezone.localdate().isoformat()
    payload = {
        "invNumber": number,
        "relatedAddress": contact_id,
        "description": _("Registration to %(event)s") % {"event": registration.run},
        "totalPrice": float(_items_total(items)),
        "gross": True,
        "kind": "revenue",
        "isDraft": False,
        "isTemplate": False,
        "isRequest": False,
        "paymentInformation": "account",
        "date": today,
        "dateItHappend": today,
        "invoiceItems": items,
    }
    if bank_account_id:
        payload["bankAccount"] = bank_account_id
    return payload


def get_easyverein_contact_id(client: EasyvereinClient, member: Member) -> int:
    """Return the EasyVerein contact of a member, creating one for external guests.

    Linked members use the contact of their EasyVerein membership; guests are
    matched by email, or created from their profile.
    """
    stored = get_member_config(member.id, "easyverein_contact_id")
    if stored:
        return int(stored)

    contact_id = None
    easyverein_member_id = get_member_config(member.id, "easyverein_member_id")
    if easyverein_member_id:
        data = client.get(f"member/{easyverein_member_id}", {"query": "{contactDetails{id}}"}) or {}
        contact_id = (data.get("contactDetails") or {}).get("id")

    if not contact_id and member.email:
        found = client.get("contact-details", {"primaryEmail": member.email, "query": "{id}", "limit": 1}) or {}
        results = found.get("results", []) if isinstance(found, dict) else found
        if results:
            contact_id = results[0]["id"]

    if not contact_id:
        payload = _contact_payload(member)
        contact_id = client.post("contact-details", payload)["id"]
        # Contacts created here belong to guests: they are kept updated from the profile
        save_single_config(member, "easyverein_contact_owned", "True")
        save_single_config(member, "easyverein_contact_hash", _payload_hash(payload))

    save_single_config(member, "easyverein_contact_id", str(contact_id))
    return int(contact_id)


def _payload_hash(payload: dict) -> str:
    """Return a stable fingerprint of a contact payload."""
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def update_guest_contact(client: EasyvereinClient, member: Member) -> bool:
    """Push the profile of a guest to the EasyVerein contact created for them, when it changed (before invoicing).

    Only contacts created by LarpManager are updated: contacts of EasyVerein members,
    or found by email, are never modified.

    Returns:
        Whether the contact was updated.

    """
    contact_id = get_member_config(member.id, "easyverein_contact_id")
    if not contact_id or not get_member_config(member.id, "easyverein_contact_owned"):
        return False
    if get_member_config(member.id, "easyverein_member_id"):
        return False
    payload = _contact_payload(member)
    payload_hash = _payload_hash(payload)
    if get_member_config(member.id, "easyverein_contact_hash") == payload_hash:
        return False
    client.patch(f"contact-details/{contact_id}", payload)
    save_single_config(member, "easyverein_contact_hash", payload_hash)
    return True


def _contact_payload(member: Member) -> dict:
    """Build the EasyVerein contact of an external guest from the profile."""
    payload = {
        "firstName": member.name or member.email,
        "familyName": member.surname or "-",
        "primaryEmail": member.email,
        "privateEmail": member.email,
        "_isCompany": False,
    }
    if member.phone_contact:
        payload["mobilePhone"] = str(member.phone_contact)
    if member.birth_date:
        payload["dateOfBirth"] = member.birth_date.isoformat()
    parts = (member.residence_address or "").split("|")
    if len(parts) == 6:  # noqa: PLR2004  # country|province|city|zip|street|number
        payload.update(
            {
                "country": country_name(parts[0]),
                "city": parts[2],
                "zip": parts[3],
                "street": f"{parts[4]} {parts[5]}".strip(),
            }
        )
    return payload


@translation.override(INVOICE_LANGUAGE)
def _cancel_invoice(client: EasyvereinClient, invoice: dict, contact_id: int, registration: Registration) -> None:
    """Issue a cancellation invoice of an EasyVerein invoice, freezing its reconciled amount.

    As in EasyVerein, the cancellation has kind "cancel" and repeats the items of
    the cancelled invoice with their positive amounts. EasyVerein only links a
    cancellation to the cancelled invoice (which then shows no open amount) when
    a draft is finalized, and fixes the open amount of the cancellation itself
    when it is created. So the cancellation is created as a draft with no amount,
    gets its items, and is finalized together with the link and its amount: like
    the cancellations made in EasyVerein, both then show no open amount. An
    invoice deleted or already cancelled in EasyVerein is not cancelled again.
    Both are then excluded from booking, as nothing is left to reconcile on them.
    """
    found = client.get_all("invoice", {"id__in": str(invoice["id"]), "query": "{id,cancelInvoice,receiver}"})
    if not found or found[0].get("cancelInvoice"):
        invoice["cancelled"] = True
        return

    _refresh_paid(client, [invoice])
    today = timezone.localdate().isoformat()
    draft = client.post(
        "invoice",
        {
            "invNumber": f"{invoice['number']}-S",
            "relatedAddress": contact_id,
            "cancellationDescription": _("Registration to %(event)s changed or cancelled")
            % {"event": registration.run},
            "totalPrice": 0,
            "gross": True,
            "kind": "cancel",
            "isDraft": True,
            "paymentInformation": "nothing",
            "date": today,
            "dateItHappend": today,
        },
    )
    for item in invoice.get("items", []):
        client.post("invoice-item", {**item, "relatedInvoice": draft["id"]})
    client.patch(
        f"invoice/{draft['id']}", {"isDraft": False, "canceledInvoice": invoice["id"], "totalPrice": invoice["total"]}
    )
    invoice["cancelled"] = True
    _exclude_from_booking(client, [invoice["id"], draft["id"]], found[0].get("receiver") or str(registration.member))


def _exclude_from_booking(client: EasyvereinClient, invoice_ids: list[int], receiver: str) -> None:
    """Exclude invoices from booking, as EasyVerein does: with a booking of no amount linked to them."""
    try:
        client.post(
            "booking",
            {
                "amount": "0.00",
                "relatedInvoice": invoice_ids,
                "receiver": receiver[:500],
                "date": timezone.now().isoformat(timespec="seconds"),
            },
        )
    except EasyvereinError:
        logger.warning("Cannot exclude the EasyVerein invoices %s from booking", invoice_ids)


def _expected_items(registration: Registration, association_id: int) -> tuple[list[dict], str]:
    """Return the items the invoice of a registration should have, and their fingerprint."""
    active = not registration.deleted and not registration.cancellation_date
    items = build_invoice_items(registration, association_id) if active else []
    return items, _items_fingerprint(items, registration.member_id)


@background_auto(queue="easyverein", skip_duplicates=True)
def sync_registration_invoice(registration_id: int) -> None:
    """Bring the EasyVerein invoice of a registration in line with its current fee."""
    registration = (
        Registration.all_objects.select_related("ticket", "run", "run__event").filter(pk=registration_id).first()
    )
    if not registration:
        return
    association_id = get_run_basic_cache(registration.run_id)["association_id"]
    if not is_easyverein_invoicing(association_id):
        return

    state = get_invoice_state(registration)
    current = _current_invoice(state)
    items, fingerprint = _expected_items(registration, association_id)
    account_number = str(get_association_config(association_id, "easyverein_billing_account") or "").strip()
    if _is_current(current, fingerprint, registration, association_id):
        if current.get("fingerprint") != fingerprint:
            # Invoice issued before the fingerprint: keep it, recording its fingerprint
            current["fingerprint"] = fingerprint
            current.pop("hash", None)
            _save_invoice_state(registration, state)
        return
    if not current and (not items or _items_total(items) <= 0):
        return

    try:
        client = EasyvereinClient(association_id)
        member = Member.objects.get(pk=registration.member_id)
        contact_id = get_easyverein_contact_id(client, member)
        update_guest_contact(client, member)
        if current:
            _cancel_invoice(client, current, contact_id, registration)
        if items and _items_total(items) > 0:
            items = _strip_keys(items)
            account_id = get_billing_account_id(client, account_number)
            if account_id:
                items = [{**item, "billingAccount": account_id} for item in items]
            bank_account_id = get_bank_account_id(
                client, str(get_association_config(association_id, "easyverein_bank_account") or "")
            )
            prefix = get_association_config(association_id, "easyverein_invoice_prefix")
            # Reserve the number first, so a failed request retries with it and leaves no gap
            number = state.get("pending_number") or next_invoice_number(association_id, prefix)
            state["pending_number"] = number
            created = client.post(
                "invoice/create-invoice", _invoice_payload(registration, contact_id, number, items, bank_account_id)
            )
            state["invoices"].append(
                {
                    "id": created["id"],
                    "number": created.get("invNumber") or number,
                    "total": float(_items_total(items)),
                    "fingerprint": fingerprint,
                    "items": items,
                    "paid": 0,
                }
            )
            state.pop("pending_number", None)
    except EasyvereinError:
        logger.exception("EasyVerein invoice sync failed for registration %s", registration_id)
    finally:
        state["association_id"] = association_id
        _save_invoice_state(registration, state)


def queue_registration_invoice(registration: Registration) -> None:
    """Schedule the EasyVerein invoice sync of a registration once the transaction is committed."""
    association_id = get_run_basic_cache(registration.run_id)["association_id"]
    if not is_easyverein_invoicing(association_id):
        return
    registration_id = registration.id
    transaction.on_commit(lambda: sync_registration_invoice(registration_id))


def _refresh_paid(client: EasyvereinClient, invoices: list[dict]) -> None:
    """Update the amount reconciled in EasyVerein on not cancelled invoices (``easyverein_paid``)."""
    open_invoices = {str(invoice["id"]): invoice for invoice in invoices if not invoice.get("cancelled")}
    if not open_invoices:
        return
    results = client.get_all("invoice", {"id__in": ",".join(open_invoices), "query": INVOICE_QUERY})
    for data in results:
        invoice = open_invoices.get(str(data.get("id")))
        if invoice is None:
            continue
        total = _decimal(data.get("totalPrice"))
        difference = _decimal(data.get("paymentDifference"))
        invoice["easyverein_paid"] = float(max(Decimal(0), total - difference))


def _book_payments(registration: Registration, state: dict) -> bool:
    """Book as registration payments the amounts newly reconciled in EasyVerein; return whether any was booked."""
    booked = False
    for invoice in state["invoices"]:
        delta = _decimal(invoice.get("easyverein_paid", invoice.get("paid", 0))) - _decimal(invoice.get("paid", 0))
        if delta <= 0:
            continue
        AccountingItemPayment.objects.create(
            member_id=registration.member_id,
            registration=registration,
            value=delta,
            pay=PaymentChoices.MONEY,
            info=f"EasyVerein {invoice['number']}"[:150],
            association_id=state["association_id"],
        )
        invoice["paid"] = float(_decimal(invoice.get("paid", 0)) + delta)
        booked = True
    return booked


def sync_easyverein_payments() -> int:
    """Book the payments reconciled in EasyVerein on all the tracked registration invoices.

    Returns:
        Number of registrations with new payments.

    """
    configs = MemberConfig.objects.filter(name__startswith=INVOICE_CONFIG_PREFIX).values_list("name", flat=True)
    registrations = Registration.objects.filter(
        uuid__in=[name.removeprefix(INVOICE_CONFIG_PREFIX) for name in configs]
    ).select_related("run")

    by_association: dict[int, list[Registration]] = {}
    for registration in registrations:
        association_id = get_run_basic_cache(registration.run_id)["association_id"]
        by_association.setdefault(association_id, []).append(registration)

    updated = 0
    for association_id, association_registrations in by_association.items():
        if not is_easyverein_invoicing(association_id):
            continue
        try:
            client = EasyvereinClient(association_id)
        except EasyvereinError:
            logger.exception("EasyVerein client of association %s not usable", association_id)
            continue
        for registration in association_registrations:
            if _sync_registration_payments(client, registration, association_id):
                updated += 1
    return updated


def _sync_registration_payments(client: EasyvereinClient, registration: Registration, association_id: int) -> bool:
    """Book the payments reconciled in EasyVerein on the invoices of a registration; return whether any was booked."""
    state = get_invoice_state(registration)
    if not state["invoices"]:
        return False
    state.setdefault("association_id", association_id)
    try:
        _refresh_paid(client, state["invoices"])
    except EasyvereinError:
        logger.exception("EasyVerein payment sync failed for registration %s", registration.id)
        return False
    booked = _book_payments(registration, state)
    _save_invoice_state(registration, state)
    return booked


def refresh_registration_payments(registration: Registration) -> bool:
    """Book right away the payments reconciled in EasyVerein on a registration (e.g. on its payment page)."""
    association_id = get_run_basic_cache(registration.run_id)["association_id"]
    if not is_easyverein_invoicing(association_id):
        return False
    try:
        client = EasyvereinClient(association_id)
    except EasyvereinError:
        return False
    return _sync_registration_payments(client, registration, association_id)


def sync_member_missing_invoices(member_id: int) -> int:
    """Issue the EasyVerein invoices missing on the active paid registrations of a member."""
    scheduled = 0
    registrations = Registration.objects.filter(member_id=member_id, cancellation_date__isnull=True, tot_iscr__gt=0)
    for registration in registrations.select_related("run"):
        association_id = get_run_basic_cache(registration.run_id)["association_id"]
        if is_easyverein_invoicing(association_id) and get_current_invoice(registration) is None:
            sync_registration_invoice(registration.id)
            scheduled += 1
    return scheduled


def sync_missing_invoices() -> int:
    """Issue the EasyVerein invoices missing on active paid registrations (e.g. after an API failure).

    Returns:
        Number of registrations scheduled.

    """
    scheduled = 0
    association_ids = (
        Registration.objects.filter(cancellation_date__isnull=True, tot_iscr__gt=0)
        .values_list("run__event__association_id", flat=True)
        .distinct()
    )
    for association_id in association_ids:
        if not is_easyverein_invoicing(association_id):
            continue
        registrations = Registration.objects.filter(
            run__event__association_id=association_id, cancellation_date__isnull=True, tot_iscr__gt=0
        )
        for registration in registrations:
            if get_current_invoice(registration) is None:
                sync_registration_invoice(registration.id)
                scheduled += 1
    return scheduled


def get_invoice_display(registration: Registration) -> dict | None:
    """Return the data shown to the participant about the current EasyVerein invoice.

    Right after a registration is saved its invoice is still being issued in the
    background: until then the invoice is shown as pending, not the previous one.
    """
    association_id = get_run_basic_cache(registration.run_id)["association_id"]
    if not is_easyverein_invoicing(association_id):
        return None
    current = get_current_invoice(registration)
    items, fingerprint = _expected_items(registration, association_id)
    pending = not _is_current(current, fingerprint, registration, association_id)
    if pending and (not items or _items_total(items) <= 0):
        return None
    open_amount = max(Decimal(0), _decimal(registration.tot_iscr) - _decimal(registration.tot_payed))
    if pending:
        return {
            "pending": True,
            "number": "",
            "items": [],
            "total": _items_total(items),
            "open": open_amount,
            "payment_info": "",
        }
    payment_info = get_association_config(association_id, "easyverein_payment_info") or ""
    return {
        "pending": False,
        "number": current["number"],
        "items": [
            {
                "title": item["title"],
                "quantity": item["quantity"],
                "price": _decimal(item["unitPrice"]),
                "total": _decimal(item["unitPrice"]) * item["quantity"],
            }
            for item in current.get("items", [])
        ],
        "total": _decimal(current["total"]),
        "open": open_amount,
        "payment_info": _render_payment_info(payment_info, association_id, current["number"], open_amount),
    }


def _render_payment_info(text: str, association_id: int, number: str, amount: Decimal) -> str:
    """Render the formatted payment instructions, filling in the placeholders.

    {number} is the invoice number, {amount} the amount to pay, {iban}, {bic} and
    {account_holder} the configured bank account and {epc_qr} the EPC QR code
    (GiroCode) that banking apps scan to fill in the transfer.
    """
    if not text:
        return ""
    if not re.search(r"<[a-zA-Z/][^>]*>", text):
        # Plain text from before the rich text editor: keep its line breaks
        text = linebreaks(escape(text))
    html = _sanitize_html(text, PAYMENT_INFO_EXTRA_ATTRS)
    values = {"{number}": number, "{amount}": f"{amount:.2f}"}
    if any(key in html for key in BANK_ACCOUNT_PLACEHOLDERS) or EPC_QR_PLACEHOLDER in html:
        details = get_configured_bank_account(association_id)
        values.update(
            {
                "{iban}": _format_iban(details.get("IBAN") or ""),
                "{bic}": details.get("BIC") or "",
                "{account_holder}": details.get("accountHolder") or details.get("name") or "",
            }
        )
        if EPC_QR_PLACEHOLDER in html:
            html = html.replace(EPC_QR_PLACEHOLDER, epc_qr_image(details, number, amount))
    for key, value in values.items():
        html = html.replace(key, str(escape(value)))
    return mark_safe(html)  # noqa: S308  # user html sanitized above, values escaped, image built here


def _format_iban(iban: str) -> str:
    """Format an IBAN in groups of four characters."""
    compact = re.sub(r"\s+", "", iban).upper()
    return " ".join(compact[i : i + 4] for i in range(0, len(compact), 4))


def get_configured_bank_account(association_id: int) -> dict:
    """Return IBAN, BIC and holder of the bank account configured for the invoices, or {}."""
    try:
        client = EasyvereinClient(association_id)
        account_id = get_bank_account_id(
            client, str(get_association_config(association_id, "easyverein_bank_account") or "")
        )
        return get_bank_account_details(client, account_id) if account_id else {}
    except EasyvereinError:
        logger.warning("Cannot load the EasyVerein bank account of association %s", association_id)
        return {}


def get_bank_account_details(client: EasyvereinClient, account_id: int) -> dict:
    """Return IBAN, BIC and holder of an EasyVerein bank account (cached for a day)."""
    cache_key = f"easyverein_bank_account_details_{client.association_id}_{account_id}"
    details = cache.get(cache_key)
    if details is None:
        details = client.get(f"bank-account/{account_id}", {"query": "{IBAN,BIC,accountHolder,name}"}) or {}
        cache.set(cache_key, details, BILLING_ACCOUNT_CACHE_SECONDS)
    return details


def epc_qr_payload(holder: str, iban: str, bic: str, amount: Decimal, reference: str) -> str:
    """Build the EPC069-12 payload (GiroCode) of a SEPA credit transfer."""
    lines = [
        "BCD",
        "002",
        "1",
        "SCT",
        re.sub(r"\s+", "", bic or "").upper(),
        (holder or "")[:70],
        re.sub(r"\s+", "", iban or "").upper(),
        f"EUR{amount:.2f}" if amount > 0 else "",
        "",
        "",
        reference[:140],
    ]
    return "\n".join(lines)


def epc_qr_image(details: dict, number: str, amount: Decimal) -> str:
    """Return an <img> with the EPC QR code to pay an invoice, or "" if the bank account is unknown."""
    if not details.get("IBAN"):
        return ""
    holder = details.get("accountHolder") or details.get("name") or ""
    payload = epc_qr_payload(holder, details["IBAN"], details.get("BIC") or "", amount, number)
    image = qrcode.make(payload, error_correction=qrcode.constants.ERROR_CORRECT_M, box_size=6, border=2)
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    data = base64.b64encode(buffer.getvalue()).decode()
    return format_html('<img class="epc-qr" src="data:image/png;base64,{}" alt="EPC QR code" />', data)


def get_invoice_pdf(registration: Registration) -> tuple[str, bytes] | None:
    """Return file name and content of the PDF of the current EasyVerein invoice of a registration.

    EasyVerein serves the PDF only with an API token, so it is downloaded here and
    passed on to the participant. None if there is no invoice or no PDF yet.
    """
    display = get_invoice_display(registration)
    current = get_current_invoice(registration)
    if not display or display["pending"] or not current:
        return None
    association_id = get_run_basic_cache(registration.run_id)["association_id"]
    try:
        client = EasyvereinClient(association_id)
        data = client.get(f"invoice/{current['id']}", {"query": "{path}"}) or {}
        url = data.get("path") or ""
        parsed = urlparse(url)
        if parsed.scheme != "https" or parsed.netloc != urlparse(client.base_url).netloc:
            return None
        response = client.session.get(
            url, headers={"Authorization": f"Bearer {client.token}"}, timeout=INVOICE_PDF_TIMEOUT, stream=True
        )
        response.raise_for_status()
        if not response.headers.get("Content-Type", "").startswith("application/pdf"):
            return None
        content = response.raw.read(INVOICE_PDF_MAX_SIZE + 1, decode_content=True)
    except (EasyvereinError, requests.RequestException):
        logger.exception("Cannot download the EasyVerein invoice of registration %s", registration.id)
        return None
    if len(content) > INVOICE_PDF_MAX_SIZE:
        return None
    return f"{current['number']}.pdf", content
