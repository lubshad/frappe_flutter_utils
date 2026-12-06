"""Install/update the shared release workflow into a mobile app's Git checkout."""

import argparse
from pathlib import Path
from shutil import copyfile

here = Path(__file__).resolve().parent
parser = argparse.ArgumentParser()
parser.add_argument("app", type=Path)
parser.add_argument(
	"--update", action="store_true", help="Replace differing managed files after reviewing local changes"
)
args = parser.parse_args()
if not (args.app / ".git").exists() or not (args.app / "ios").is_dir():
	parser.error("Expected an iOS app repository root")
sources = {here / "ios-submit.yml": args.app / ".github/workflows/ios-submit.yml"}
for name in ("apple.py", "submit.py"):
	sources[here.parent / "flutter_utils/ios_release" / name] = args.app / ".github/ios-release" / name
for src, dst in sources.items():
	if dst.exists() and src.read_bytes() != dst.read_bytes() and not args.update:
		parser.error(f"{dst} differs; review changes before --update")
for src, dst in sources.items():
	dst.parent.mkdir(parents=True, exist_ok=True)
	copyfile(src, dst)
