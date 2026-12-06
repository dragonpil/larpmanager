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

"""Sessions published as events in the EasyVerein department calendar.

Visible and concluded sessions with dates are created or updated in the
configured calendar; cancelled sessions are marked as cancelled; hidden or
deleted sessions are removed.
"""

from __future__ import annotations

import logging
from functools import partial

from django.db import transaction
from django.urls import reverse

from larpmanager.cache.basic import get_event_basic_cache
from larpmanager.cache.config import get_association_config
from larpmanager.models.event import DevelopStatus, Event, Run
from larpmanager.models.miscellanea import EasyvereinLink
from larpmanager.utils.core.headers import get_association_url
from larpmanager.utils.larpmanager.tasks import background_auto
from larpmanager.utils.services.easyverein import EasyvereinClient, EasyvereinError, is_easyverein_active

logger = logging.getLogger(__name__)

LINK_RUN = "run"
PUBLISHED_STATUSES = (DevelopStatus.SHOW, DevelopStatus.DONE, DevelopStatus.CANC)


def is_easyverein_calendar(association_id: int) -> bool:
    """Return whether the sessions of the organization are published in an EasyVerein calendar."""
    return is_easyverein_active(association_id) and bool(
        get_association_config(association_id, "easyverein_calendar_id")
    )


def _calendar_payload(run: Run, association_id: int) -> dict:
    """Build the EasyVerein calendar event of a session."""
    event_url = get_association_url(reverse("event", kwargs={"event_slug": run.get_slug()}).lstrip("/"), association_id)
    end = run.end or run.start
    return {
        "name": str(run)[:500],
        "description": event_url,
        "start": f"{run.start.isoformat()}T00:00:00",
        "end": f"{end.isoformat()}T23:59:59",
        "allDay": True,
        "calendar": int(get_association_config(association_id, "easyverein_calendar_id")),
        "isPublic": bool(get_association_config(association_id, "easyverein_calendar_public")),
        "canceled": run.development == DevelopStatus.CANC,
    }


@background_auto(queue="easyverein", skip_duplicates=True)
def sync_run_calendar(run_id: int) -> None:
    """Create, update or remove the EasyVerein calendar event of a session."""
    run = Run.all_objects.select_related("event").filter(pk=run_id).first()
    if not run:
        return
    association_id = run.event.association_id
    if not is_easyverein_calendar(association_id):
        return

    link = EasyvereinLink.objects.filter(association_id=association_id, kind=LINK_RUN, object_id=run.id).first()
    published = not run.deleted and not run.event.deleted and run.start and run.development in PUBLISHED_STATUSES

    try:
        client = EasyvereinClient(association_id)
        if not published:
            if link:
                client.delete(f"event/{link.easyverein_id}")
                link.delete()
            return
        payload = _calendar_payload(run, association_id)
        if link:
            client.patch(f"event/{link.easyverein_id}", payload)
        else:
            created = client.post("event", payload)
            EasyvereinLink.objects.create(
                association_id=association_id, kind=LINK_RUN, object_id=run.id, easyverein_id=str(created["id"])
            )
    except EasyvereinError:
        logger.exception("EasyVerein calendar sync failed for session %s", run_id)


def queue_run_calendar(run: Run) -> None:
    """Schedule the EasyVerein calendar sync of a session once the transaction is committed."""
    association_id = get_event_basic_cache(run.event_id)["association_id"]
    if not is_easyverein_calendar(association_id):
        return
    run_id = run.id
    transaction.on_commit(lambda: sync_run_calendar(run_id))


def queue_event_calendar(event: Event) -> None:
    """Schedule the EasyVerein calendar sync of all the sessions of an event."""
    if not is_easyverein_calendar(event.association_id):
        return
    run_ids = list(Run.all_objects.filter(event_id=event.id).values_list("id", flat=True))
    for run_id in run_ids:
        transaction.on_commit(partial(sync_run_calendar, run_id))
