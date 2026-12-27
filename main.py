"""Sandbox entrypoint for predicted-forex-week-01.

Copies PREDICTED.json (next to this file, falling back to the working
directory) byte-for-byte to /output/PREDICTED.json with mode 0644.
The live bot in bot.py runs outside the scoring sandbox.
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

SOURCE_NAME = "PREDICTED.json"
DEFAULT_OUTPUT = Path("/output/PREDICTED.json")


def find_source() -> Path | None:
    for candidate in (Path(__file__).resolve().parent / SOURCE_NAME,
                      Path.cwd() / SOURCE_NAME):
        if candidate.is_file():
            return candidate
    return None


def main(output_path: Path = DEFAULT_OUTPUT) -> None:
    src = find_source()
    if src is None:
        print(f"Error: {SOURCE_NAME} not found next to main.py or in {Path.cwd()}",
              file=sys.stderr)
        sys.exit(1)
    payload = src.read_bytes()
    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(mode="wb", dir=str(output_path.parent),
                                         prefix=f".{output_path.name}.",
                                         suffix=".tmp", delete=False) as tmp:
            tmp_path = tmp.name
            tmp.write(payload)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, output_path)
        os.chmod(output_path, 0o644)
        tmp_path = None
    finally:
        if tmp_path is not None and os.path.exists(tmp_path):
            os.remove(tmp_path)
    print(f"Wrote {len(payload)} bytes from {src} to {output_path} (mode 0644)")


if __name__ == "__main__":
    main()
