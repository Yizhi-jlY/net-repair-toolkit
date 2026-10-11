"""Copy the built exe to the Chinese share name."""
from pathlib import Path
import shutil

ROOT = Path(__file__).resolve().parent
SRC_CANDIDATES = [
    ROOT / "dist" / "NetRepairToolkit.exe",
    ROOT / "dist" / "NetRepairToolkit" / "NetRepairToolkit.exe",
]
DESTS = [
    ROOT / "网络检修工具.exe",
    ROOT / "release" / "网络检修工具.exe",
]


def main() -> None:
    src = next((p for p in SRC_CANDIDATES if p.is_file()), None)
    if src is None:
        raise SystemExit("missing dist exe")
    for dest in DESTS:
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            shutil.copy2(src, dest)
            print("copied", dest.name, dest.stat().st_size)
        except OSError as exc:
            print("skip", dest.name, type(exc).__name__)


if __name__ == "__main__":
    main()
