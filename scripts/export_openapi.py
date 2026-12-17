"""Export the web contract without opening a database or reading credentials."""

import json
from pathlib import Path

from backend.api import create_app


def main():
    schema = create_app(Path(".")).openapi()
    dest = Path(__file__).resolve().parents[1] / "docs" / "openapi.json"
    dest.write_text(
        json.dumps(schema, indent=2, ensure_ascii=False, sort_keys=True) + "\n",
        encoding="utf-8",
    )


if __name__ == "__main__":
    main()
