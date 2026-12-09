"""
run_local.py — run the BLOCKED states from YOUR Windows PC (US VPN on), then send the data to GitHub.

    py run_local.py                 # AR AZ IL MS  (the states GitHub's runner can't reach)
    py run_local.py AZ IL           # only these
    py run_local.py --no-push       # run + save in data/ , but no git commit/push

A real browser window opens. If a "verify you are human" page shows up, tick it yourself —
the run continues by itself. Keep the window open until the script says it is done.

Needs, in THIS folder: pipeline.py, lottery_fetcher.py, state_mapping_scraper.py, requirements.txt.
Git is optional: with a cloned repo + Git installed it commits and pushes; without it, it tells you
exactly which folders to upload.
"""
import os
import shutil
import subprocess
import sys
from pathlib import Path

DEFAULT_STATES = ["AR", "AZ", "IL", "MS"]
NEEDED = ["pipeline.py", "lottery_fetcher.py", "state_mapping_scraper.py", "requirements.txt"]


def sh(cmd, check=True):
    print(f"\n$ {' '.join(cmd)}")
    r = subprocess.run(cmd)
    if check and r.returncode != 0:
        sys.exit(f"\nStopped: `{' '.join(cmd)}` failed (exit {r.returncode}).")
    return r.returncode


def main(argv):
    os.chdir(Path(__file__).resolve().parent)      # always work in the folder this file lives in
    missing = [f for f in NEEDED if not Path(f).exists()]
    if missing:
        sys.exit("\nMissing files in this folder: " + ", ".join(missing) +
                 "\nPut ALL project files in ONE folder (easiest: `git clone` the repo) and run again.")

    push = "--no-push" not in argv
    states = [a.upper() for a in argv if not a.startswith("--")] or DEFAULT_STATES
    have_git = shutil.which("git") is not None and Path(".git").exists()

    if have_git:
        sh(["git", "pull", "--rebase", "--autostash"], check=False)   # latest data first
    else:
        print("\n(git not available / this is not a cloned repo -> will skip pull & push)")

    sh([sys.executable, "-m", "pip", "install", "-q", "-r", "requirements.txt"])
    sh([sys.executable, "-m", "playwright", "install", "chromium"])
    rc = sh([sys.executable, "pipeline.py", "local", *states], check=False)

    if not push:
        print("\n--no-push: results are in data/ and images/ .")
        return rc
    if not have_git:
        print("\nDONE running. To publish: on GitHub open your repo -> Add file -> Upload files and drag the\n"
              "`data` folder (and `images`, max 100 files per upload) -> Commit.\n"
              "Better: install Git (git-scm.com) and `git clone` the repo once; then this script pushes for you.")
        return rc
    sh(["git", "add", "-A", "data", "images"], check=False)
    if subprocess.run(["git", "diff", "--cached", "--quiet"]).returncode == 0:
        print("\nNothing new to commit.")
        return rc
    sh(["git", "commit", "-m", f"Local update: {' '.join(states)}"])
    sh(["git", "push"])
    print("\nDone — pushed. GitHub's daily run keeps these files (it skips these states).")
    return rc


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
