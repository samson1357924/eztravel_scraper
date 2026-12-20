from datetime import date, timedelta
import json
import sys

import pytest

from scripts import image_policy
from scripts.check_versions import CPYTHON, OPENSSL
from scripts.image_policy import check_index, check_runtime, check_upstream, support


def test_support_dates():
    cutoff = date(2026, 11, 1)
    assert support("3.6.5", cutoff - timedelta(days=100)) == 100
    assert support("3.6.5", cutoff - timedelta(days=7)) == 7
    for when in (cutoff, cutoff + timedelta(days=1)):
        with pytest.raises(ValueError, match="EOL"):
            support("3.6.5", when)
    for version in ("5.0.0", "4.1", "4.1.1-beta"):
        with pytest.raises(ValueError):
            support(version, cutoff)


def test_policy_drift():
    line = "Version 4.1 will be supported until 2027-11-23"
    check_upstream(line)
    for page in ("", line + line, line[:-1] + "4"):
        with pytest.raises(ValueError):
            check_upstream(page)


def test_both_native_images_must_match_same_pin():
    today = date(2026, 12, 21)
    data = dict(python=CPYTHON, openssl=OPENSSL, machine="x86_64")
    check_runtime(data, "amd64", today)
    arm = dict(data, machine="aarch64")
    check_runtime(arm, "arm64", today)
    for bad in (data, dict(arm, openssl="4.1.0"), dict(arm, python="3.15.0")):
        with pytest.raises(ValueError):
            check_runtime(bad, "arm64", today)


def test_base_platforms():
    index = {"manifests": [dict(platform=dict(os="linux", architecture=arch))
                           for arch in ("amd64", "arm64", "unknown")]}
    check_index(index)
    index["manifests"][1]["platform"]["os"] = "windows"
    with pytest.raises(ValueError):
        check_index(index)


def test_runtime_probe_uses_isolated_python(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["image_policy.py", "--arch", "amd64", "--image", "local:test"])
    monkeypatch.setattr(image_policy, "support", lambda version, today: 100)

    def run(args, timeout):
        assert args[:-1] == [
            "docker", "run", "--rm", "--pull=never", "--network=none", "--read-only",
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--entrypoint", "python", "local:test", "-I", "-c",
        ]
        assert timeout == 45
        return json.dumps(dict(machine="x86_64", python=CPYTHON, openssl=OPENSSL))

    monkeypatch.setattr(image_policy.subprocess, "check_output", run)
    image_policy.main()
