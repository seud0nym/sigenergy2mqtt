"""The cloud report-email option."""

import pytest
from pydantic import ValidationError

from sigenergy2mqtt.config.models.cloud import CloudConfig


def _config(**kwargs) -> CloudConfig:
    return CloudConfig(username="delegate@example.com", password="secret", region="aus", **kwargs)  # pyright: ignore[reportCallIssue]


def test_reports_go_to_the_username_by_default() -> None:
    assert _config().report_recipient == "delegate@example.com"


def test_report_email_overrides_the_username() -> None:
    config = CloudConfig.model_validate({"username": "delegate@example.com", "password": "secret", "region": "aus", "report-email": " reports@example.com "})
    assert config.report_email == "reports@example.com"
    assert config.report_recipient == "reports@example.com"


@pytest.mark.parametrize("value", ["reports", "a@b@c", "@example.com", "reports@", "re ports@example.com"])
def test_invalid_report_email_is_rejected(value: str) -> None:
    with pytest.raises(ValidationError, match="invalid report email"):
        _config(report_email=value)


def test_report_email_is_read_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    from sigenergy2mqtt.config import const
    from sigenergy2mqtt.config.settings import Settings
    from sigenergy2mqtt.config.sources import EnvSettingsSource

    monkeypatch.setenv(const.SIGENERGY2MQTT_CLOUD_REPORT_EMAIL, "reports@example.com")
    assert EnvSettingsSource(Settings)()["cloud"]["report_email"] == "reports@example.com"
