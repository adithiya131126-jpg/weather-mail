# AI Weather Travel Assistant

## Folder
    weather_travel_agent/
      app.py              the whole application
      .env.example        settings template
      requirements.txt    packages
      run.bat             double-click launcher (creates .venv, runs app.py)
      run_scheduler.bat   Windows launcher for the daily scheduler
      .vscode/            F5 launch configuration and "Run Weather" task
      .gitignore
      logs/               created automatically

## 1. VS Code setup (Windows)
1. Install Python 3.10 or newer (tick "Add Python to PATH") and VS Code with the Python extension.
2. Unzip the folder, then in VS Code choose File > Open Folder > weather_travel_agent.
3. Open Terminal > New Terminal and run:

       python -m venv .venv
       .venv\Scripts\python -m pip install -r requirements.txt
       copy .env.example .env

4. Fill in .env (steps 2 and 3).

## 2. Groq API key
1. Sign in at https://console.groq.com
2. Open API Keys > Create API Key.
3. Copy it into GROQ_API_KEY in .env.

## 3. Gmail App Password
1. In your Google Account, turn on 2-Step Verification.
2. Open https://myaccount.google.com/apppasswords
3. Create a password named "Weather Agent" and copy the 16 characters into SENDER_APP_PASSWORD.
4. Set SENDER_EMAIL to that Gmail address and RECEIVER_EMAIL to the recipient.
Work or school accounts may not offer App Passwords.

## 4. Coordinates
Edit LATITUDE and LONGITUDE at the top of app.py. In Google Maps, right-click your spot to copy them.
Open-Meteo returns model data for the grid cell nearest these points, not a sensor reading at your door.

## 5. Run

Double-click run.bat or press F5.

Nothing has to be typed. The app fetches the current weather, the next 12 hours,
the 2 latest Indian weather news items and the 2 latest international weather
news items at the same time (Google News RSS, no API key needed) and prints them
together: weather, Indian news, international news. The first click on run.bat
creates .venv and installs the packages; later clicks just run the app.
Optional flags:

    .venv\Scripts\python.exe app.py              auto mode (same as run.bat)
    .venv\Scripts\python.exe app.py --no-email   auto mode without sending the email
    .venv\Scripts\python.exe app.py --run-now    full workflow once, with email
    .venv\Scripts\python.exe app.py --menu       old interactive menu + scheduler
    .venv\Scripts\python.exe app.py --schedule   daily 15:55 IST scheduler only
    .venv\Scripts\python.exe app.py --test-time 14:30   with --menu or --schedule

Auto mode prints the report and then emails it to RECEIVER_EMAIL (the email has
its own India and international news sections). If sending fails it retries twice
and prints the error; use --no-email to skip sending. The menu keeps the
scheduler running in the background while it is open.

## 6. Test the email
Auto mode sends the report automatically; the console ends with "Email sent to ...".
To skip the email for one run:

    .venv\Scripts\python.exe app.py --no-email

Or run the whole workflow once (weather, news, AI advice, email):

    .venv\Scripts\python.exe app.py --run-now

Check the inbox and Spam folder.

## 7. Verify the scheduler
With --menu, option 5 should show 03:55:00 PM IST.
To test without editing code, pick a time a few minutes ahead (24-hour, IST):

    .venv\Scripts\python app.py --test-time 14:30

This adds a one-time run; the daily 15:55 job is unchanged. Results are in logs\agent.log.

## 8. Keep it running on Windows
The app sends only while it is running, the PC is awake and online.
- Simple: double-click run_scheduler.bat and leave the window open.
- Settings > System > Power: set Sleep to "Never" while plugged in.
- Start at login: open Task Scheduler > Create Task. Trigger: "At log on".
  Action: Start a program, pointing to run_scheduler.bat. In Settings, untick
  "Stop the task if it runs longer than".

If the PC wakes within 10 minutes after 15:55, the job still runs. Later than that, it is skipped.

## 9. Duplicate protection
A file logs\sent_YYYY-MM-DD.marker is created for each scheduled send. Menu and --run-now sends
are manual and are not blocked. If the app is killed mid-run, check your inbox, then delete
that day's marker if you want it to retry.

## 10. Troubleshooting
| Problem | Fix |
|---|---|
| python is not recognised | Reinstall Python with "Add to PATH", or use `py` |
| ModuleNotFoundError | Run the pip command in step 1 and use .venv\Scripts\python |
| Missing values in .env | The file must be named .env (not .env.txt), next to app.py |
| Groq rejected the API key | Create a new key |
| No Groq model worked | Wait a minute (rate limit); check model access in the Groq console |
| Gmail rejected the login | Use an App Password, not your normal password |
| SMTP connection failed | Check internet; a firewall or office network may block port 587 |
| Weather fetch failed | Open https://open-meteo.com in a browser to check connectivity |
