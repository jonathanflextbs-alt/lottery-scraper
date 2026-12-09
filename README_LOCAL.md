# Local setup (Windows) — for the states GitHub can't reach (AR AZ IL MS)

One-time:
1. Install Python (python.org, tick "Add python.exe to PATH") and Git (git-scm.com, default options).
2. Open Command Prompt in the folder where you want the project, then:
       git clone https://github.com/jonathanflextbs-alt/lottery-scraper.git
       cd lottery-scraper
   (first push later opens a GitHub login window — sign in once)
3. Make sure run_local.py + run_local.bat are in the repo (upload them to GitHub once).

Every time (about once a week):
1. Turn the US VPN ON.
2. Double-click run_local.bat   (or:  py run_local.py)
3. A browser window opens. If you see "verify you are human", tick it. Don't close the window.
4. When it says "Done — pushed", you are finished.

Without Git: it still runs and saves into data/ ; then upload data/ on GitHub (Add file -> Upload files).
