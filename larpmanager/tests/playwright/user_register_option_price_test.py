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

"""
Test: Registration summary with options named by a number.
Verifies that the updated total adds the option price, not the option name glued to it
(an option "2" costing 40 must add 40, not 240).
"""

from typing import Any

import pytest

from larpmanager.models.association import AssociationConfig
from larpmanager.models.event import Event, EventConfig
from larpmanager.models.form import QuestionStatus, RegistrationOption, RegistrationQuestion
from larpmanager.models.registration import RegistrationTicket
from larpmanager.tests.utils import _wait_lm_ready, expect_normalized, go_to, login_orga

pytestmark = pytest.mark.e2e


def test_user_register_option_price(pw_page: Any) -> None:
    """The summary total of an option named "2" costing 40 adds 40 to the ticket price."""
    page, live_server, _ = pw_page

    event = Event.objects.get(slug="test")
    RegistrationTicket.objects.filter(event=event).update(price=75)
    question = RegistrationQuestion.objects.create(event=event, typ="s", name="Tables", order=50)
    for order, (name, price) in enumerate([("1", 20), ("2", 40)], start=1):
        RegistrationOption.objects.create(event=event, question=question, name=name, price=price, order=order)

    login_orga(page, live_server)
    go_to(page, live_server, "/test/register")
    _wait_lm_ready(page)

    page.locator(f"#id_que_{question.uuid}").get_by_text("2", exact=True).click()
    page.get_by_role("button", name="Continue").click()
    expect_normalized(page, page.locator("#riepilogo"), "115€")


def test_default_and_discount_option(pw_page: Any) -> None:
    """The preselected bed is included, and choosing home reduces the displayed total."""
    page, live_server, _ = pw_page
    event = Event.objects.get(slug="test")
    RegistrationTicket.objects.filter(event=event).update(price=75)
    question = RegistrationQuestion.objects.create(event=event, typ="s", name="Sleeping", order=50)
    RegistrationOption.objects.create(event=event, question=question, name="Bed", default=True, order=1)
    RegistrationOption.objects.create(event=event, question=question, name="Home", price=-20, order=2)

    login_orga(page, live_server)
    go_to(page, live_server, "/test/register")
    _wait_lm_ready(page)
    field = page.locator(f"#id_que_{question.uuid}")
    assert field.get_by_label("Bed").is_checked()
    field.get_by_text("Home", exact=True).click()
    page.get_by_role("button", name="Continue").click()
    expect_normalized(page, page.locator("#riepilogo"), "55€")


@pytest.mark.parametrize("version", [19, 23])
def test_default_when_ticket_restricted_question_becomes_visible(pw_page: Any, version: int) -> None:
    """Defaults appear when a participant chooses a ticket that reveals the question."""
    page, live_server, _ = pw_page
    event = Event.objects.get(slug="test")
    AssociationConfig.objects.update_or_create(
        association=event.association, name="version", defaults={"value": str(version)}
    )
    EventConfig.objects.update_or_create(
        event=event, name="registration_reg_que_tickets", defaults={"value": "True"}
    )
    ticket = RegistrationTicket.objects.filter(event=event).first()
    assert ticket is not None
    other_ticket = RegistrationTicket.objects.create(event=event, name="Other")
    question = RegistrationQuestion.objects.create(
        event=event, typ="s", status=QuestionStatus.LOCKED, name="Sleeping", order=50
    )
    question.tickets.add(ticket)
    bed = RegistrationOption.objects.create(event=event, question=question, name="Bed", default=True, order=1)
    RegistrationOption.objects.create(event=event, question=question, name="Home", order=2)
    multiple = RegistrationQuestion.objects.create(event=event, typ="m", name="Meals", order=51)
    multiple.tickets.add(ticket)
    RegistrationOption.objects.create(event=event, question=multiple, name="Breakfast", default=True, order=1)
    RegistrationOption.objects.create(event=event, question=multiple, name="Dinner", default=True, order=2)

    login_orga(page, live_server)
    go_to(page, live_server, "/test/register")
    _wait_lm_ready(page)
    def select_ticket(selected_ticket: RegistrationTicket) -> None:
        if version < 20:
            page.locator("#id_ticket").select_option(str(selected_ticket.uuid))
        else:
            ticket_input = page.locator(f'input[name="ticket"][value="{selected_ticket.uuid}"]')
            page.locator(f'label[for="{ticket_input.get_attribute("id")}"]').click()

    select_ticket(ticket)
    sleeping = page.locator(f"#id_que_{question.uuid}")
    meals = page.locator(f"#id_que_{multiple.uuid}")
    if version < 20:
        assert sleeping.input_value() == str(bed.uuid)
    else:
        assert sleeping.get_by_label("Bed").is_checked()
    assert meals.get_by_label("Breakfast").is_checked()
    assert meals.get_by_label("Dinner").is_checked()

    meals.get_by_text("Breakfast", exact=True).click()
    assert not meals.get_by_label("Breakfast").is_checked()
    select_ticket(other_ticket)
    select_ticket(ticket)
    if version < 20:
        assert sleeping.input_value() != str(bed.uuid)
    else:
        assert not sleeping.get_by_label("Bed").is_checked()
    assert not meals.get_by_label("Breakfast").is_checked()
    assert not meals.get_by_label("Dinner").is_checked()

    if version >= 20:
        sleeping.get_by_text("Home", exact=True).click()
        with page.expect_response(lambda response: response.request.method == "POST") as response_info:
            page.keyboard.press("Control+s")
        assert response_info.value.ok
        go_to(page, live_server, "/test/register")
        assert page.locator(".auto-save-draft-banner").is_visible()
        assert sleeping.get_by_label("Home").is_checked()
