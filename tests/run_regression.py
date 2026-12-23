"""Run legacy tests with disposable files and a test-only connection boundary."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]


def main():
    with tempfile.TemporaryDirectory(prefix="ism-") as folder:
        work = Path(folder)
        (work / "tests").mkdir()
        for file in [*ROOT.glob("*.py"), *(ROOT / "tests" / "fixtures").glob("*.py")]:
            shutil.copyfile(file, work / file.name)
        for file in (ROOT / "tests").glob("*.py"):
            if file.name != "test_demo.py":
                shutil.copyfile(file, work / "tests" / file.name)
        # Old tests create multiple versions and use child interpreters. Only the
        # throwaway tree permits these databases. Demo tests run separately.
        (work / "sitecustomize.py").write_text("""
from pathlib import Path
import demo_paths
base = Path(__file__).resolve().parent
def fixtures_only(path, mode):
    Path(path).resolve().relative_to(base)
demo_paths.check_db = fixtures_only
""", encoding="utf-8")
        env = dict(os.environ, TEMP=folder, TMP=folder, PYTHONPATH=folder, LOCALAPPDATA=str(work / "Local"),
                   PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1")
        args = sys.argv[1:] or ["discover", "-s", "tests", "-v"]
        return subprocess.call([sys.executable, "-B", "tests/run_isolated.py",
                                "-m", "unittest", *args], cwd=work, env=env)


if __name__ == "__main__":
    raise SystemExit(main())
