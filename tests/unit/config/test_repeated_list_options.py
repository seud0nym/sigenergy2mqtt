"""Options that accept multiple values may be repeated on the command line."""

import os
from unittest.mock import patch

import pytest

from sigenergy2mqtt.config import _promote_cli_to_env, cli, const
from sigenergy2mqtt.config.coerce import _int_list

LIST_OPTIONS = [
    ("--modbus-inverter-device-id", const.SIGENERGY2MQTT_MODBUS_INVERTER_DEVICE_ID),
    ("--modbus-accharger-device-id", const.SIGENERGY2MQTT_MODBUS_ACCHARGER_DEVICE_ID),
    ("--modbus-dccharger-device-id", const.SIGENERGY2MQTT_MODBUS_DCCHARGER_DEVICE_ID),
    ("--influxdb-include", const.SIGENERGY2MQTT_INFLUX_INCLUDE),
    ("--influxdb-exclude", const.SIGENERGY2MQTT_INFLUX_EXCLUDE),
    ("--diagnostics-allowed-ips", const.SIGENERGY2MQTT_DIAGNOSTICS_ALLOWED_IPS),
]


@pytest.mark.parametrize("env", [{}, {"set": "9"}], ids=["no-env", "env-default"])
@pytest.mark.parametrize("option,variable", LIST_OPTIONS)
@pytest.mark.parametrize(
    "template",
    [["{o}=1", "{o}=2"], ["{o}", "1", "{o}", "2"], ["{o}", "1", "2"], ["{o}=1,2"]],
    ids=["repeated-equals", "repeated-space", "single-space", "single-comma"],
)
def test_all_values_are_kept_and_override_env(template, option, variable, env):
    with patch.dict(os.environ):
        os.environ.pop(variable, None)
        if env:
            os.environ[variable] = env["set"]
        _promote_cli_to_env(cli.parse_args([a.format(o=option) for a in template]))
        assert _int_list(os.environ[variable]) == [1, 2]


@pytest.mark.parametrize("option,variable", LIST_OPTIONS)
def test_env_value_is_kept_when_option_not_specified(option, variable):
    with patch.dict(os.environ, {variable: "3,4"}):
        _promote_cli_to_env(cli.parse_args([]))
        assert os.environ[variable] == "3,4"
