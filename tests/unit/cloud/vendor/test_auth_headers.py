"""Request headers sent with authenticated cloud requests, as sent by the mySigen web app."""

import time
import uuid

from sigenergy2mqtt.cloud.vendor.solidfox.sigenergy_cloud import MYSIGEN_APP_VERSION
from sigenergy2mqtt.cloud.vendor.solidfox.sigenergy_cloud.auth import OAuthSession, TokenBundle


def _session() -> OAuthSession:
    session = OAuthSession("aus")
    session._tokens = TokenBundle("access", "refresh", time.time() + 3600)  # type: ignore[reportPrivateUsage]
    return session


def test_headers_identify_the_app_version_and_region() -> None:
    headers = _session().headers

    assert headers["Sg-App-Version"] == headers["Sg-V"] == MYSIGEN_APP_VERSION
    assert headers["Client-Server"] == "aus"
    assert headers["Authorization"] == "Bearer access"


def test_sg_session_is_fixed_for_a_session_and_differs_between_sessions() -> None:
    session = _session()
    first, second = session.headers, session.headers

    assert first["Sg-Session"] == second["Sg-Session"]
    assert uuid.UUID(first["Sg-Session"]).version == 4
    assert first["Sg-Log-Id"] != second["Sg-Log-Id"]  # one per request
    assert _session().headers["Sg-Session"] != first["Sg-Session"]
