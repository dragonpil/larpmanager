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
Test: Warehouse imported from EasyVerein.
Verifies the import of the inventory, the read-only fields of imported items,
and the loans of the items assigned to an event.
"""

from typing import Any
from unittest.mock import patch

import pytest
from playwright.sync_api import expect

from larpmanager.cache.config import save_single_config
from larpmanager.models.association import Association
from larpmanager.models.event import Event
from larpmanager.models.member import Member
from larpmanager.models.miscellanea import WarehouseArea, WarehouseItem, WarehouseItemAssignment
from larpmanager.tests.unit.test_easyverein_inventory import _object
from larpmanager.tests.utils import expect_normalized, go_to, login_orga
from larpmanager.utils.services.easyverein import EasyvereinClient, save_easyverein_token

pytestmark = pytest.mark.e2e


def test_exe_easyverein_inventory(pw_page: Any) -> None:
    page, live_server, _ = pw_page

    login_orga(page, live_server)
    go_to(page, live_server, "/manage/features/warehouse/on")
    go_to(page, live_server, "/manage/features/easyverein/on")

    association = Association.objects.get()
    save_easyverein_token(association.id, "token")
    for config_name, value in (("easyverein_inventory", "True"), ("easyverein_box_field", "11")):
        save_single_config(association, config_name, value)
    save_single_config(Member.objects.get(user__email="orga@test.it"), "easyverein_member_id", "1001")

    with (
        patch.object(EasyvereinClient, "get_all", autospec=True, return_value=[_object(1, "Lantern", "K12", 5)]),
        patch.object(EasyvereinClient, "get", autospec=True, return_value={"contactDetails": {"id": 77}}),
        patch.object(EasyvereinClient, "post", autospec=True, return_value={"id": 901}) as mock_post,
        patch.object(EasyvereinClient, "patch", autospec=True, return_value={}) as mock_patch,
    ):
        go_to(page, live_server, "/manage/warehouse/items/")
        page.locator("#easyverein_import").click()
        expect_normalized(page, page.locator("body"), "Items imported from EasyVerein: 1")
        expect(page.locator("#one")).to_contain_text("Lantern")

        # Imported fields are read-only
        item = WarehouseItem.objects.get(name="Lantern")
        go_to(page, live_server, f"/manage/warehouse/items/{item.uuid}/edit/")
        expect(page.locator("#id_name")).to_be_disabled()

        event = Event.objects.get(slug="test")
        area = WarehouseArea.objects.create(name="Tavern", event=event)
        WarehouseItemAssignment.objects.create(item=item, area=area, event=event, quantity=2)

        go_to(page, live_server, "/test/manage/warehouse/items/")
        page.locator("#easyverein_lend").click()
        expect_normalized(page, page.locator("body"), "Loans requested in EasyVerein: 1")
        assert mock_post.call_args.args[1] == "lending"

        page.locator("#easyverein_return").click()
        expect_normalized(page, page.locator("body"), "Loans returned in EasyVerein: 1")
        mock_patch.assert_called_once()
