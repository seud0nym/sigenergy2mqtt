import asyncio
import logging
import socket

import pytest
import pytest_asyncio

from sigenergy2mqtt.modbus.client import ModbusClient
from tests.utils.modbus_test_server import CustomMqttHandler, run_async_server


# Mock mqtt.Client
class MockMqttClient:
    def __init__(self):
        self._user_data = CustomMqttHandler(asyncio.get_running_loop())

    def user_data_get(self):
        return self._user_data

    def subscribe(self, topic):
        return (0, 1)


def get_free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def mock_modbus_server():
    # Start the server in a way that we can connect to it
    mqtt_client = MockMqttClient()

    # Use a dynamic port to avoid conflicts
    test_port = get_free_port()
    server_task = asyncio.create_task(run_async_server(mqtt_client, modbus_client=None, use_simplified_topics=False, host="127.0.0.1", port=test_port, log_level=logging.DEBUG))

    # Give server time to start
    from tests.utils.modbus_test_server import wait_for_server_start

    if not await wait_for_server_start("127.0.0.1", test_port):
        if server_task.done():
            try:
                server_task.result()
            except Exception as e:
                raise RuntimeError(f"Mock Modbus server crashed: {e}") from e
        raise RuntimeError("Mock Modbus server failed to start (timeout)")

    yield test_port

    server_task.cancel()
    try:
        await server_task
    except asyncio.CancelledError:
        pass
    # Basic cleanup wait
    await asyncio.sleep(0.1)


@pytest.mark.asyncio(loop_scope="module")
async def test_modbus_read(mock_modbus_server):
    """Test reading from the mock Modbus server using the application ModbusClient."""
    port = mock_modbus_server
    client = ModbusClient("127.0.0.1", port=port)
    await client.connect()
    assert client.connected

    # Read OutputType (Address 31004)
    # The mock server populates this with value 2 in CustomDataBlock.add_sensor
    # sensors/base.py defines OutputType with address 31004.

    # Sigenergy ModbusClient signature:
    # read_input_registers(self, address, count: int = 1, device_id: int = 1, ...)

    rr = await client.read_input_registers(31004, count=1, device_id=1)
    assert rr is not None

    # Check if we got a valid response
    assert not rr.isError()
    assert rr.registers[0] == 2

    client.close()


@pytest.mark.asyncio(loop_scope="module")
@pytest.mark.parametrize("device_id", [247, 1, 99], ids=["plant", "inverter", "unknown"])
async def test_server_identity(mock_modbus_server, device_id):
    """Every simulated device (including the catch-all) reports the identity of the test server."""
    client = ModbusClient("127.0.0.1", port=mock_modbus_server)
    try:
        assert await client.connect()
        rr = await client.read_device_information(device_id=device_id)
        assert not rr.isError()
        assert rr.information[0] == b"seud0nym"
        assert rr.information[1] == b"sigenergy2mqtt"
    finally:
        client.close()
