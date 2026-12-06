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

"""Tests for the warehouse import from EasyVerein and the loans of event items."""

from datetime import date
from typing import Any
from unittest.mock import patch

from django.core.cache import cache

from larpmanager.cache.config import save_single_config
from larpmanager.cache.feature import reset_association_features
from larpmanager.models.base import Feature
from larpmanager.models.miscellanea import (
    EasyvereinLink,
    WarehouseArea,
    WarehouseContainer,
    WarehouseItem,
    WarehouseItemAssignment,
)
from larpmanager.tests.unit.base import BaseTestCase
from larpmanager.utils.services.easyverein import EasyvereinClient, save_easyverein_token
from larpmanager.utils.services.easyverein_inventory import (
    LINK_ITEM,
    LINK_LENDING,
    import_easyverein_inventory,
    request_easyverein_loans,
    return_easyverein_loans,
)


def _object(object_id: int, name: str, box: str, pieces: int = 1) -> dict:
    """Build an EasyVerein inventory object with box and position custom fields."""
    return {
        "id": object_id,
        "name": name,
        "description": f"{name} description",
        "pieces": pieces,
        "picture": "",
        "locationObject": {"name": "Lager"},
        "inventoryObjectGroups": [{"name": "Abteilung A"}],
        "customFields": [
            {"value": box, "selectedOptions": [], "customField": {"id": 11}},
            {"value": "", "selectedOptions": [{"value": "3"}], "customField": {"id": 12}},
            {"value": "", "selectedOptions": [{"value": "B"}], "customField": {"id": 13}},
            {"value": "", "selectedOptions": [{"value": "2"}], "customField": {"id": 14}},
        ],
    }


class TestEasyvereinInventory(BaseTestCase):
    """Test the import of items and boxes, and the loans of the items assigned to an event."""

    def setUp(self) -> None:
        """Enable the inventory option with the custom field identifiers."""
        super().setUp()
        cache.clear()
        self.association = self.get_association()
        for slug in ("easyverein", "warehouse"):
            feature, _created = Feature.objects.get_or_create(slug=slug, defaults={"overall": True})
            self.association.features.add(feature)
        reset_association_features(self.association.id)
        save_easyverein_token(self.association.id, "token")
        for config_name, value in (
            ("easyverein_inventory", "True"),
            ("easyverein_box_field", "11"),
            ("easyverein_row_field", "12"),
            ("easyverein_shelf_field", "13"),
            ("easyverein_board_field", "14"),
        ):
            save_single_config(self.association, config_name, value)
        self.inventory = [_object(1, "Tent", "K12", 2), _object(2, "Lantern", "K12", 5), _object(3, "Sword", "")]
        self.posts: list[tuple[str, dict]] = []
        self.patches: list[tuple[str, dict]] = []
        patchers = [
            patch.object(EasyvereinClient, "get_all", autospec=True, side_effect=lambda *_args: self.inventory),
            patch.object(EasyvereinClient, "post", autospec=True, side_effect=self._post),
            patch.object(EasyvereinClient, "patch", autospec=True, side_effect=self._patch),
            patch.object(EasyvereinClient, "get", autospec=True, return_value={"contactDetails": {"id": 77}}),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

    def _post(self, _client: Any, path: str, payload: dict | None = None) -> dict:
        """Record created loans."""
        self.posts.append((path, payload))
        return {"id": 900 + len(self.posts)}

    def _patch(self, _client: Any, path: str, payload: dict | None = None) -> dict:
        """Record updated loans."""
        self.patches.append((path, payload))
        return {}

    def test_import_items_and_boxes(self) -> None:
        """Boxes become containers with their position, objects become linked items."""
        assert import_easyverein_inventory(self.association.id) == {"imported": 3, "removed": 0}

        box = WarehouseContainer.objects.get(association=self.association, name="K12")
        assert box.position == "Lager / 3 / B / 2"
        assert set(box.items.values_list("name", flat=True)) == {"Tent", "Lantern"}
        assert WarehouseItem.objects.get(name="Sword").container.name == "-"
        tent = WarehouseItem.objects.get(name="Tent")
        assert tent.quantity == 2
        assert list(tent.tags.values_list("name", flat=True)) == ["Abteilung A"]

        # A second import updates the same items
        self.inventory[0]["pieces"] = 4
        import_easyverein_inventory(self.association.id)
        assert WarehouseItem.objects.filter(association=self.association).count() == 3
        tent.refresh_from_db()
        assert tent.quantity == 4

    def test_removed_items(self) -> None:
        """Items gone from EasyVerein are removed, unless assigned to an event."""
        import_easyverein_inventory(self.association.id)
        event = self.get_event()
        area = WarehouseArea.objects.create(name="Tavern", event=event)
        WarehouseItemAssignment.objects.create(
            item=WarehouseItem.objects.get(name="Tent"), area=area, event=event, quantity=1
        )

        self.inventory = [self.inventory[2]]
        assert import_easyverein_inventory(self.association.id) == {"imported": 1, "removed": 1}
        assert set(WarehouseItem.objects.values_list("name", flat=True)) == {"Tent", "Sword"}

    def test_loans(self) -> None:
        """Assigned items are requested once as loans of the organizer, and returned after the event."""
        import_easyverein_inventory(self.association.id)
        run = self.get_run()
        run.start = date(2027, 5, 1)
        run.end = date(2027, 5, 3)
        run.save()
        event = run.event
        area = WarehouseArea.objects.create(name="Tavern", event=event)
        WarehouseItemAssignment.objects.create(
            item=WarehouseItem.objects.get(name="Lantern"), area=area, event=event, quantity=3
        )
        member = self.get_member()
        save_single_config(member, "easyverein_member_id", "1001")

        assert request_easyverein_loans(event, member) == 1
        assert request_easyverein_loans(event, member) == 0
        path, payload = self.posts[0]
        assert path == "lending"
        assert payload["parentInventoryObject"] == 2
        assert payload["borrowAddress"] == 77
        assert payload["quantity"] == 3
        assert payload["state"] == "inquiry"
        assert (payload["borrowingDate"], payload["returnDate"]) == ("2027-05-01", "2027-05-03")

        assert return_easyverein_loans(event) == 1
        assert self.patches == [("lending/901", {"state": "returned"})]
        assert not EasyvereinLink.objects.filter(kind=LINK_LENDING).exists()
        assert EasyvereinLink.objects.filter(kind=LINK_ITEM).count() == 3
