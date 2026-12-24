"""The two fixed local Docker profiles still refuse every device request.

``docker-gpu-v1`` is a separate profile (``gpu_profile``). Adding it must not let a GPU into
``local_docker_engine`` or ``ordinary_docker_execution``: a container that reports any
``DeviceRequests`` there is refused as before.
"""

from __future__ import annotations

import pytest
from test_local_docker_fixture import security_value, volume_engine
from test_ordinary_docker_execution import setup  # noqa: F401 - fixture

from tessera_worker.capability_effects import BackendBlocked
from tessera_worker.gpu_profile import device_request
from tessera_worker.ordinary_docker_execution import DockerExecutionError

REQUESTS = {
    "one-gpu": [device_request(("GPU-a",))],
    "all-gpus": [
        {
            "Driver": "",
            "Count": -1,
            "DeviceIDs": None,
            "Capabilities": [["gpu"]],
            "Options": {},
        }
    ],
    "other-driver": [{"Driver": "cdi", "DeviceIDs": ["vendor.example/device=0"]}],
}


@pytest.mark.parametrize("name", REQUESTS)
def test_local_docker_engine_verify_security_refuses_device_requests(name):
    engine, value = volume_engine(), security_value()
    engine.verify_security(value)  # accepted without one
    value["HostConfig"]["DeviceRequests"] = REQUESTS[name]
    with pytest.raises(BackendBlocked, match="security settings unknown"):
        engine.verify_security(value)


@pytest.mark.parametrize("name", REQUESTS)
def test_ordinary_docker_inspect_refuses_device_requests(setup, name):  # noqa: F811
    adapter = setup.adapter()
    adapter.submit(setup.envelope)
    package = adapter._package(setup.envelope)
    assert adapter._inspect(package)["Id"] == "c" * 64  # accepted without one
    setup.transport.inspect_mutation = lambda item: item["HostConfig"].update(
        DeviceRequests=REQUESTS[name]
    )
    with pytest.raises(DockerExecutionError, match="unexpected Docker mount/device"):
        adapter._inspect(package)
    assert adapter.observe(setup.envelope).state == "unknown"
