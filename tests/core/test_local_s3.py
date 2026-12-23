"""The S3 server of `compose.yaml` and the settings that go with it."""

import os
from pathlib import Path
from uuid import uuid4

import pytest
import yaml
from pyarrow.fs import S3FileSystem

from pitstore.policies import config_file

ROOT = Path(__file__).parents[2]
SERVER = yaml.safe_load((ROOT / "compose.yaml").read_text())["services"]["s3"]
SETTINGS = yaml.safe_load(config_file("s3.yaml").read_text())


def test_the_settings_lead_to_the_server() -> None:
    assert SETTINGS == {"endpoint": "http://127.0.0.1:8333", "region": "us-east-1"}
    # Only this computer may reach it, because its credentials are public.
    assert SERVER["ports"] == ["127.0.0.1:${PITSTORE_S3_PORT:-8333}:8333"]


def test_the_image_can_not_change_unnoticed() -> None:
    _, digest = SERVER["image"].split("@sha256:")
    assert len(digest) == 64


@pytest.mark.skipif("PITSTORE_TEST_S3" not in os.environ, reason="needs the local S3 server")
def test_an_object_comes_back_and_a_wrong_key_does_not_open_it() -> None:
    settings = yaml.safe_load(Path(os.environ["PITSTORE_TEST_S3"]).read_text())
    place = {"endpoint_override": settings["endpoint"], "region": settings["region"]}
    # Without keys, PyArrow takes them from the environment, as a store does.
    server = S3FileSystem(**place)
    name, content = f"pitstore/test-{uuid4()}", os.urandom(1000)
    with server.open_output_stream(name) as file:
        file.write(content)
    try:
        assert server.open_input_stream(name).read() == content
        with pytest.raises(OSError, match="ACCESS_DENIED"):
            S3FileSystem(access_key="wrong", secret_key="wrong", **place).open_input_stream(name)
    finally:
        server.delete_file(name)
