"""The cloud report-email option."""

import pytest
from pydantic import ValidationError

from sigenergy2mqtt.config.models.cloud import CloudConfig


def _config(**kwargs) -> CloudConfig:
    return CloudConfig(username="delegate@example.com", password="secret", region="aus", **kwargs)  # pyright: ignore[reportCallIssue]


def test_report_email_is_unset_by_default() -> None:
    assert _config().report_email == ""


def test_report_email_overrides_the_username() -> None:
    config = CloudConfig.model_validate({"username": "delegate@example.com", "password": "secret", "region": "aus", "report-email": " reports@example.com "})
    assert config.report_email == "reports@example.com"


@pytest.mark.parametrize("value", ["reports", "a@b@c", "@example.com", "reports@", "re ports@example.com"])
def test_invalid_report_email_is_rejected(value: str) -> None:
    with pytest.raises(ValidationError, match="invalid report email"):
        _config(report_email=value)


def test_report_email_is_read_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    from sigenergy2mqtt.config import const
    from sigenergy2mqtt.config.settings import Settings
    from sigenergy2mqtt.config.sources import EnvSettingsSource

    monkeypatch.setenv(const.SIGENERGY2MQTT_CLOUD_REPORT_EMAIL, "reports@example.com")
    assert EnvSettingsSource(Settings)()["cloud"]["report-email"] == "reports@example.com"


def test_environment_overrides_an_empty_report_email_in_the_yaml_file(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    from sigenergy2mqtt.config import const
    from sigenergy2mqtt.config.settings import Settings

    config_file = tmp_path / "sigenergy2mqtt.yaml"
    config_file.write_text('cloud:\n  username: delegate@example.com\n  password: secret\n  region: aus\n  report-email: ""\n')
    monkeypatch.setenv(const.SIGENERGY2MQTT_CONFIG, str(config_file))
    monkeypatch.setenv(const.SIGENERGY2MQTT_MODBUS_HOST, "127.0.0.1")
    monkeypatch.setenv(const.SIGENERGY2MQTT_CLOUD_REPORT_EMAIL, "reports@example.com")

    assert Settings().cloud.report_email == "reports@example.com"
