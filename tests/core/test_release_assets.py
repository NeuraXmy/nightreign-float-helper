"""Publishing must attach the original program ZIP with its inventory."""

import hashlib
import json
import zipfile

import pytest
from scripts.validate_release_assets import validate_assets


@pytest.fixture
def assets(tmp_path):
    runtime = tmp_path / "nightreign-overlay-helper-v1.0.1-windows-x64.zip"
    with zipfile.ZipFile(runtime, "w") as archive:
        files = {}
        for name in (
            "nightreign-overlay-helper.exe",
            "bin/NightreignP2PHelper.exe",
            "LICENSE",
            "SOURCE.md",
            "licenses/source-manifest.json",
        ):
            archive.writestr("nightreign-overlay-helper/" + name, b"runtime file")
            files[name] = hashlib.sha256(b"runtime file").hexdigest()
        archive.writestr(
            "nightreign-overlay-helper/runtime-files.json", json.dumps(dict(tag="v1.0.1", files=files))
        )
    return tmp_path, runtime


def test_original_runtime_is_publishable(assets):
    directory, _ = assets
    validate_assets(directory, "v1.0.1")


@pytest.mark.parametrize("issue", ["extracted", "missing", "source"])
def test_only_original_runtime_can_enter_patch_generation(assets, issue):
    directory, runtime = assets
    if issue == "source":
        (directory / "v1.0.1-sources.zip").touch()
    elif issue == "extracted":
        (directory / "nightreign-overlay-helper").mkdir()
    else:
        runtime.unlink()
    with pytest.raises(ValueError, match="Expected release ZIPs"):
        validate_assets(directory, "v1.0.1")
