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
