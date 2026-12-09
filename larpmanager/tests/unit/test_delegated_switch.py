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

"""Tests for switching to a delegated account."""

from django.contrib.auth.models import User
from django.test import override_settings

from larpmanager.cache.feature import reset_association_features
from larpmanager.models.base import Feature
from larpmanager.tests.unit.base import BaseTestCase

PRODUCTION_BACKENDS = [
    "axes.backends.AxesStandaloneBackend",
    "larpmanager.utils.auth.backend.EmailOrUsernameModelBackend",
    "allauth.account.auth_backends.AuthenticationBackend",
]


@override_settings(AUTHENTICATION_BACKENDS=PRODUCTION_BACKENDS)
class TestDelegatedSwitch(BaseTestCase):
    """Switching to a delegated account keeps a valid session with the production backends."""

    def test_switch_to_delegated(self) -> None:
        """After switching, the next request is made as the delegated member."""
        association = self.get_association()
        feature, _created = Feature.objects.get_or_create(slug="delegated_members", defaults={"overall": True})
        association.features.add(feature)
        reset_association_features(association.id)

        parent = self.get_member()
        child = User.objects.create_user(username="child", email="child@example.com", password="x").member
        child.parent = parent
        child.save()

        self.client.force_login(parent.user, backend="larpmanager.utils.auth.backend.EmailOrUsernameModelBackend")
        session = self.client.session
        session["debug_slug"] = association.slug
        session.save()
        response = self.client.post("/delegated/", {"account": str(child.uuid)})
        assert response.status_code == 302, [t.name for t in response.templates][:3]

        response = self.client.get("/delegated/")
        assert response.wsgi_request.user == child.user
