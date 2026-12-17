import pytest

from backend.cli import legacy_spec


def test_legacy_never_executes(tmp_path):
    marker = tmp_path / "executed"
    config = tmp_path / "config.py"
    config.write_text(
        "FROM_CITY = 'TPE'\nTO_CITY = 'NRT'\nSTART_DATE = '2027-01-01'\nEND_DATE = '2027-01-02'\n"
        + f"open({str(marker)!r}, 'w').write('bad')\n"
    )
    assert legacy_spec(config).origin == "TPE"
    assert not marker.exists()


def test_legacy_invalid_literal_rejected(tmp_path):
    config = tmp_path / "config.py"
    config.write_text("FROM_CITY = dangerous()\n")
    with pytest.raises(ValueError):
        legacy_spec(config)


def test_legacy_template_target_units(tmp_path):
    config = tmp_path / "config.py"
    config.write_text(
        "FROM_CITY='TPE'\nTO_CITY='NRT'\nSTART_DATE='2027-01-01'\nEND_DATE='2027-01-02'\nTARGET_PRICE=4000\n"
    )
    assert legacy_spec(config).target_price_minor == 400000


def test_cli_error_does_not_echo_secret(tmp_path, capsys):
    from backend.cli import main

    config = tmp_path / "bad.json"
    config.write_text('{"name": "secret-token"}')
    assert main(["--data-dir", str(tmp_path), "add", "--json", str(config)]) == 1
    assert "secret-token" not in capsys.readouterr().err


def test_cli_channels_masks_and_queues(tmp_path, capsys):
    import json
    from backend.channels import Channels
    from backend.cli import main

    tmp_path.chmod(0o700)
    channels = Channels(tmp_path)
    channels.update(
        "telegram",
        True,
        {"TELEGRAM_BOT_TOKEN": "secret-token", "TELEGRAM_CHAT_ID": "12345"},
    )
    assert main(["--data-dir", str(tmp_path), "channels"]) == 0
    output = capsys.readouterr().out
    assert "secret-token" not in output and "12345" not in output
    assert json.loads(output)[1]["configured"] is True
    assert main(["--data-dir", str(tmp_path), "test-channel", "telegram"]) == 0
    assert channels.summary()[1]["test"] == "pending"


def test_cli_events_pagination_validation(tmp_path, capsys):
    from backend.cli import main

    assert main(["--data-dir", str(tmp_path), "init"]) == 0
    assert main(["--data-dir", str(tmp_path), "events", "--limit", "0"]) == 1
    assert (
        main(
            [
                "--data-dir",
                str(tmp_path),
                "events",
                "--task-id",
                "missing",
                "--limit",
                "1",
                "--offset",
                "0",
            ]
        )
        == 0
    )
    assert capsys.readouterr().out.rstrip().endswith("[]")


def test_cli_rejects_invalid_boundaries_and_disabled_channel(tmp_path):
    from backend.cli import main

    args = ["--data-dir", str(tmp_path)]
    assert main(args + ["init"]) == 0
    for option, value in [
        ("--limit", "501"),
        ("--offset", str(2**63)),
        ("--task-id", ""),
        ("--task-id", "x" * 65),
    ]:
        assert main(args + ["events", option, value]) == 1
    assert main(args + ["test-channel", "line"]) == 1
