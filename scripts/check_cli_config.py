"""Validate the single-route JSON in this checkout, without starting the CLI."""

from pathlib import Path

from settings_loader import SettingsError, load_private_json, private_json_version


def check(directory):
    path = str(directory / "config.json")
    try:
        load_private_json(path, private_json_version(path))
    except (SettingsError, OSError, ValueError):
        raise SystemExit("設定檢查失敗，請核對 config.json、權限與必要欄位。") from None
    print("JSON 設定檢查通過，未查詢票價或傳送通知。")


if __name__ == "__main__":
    check(Path(__file__).resolve().parents[1])
