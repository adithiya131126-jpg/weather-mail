# Weather Report

Fetches the current weather, the next 12 hours, the 2 latest Indian weather news
items and the 2 latest international weather news items at the same time, then
prints one report and emails it as an HTML page. No menu, no prompts, no AI.

## Folder
    app.py                      the whole application (single file)
    env.example.txt             settings template (copy to .env locally)
    requirements.txt            packages
    run.bat                     double-click launcher (creates .venv, runs app.py)
    .github/workflows/weather.yml   GitHub Actions workflow (daily schedule)
    .vscode/                    F5 launch configuration and "Run Weather" task
    .gitignore
    logs/                       created automatically

## 1. Gmail App Password
1. In your Google Account, turn on 2-Step Verification.
2. Open https://myaccount.google.com/apppasswords
3. Create a password named "Weather Agent" and copy the 16 characters.
4. Set these three values in `.env` (local) and as GitHub secrets (see step 5):
   - SENDER_EMAIL - the Gmail address that sends the report
   - SENDER_APP_PASSWORD - the 16-character App Password
   - RECEIVER_EMAIL - the recipient
Work or school accounts may not offer App Passwords. Never share `.env`.

## 2. Coordinates
Edit LATITUDE and LONGITUDE at the top of app.py. In Google Maps, right-click
your spot to copy them. Open-Meteo returns model data for the grid cell nearest
these points, not a sensor reading at your door.

## 3. VS Code setup (Windows)
1. Install Python 3.10 or newer (tick "Add Python to PATH") and VS Code with the Python extension.
2. Open the project folder in VS Code, then Terminal > New Terminal:

       python -m venv .venv
       .venv\Scripts\python -m pip install -r requirements.txt
       copy env.example.txt .env

3. Fill in `.env` (step 1).

## 4. Run

Double-click run.bat or press F5.

To run from a terminal (PowerShell):

    .\.venv\Scripts\python.exe app.py

The report prints to the console and the email is sent in the same run. The last
line is `Email sent to <receiver>` or the exact error. Optional flag:

    .\.venv\Scripts\python.exe app.py --no-email    print only, do not send

## 5. GitHub Actions (runs without your PC)
The workflow `.github/workflows/weather.yml` runs `python app.py` on GitHub's
servers every day at 15:55 IST (10:25 UTC) and on demand.

1. Push this repository to GitHub.
2. Open the repository > Settings > Secrets and variables > Actions >
   New repository secret. Add all three:
   - SENDER_EMAIL
   - SENDER_APP_PASSWORD
   - RECEIVER_EMAIL
   (If RECEIVER_EMAIL is not secret, you can use a repository *variable* instead
   and reference it as `${{ vars.RECEIVER_EMAIL }}` in the workflow.)
3. Open the Actions tab > Weather report > Run workflow to test it once.
4. To change the time, edit the `cron` line in the workflow. GitHub cron is UTC:
   IST minus 5 hours 30 minutes. Examples:
   - 15:55 IST = `25 10 * * *` (default)
   - 08:00 IST = `30 2 * * *`
   - 20:30 IST = `0 15 * * *`
   Scheduled runs can start a few minutes late. Each run uploads `logs/agent.log`
   as a workflow artifact.

## 6. What the report contains
- Current weather: condition, temperature, feels like, humidity, rain, wind,
  gusts, cloud cover, UV, sunrise/sunset (Open-Meteo).
- Next 12 hours: time, temperature, rain %, rain mm, wind, condition.
- Checks calculated from the data: heavy rain/storm hours, highest rain
  probability, highest wind gust.
- India weather news: 2 newest Google News RSS items (title, source, time in
  IST, link), de-duplicated by title.
- International weather news: 2 newest items, India stories excluded.
If one part fails (network/feed error) the others are still printed and emailed,
and that section says "unavailable".

## 7. Troubleshooting
| Problem | Fix |
|---|---|
| python is not recognised | Reinstall Python with "Add to PATH", or use `py` |
| ModuleNotFoundError | Run the pip command in step 3 and use .venv\Scripts\python.exe |
| Missing values in .env or GitHub Actions secrets | Check the three names in step 1; the file must be `.env` next to app.py |
| Gmail rejected the login | Use a 16-character App Password, not your normal password |
| SMTP connection failed | Check internet; a firewall or office network may block port 587 |
| Weather fetch failed | Open https://open-meteo.com in a browser to check connectivity |
| News unavailable (429) | Google rate-limits repeated runs; wait a minute and run again |
