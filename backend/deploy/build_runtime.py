"""Build the AgentCore ZIP (Python 3.12, Linux ARM64): python deploy/build_runtime.py. Uploads nothing."""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import tomllib
import zipfile
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
OUTPUT = BACKEND / "deploy" / "dist" / "setuhaul-runtime.zip"
MB = 1024 * 1024


def main() -> None:
    deps = tomllib.loads((BACKEND / "pyproject.toml").read_text())["project"]["dependencies"]
    OUTPUT.parent.mkdir(exist_ok=True)
    OUTPUT.unlink(missing_ok=True)
    with tempfile.TemporaryDirectory(prefix="setuhaul-package-") as tmp:
        pkg = Path(tmp)
        platforms = [f"--platform=manylinux{v}_aarch64" for v in ("2014", "_2_17", "_2_26", "_2_27", "_2_28")]
        subprocess.run([sys.executable, "-m", "pip", "install", "--quiet", *platforms, "--implementation=cp",
                        "--python-version=3.12", "--only-binary=:all:", "--no-compile", f"--target={pkg}", *deps],
                       check=True)
        # Explicit allow-list: no .env, working databases, traces or tests.
        shutil.copytree(BACKEND / "setuhaul", pkg / "setuhaul", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        (pkg / "data").mkdir(exist_ok=True)
        shutil.copy2(BACKEND / "data" / "seed.db", pkg / "data" / "seed.db")
        shutil.copy2(BACKEND / "rules.yaml", pkg / "rules.yaml")
        shutil.copy2(BACKEND / "deploy" / "runtime.py", pkg / "runtime.py")
        files = [f for f in pkg.rglob("*") if f.is_file() and "__pycache__" not in f.parts]
        unpacked = sum(f.stat().st_size for f in files)
        with zipfile.ZipFile(OUTPUT, "w", zipfile.ZIP_DEFLATED) as archive:
            for f in files:
                archive.write(f, f.relative_to(pkg))
    zipped = OUTPUT.stat().st_size
    print(f"{OUTPUT}: {zipped / MB:.1f} MB zipped, {unpacked / MB:.1f} MB unzipped (limits 250 / 750 MB)")
    if zipped > 250 * 10**6 or unpacked > 750 * 10**6:
        raise SystemExit("Package is over the AgentCore direct-deploy limit.")


if __name__ == "__main__":
    main()
