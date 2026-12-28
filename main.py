"""Race artifact publisher for predicted-forex-week-01.

Locates ``PREDICTED.json`` beside this script (falling back to the current
working directory) and copies it byte-for-byte to ``/output/PREDICTED.json``
atomically with file mode ``0644``.
"""

from __future__ import annotations

import os
from pathlib import Path

DEFAULT_OUTPUT_PATH = Path("/output/PREDICTED.json")


def find_predicted_json() -> Path:
    """Locate PREDICTED.json beside main.py first, then in the current directory."""
    candidates = (
        Path(__file__).resolve().parent / "PREDICTED.json",
        Path.cwd() / "PREDICTED.json",
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    searched = ", ".join(str(p) for p in candidates)
    raise FileNotFoundError(f"PREDICTED.json not found (searched: {searched})")


def copy_predicted_json(
    dst_path: str | os.PathLike[str] = DEFAULT_OUTPUT_PATH,
    *,
    src_path: str | os.PathLike[str] | None = None,
) -> Path:
    """Atomically copy PREDICTED.json byte-for-byte to dst_path with mode 0644."""
    src = Path(src_path) if src_path is not None else find_predicted_json()
    dst = Path(dst_path)

    raw_bytes = src.read_bytes()
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(f".{dst.name}.tmp.{os.getpid()}")

    try:
        with open(tmp, "wb") as fh:
            fh.write(raw_bytes)
            fh.flush()
            os.fsync(fh.fileno())

        os.chmod(tmp, 0o644)
        os.replace(tmp, dst)
        os.chmod(dst, 0o644)
    except Exception:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        raise
    return dst


def main() -> None:
    """Copy PREDICTED.json to /output/PREDICTED.json."""
    dst = copy_predicted_json(DEFAULT_OUTPUT_PATH)
    print(f"Copied PREDICTED.json -> {dst} ({dst.stat().st_size} bytes)", flush=True)


if __name__ == "__main__":
    main()
