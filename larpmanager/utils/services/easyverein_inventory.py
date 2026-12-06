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

"""Warehouse inventory imported from EasyVerein, and loans of the items assigned to events.

EasyVerein inventory objects become warehouse items; their box (a custom field)
becomes the warehouse container, positioned by location, row, shelf and shelf
board. Items assigned to an event are requested as loans in EasyVerein, and
returned after the event.
"""

from __future__ import annotations

import logging
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from django.core.files.base import ContentFile
from django.db import transaction

from larpmanager.cache.config import get_association_config
from larpmanager.models.miscellanea import (
    EasyvereinLink,
    WarehouseContainer,
    WarehouseItem,
    WarehouseItemAssignment,
    WarehouseTag,
)
from larpmanager.utils.services.easyverein import EasyvereinClient, EasyvereinError, is_easyverein_active
from larpmanager.utils.services.easyverein_invoice import get_easyverein_contact_id

if TYPE_CHECKING:
    from larpmanager.models.event import Event
    from larpmanager.models.member import Member

logger = logging.getLogger(__name__)

LINK_ITEM = "item"
LINK_CONTAINER = "container"
LINK_LENDING = "lending"

PICTURE_MAX_SIZE = 5 * 1024 * 1024
PICTURE_TIMEOUT = 20
NO_BOX = "-"

INVENTORY_QUERY = (
    "{id,name,description,pieces,picture,locationObject{name},inventoryObjectGroups{name},"
    "customFields{value,selectedOptions{value},customField{id}}}"
)

# Custom field configs giving the box and the position inside the location
POSITION_FIELDS = ("easyverein_row_field", "easyverein_shelf_field", "easyverein_board_field")


def is_easyverein_inventory(association_id: int) -> bool:
    """Return whether the warehouse of the organization is imported from EasyVerein."""
    return is_easyverein_active(association_id) and bool(get_association_config(association_id, "easyverein_inventory"))


def get_links(association_id: int, kind: str) -> dict[str, int]:
    """Return the links of a kind, as EasyVerein id to object id."""
    return dict(
        EasyvereinLink.objects.filter(association_id=association_id, kind=kind).values_list(
            "easyverein_id", "object_id"
        )
    )


def get_linked_object_ids(association_id: int, kind: str) -> set[int]:
    """Return the ids of the objects of a kind linked to EasyVerein."""
    return set(
        EasyvereinLink.objects.filter(association_id=association_id, kind=kind).values_list("object_id", flat=True)
    )


def _custom_field_values(data: dict) -> dict[str, str]:
    """Return the custom field values of an inventory object, by custom field id."""
    values = {}
    for entry in data.get("customFields") or []:
        if not isinstance(entry, dict):
            continue
        field = entry.get("customField")
        field_id = str(field.get("id") if isinstance(field, dict) else field or "")
        options = [
            str(option.get("value") if isinstance(option, dict) else option)
            for option in entry.get("selectedOptions") or []
        ]
        value = str(entry.get("value") or "").strip() or ", ".join(option for option in options if option)
        if field_id and value:
            values[field_id] = value
    return values


def _names(value: Any) -> list[str]:
    """Return the names of a nested object or list of objects."""
    if isinstance(value, dict):
        value = [value]
    if not isinstance(value, list):
        return []
    return [str(entry["name"]).strip() for entry in value if isinstance(entry, dict) and entry.get("name")]


def _box_and_position(association_id: int, data: dict) -> tuple[str, str]:
    """Return the box and the position (location, row, shelf, shelf board) of an inventory object."""
    custom = _custom_field_values(data)
    box = custom.get(str(get_association_config(association_id, "easyverein_box_field")), "") or NO_BOX
    parts = _names(data.get("locationObject"))[:1]
    parts += [custom.get(str(get_association_config(association_id, name)), "") for name in POSITION_FIELDS]
    return box[:100], " / ".join(part for part in parts if part)[:100]


def _download_picture(client: EasyvereinClient, url: str) -> ContentFile | None:
    """Download an inventory picture from EasyVerein, with the API token."""
    if not url:
        return None
    if url.startswith("/"):
        base = urlparse(client.base_url)
        url = f"{base.scheme}://{base.netloc}{url}"
    try:
        absolute = client._url(url)  # noqa: SLF001  # refuses hosts other than the configured API
    except EasyvereinError:
        return None
    try:
        response = client.session.get(
            absolute, headers={"Authorization": f"Bearer {client.token}"}, timeout=PICTURE_TIMEOUT, stream=True
        )
        response.raise_for_status()
        if not response.headers.get("Content-Type", "").startswith("image/"):
            return None
        content = response.raw.read(PICTURE_MAX_SIZE + 1, decode_content=True)
    except Exception:  # noqa: BLE001  # a missing picture must never stop the import
        logger.warning("Cannot download EasyVerein picture %s", url)
        return None
    if len(content) > PICTURE_MAX_SIZE:
        return None
    return ContentFile(content, name=PurePosixPath(urlparse(absolute).path).name or "item.jpg")


def _get_container(association_id: int, box: str, position: str, containers: dict[str, int]) -> WarehouseContainer:
    """Return the container of a box, creating it and keeping its position updated."""
    container = WarehouseContainer.objects.filter(pk=containers.get(box), association_id=association_id).first()
    if not container:
        container = WarehouseContainer.objects.create(association_id=association_id, name=box, position=position)
        EasyvereinLink.objects.create(
            association_id=association_id, kind=LINK_CONTAINER, object_id=container.id, easyverein_id=box
        )
        containers[box] = container.id
    elif position and container.position != position:
        container.position = position
        container.save()
    return container


def _get_tags(association_id: int, names: list[str], tags: dict[str, WarehouseTag]) -> list[WarehouseTag]:
    """Return the warehouse tags of the inventory groups, creating the missing ones."""
    result = []
    for name in names:
        if name not in tags:
            tags[name], _created = WarehouseTag.objects.get_or_create(association_id=association_id, name=name[:100])
        result.append(tags[name])
    return result


def import_easyverein_inventory(association_id: int) -> dict[str, int]:
    """Import the EasyVerein inventory into the warehouse of the organization.

    Linked items are updated; items no longer in EasyVerein are removed unless
    assigned to an event.

    Returns:
        Number of imported and removed items.

    """
    client = EasyvereinClient(association_id)
    results = client.get_all("inventory-object", {"deleted": "false", "query": INVENTORY_QUERY})

    items = get_links(association_id, LINK_ITEM)
    containers = get_links(association_id, LINK_CONTAINER)
    tags = {tag.name: tag for tag in WarehouseTag.objects.filter(association_id=association_id)}
    seen = set()

    for data in results:
        easyverein_id = str(data.get("id") or "")
        if not easyverein_id:
            continue
        seen.add(easyverein_id)
        box, position = _box_and_position(association_id, data)
        with transaction.atomic():
            container = _get_container(association_id, box, position, containers)
            item = WarehouseItem.objects.filter(pk=items.get(easyverein_id), association_id=association_id).first()
            if not item:
                item = WarehouseItem(association_id=association_id)
            item.name = str(data.get("name") or easyverein_id)[:100]
            item.description = str(data.get("description") or "")[:1000]
            item.quantity = data.get("pieces")
            item.container = container
            if not item.photo:
                picture = _download_picture(client, str(data.get("picture") or ""))
                if picture:
                    item.photo.save(picture.name, picture, save=False)
            item.save()
            item.tags.set(_get_tags(association_id, _names(data.get("inventoryObjectGroups")), tags))
            if easyverein_id not in items:
                EasyvereinLink.objects.create(
                    association_id=association_id, kind=LINK_ITEM, object_id=item.id, easyverein_id=easyverein_id
                )
                items[easyverein_id] = item.id

    removed = 0
    for easyverein_id in set(items) - seen:
        item_id = items[easyverein_id]
        if WarehouseItemAssignment.objects.filter(item_id=item_id).exists():
            continue
        WarehouseItem.objects.filter(pk=item_id).delete()
        EasyvereinLink.objects.filter(association_id=association_id, kind=LINK_ITEM, object_id=item_id).delete()
        removed += 1

    return {"imported": len(seen), "removed": removed}


def sync_easyverein_inventories() -> None:
    """Import the EasyVerein inventory of every organization with the option active."""
    from larpmanager.models.association import Association  # noqa: PLC0415  # avoid loading at import time

    for association_id in Association.objects.values_list("id", flat=True):
        if not is_easyverein_inventory(association_id):
            continue
        try:
            import_easyverein_inventory(association_id)
        except EasyvereinError:
            logger.exception("EasyVerein inventory import failed for association %s", association_id)


def _event_dates(event: Event) -> tuple[str, str]:
    """Return the start and end dates of the first session of an event."""
    run = event.runs.order_by("start").first()
    start = run.start.isoformat() if run and run.start else ""
    end = run.end.isoformat() if run and run.end else start
    return start, end


def request_easyverein_loans(event: Event, member: Member) -> int:
    """Request in EasyVerein the loans of the items assigned to an event, borrowed by the member.

    Returns:
        Number of loans requested.

    """
    association_id = event.association_id
    client = EasyvereinClient(association_id)
    items = {object_id: easyverein_id for easyverein_id, object_id in get_links(association_id, LINK_ITEM).items()}
    requested = get_linked_object_ids(association_id, LINK_LENDING)
    assignments = WarehouseItemAssignment.objects.filter(event=event, item_id__in=items).exclude(id__in=requested)
    if not assignments:
        return 0

    contact_id = get_easyverein_contact_id(client, member)
    start, end = _event_dates(event)
    created = 0
    for assignment in assignments:
        lending = client.post(
            "lending",
            {
                "parentInventoryObject": int(items[assignment.item_id]),
                "borrowAddress": contact_id,
                "borrowingDate": start,
                "returnDate": end,
                "quantity": assignment.quantity or 1,
                "state": "inquiry",
            },
        )
        EasyvereinLink.objects.create(
            association_id=association_id,
            kind=LINK_LENDING,
            object_id=assignment.id,
            easyverein_id=str(lending["id"]),
        )
        created += 1
    return created


def return_easyverein_loans(event: Event) -> int:
    """Mark as returned in EasyVerein the loans of the items assigned to an event.

    Returns:
        Number of loans returned.

    """
    association_id = event.association_id
    client = EasyvereinClient(association_id)
    assignment_ids = WarehouseItemAssignment.objects.filter(event=event).values_list("id", flat=True)
    links = EasyvereinLink.objects.filter(
        association_id=association_id, kind=LINK_LENDING, object_id__in=assignment_ids
    )
    returned = 0
    for link in links:
        client.patch(f"lending/{link.easyverein_id}", {"state": "returned"})
        link.delete()
        returned += 1
    return returned
