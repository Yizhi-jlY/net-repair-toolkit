"""Copy the build output to the single canonical EXE in the repository root."""
from pathlib import Path
import shutil

ROOT = Path(__file__).resolve().parent
SRC_CANDIDATES = [
    ROOT / "dist" / "NetRepairToolkit.exe",
    ROOT / "dist" / "NetRepairToolkit" / "NetRepairToolkit.exe",
]
DEST = ROOT / "网络检修工具.exe"


def main() -> None:
    src = next((p for p in SRC_CANDIDATES if p.is_file()), None)
    if src is None:
        raise SystemExit("missing dist exe")
    try:
        shutil.copy2(src, DEST)
    except PermissionError as exc:
        raise SystemExit(
            f"Cannot replace {DEST}; close the running toolkit EXE and build again."
        ) from exc
    print("copied", DEST.name, DEST.stat().st_size)


if __name__ == "__main__":
    main()
