# Running AI Taskyard in the background

`ai-taskyard run` keeps going until it is stopped. To have it start by itself and keep running,
let your operating system's service manager start it: systemd on Linux (and WSL), launchd on
macOS, Task Scheduler on Windows (SPEC.md section 8).

Whichever you use:

- **Run it as yourself, not as root or an administrator.** It needs your AI tools' logins, which
  live in your home folder, and it should have no more rights than you.
- **Sign in to your AI tools first**, in a terminal, as their docs say. A service can't answer a
  sign-in prompt, and AI Taskyard never signs in for you.
- **Give it a `PATH` that finds your AI tools.** A service doesn't read your shell's profile, so
  a tool installed in your home folder may not be found. `ai-taskyard doctor` in a terminal
  shows which programs your runners use.
- **Keep secrets out of the service file.** Put the mail password (if you use email intake) in a
  file only you can read, or your system's keychain, as below.
- Only one `run` works on a workspace at a time. A second one stops straight away with an
  error, so a service and a `run` in a terminal can't both work on the same workspace.
- See how it's doing with `ai-taskyard status` (it says whether `run` is running and when its
  watcher last looked) and `ai-taskyard log`.

When the service manager stops `run`, `run` stops the AI tools it started and puts their tasks
back in the queue, as Ctrl-C does. Give it up to 2 minutes to do that.

The examples use `ai-taskyard` installed with pipx, which puts it in `~/.local/bin`, and the
default workspace `~/ai-taskyard-home`. Change the paths to match your setup.

## Linux and WSL: systemd

Tested on Ubuntu 24.04 in WSL2 with systemd.

Save this as `~/.config/systemd/user/ai-taskyard.service`:

```ini
[Unit]
Description=AI Taskyard

[Service]
ExecStart=%h/.local/bin/ai-taskyard run
Environment=AI_TASKYARD_HOME=%h/ai-taskyard-home
# Add the folders your AI tools are installed in.
Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin
# Secrets, one NAME=value per line; the leading "-" means the file is optional.
EnvironmentFile=-%h/.config/ai-taskyard/env
Restart=on-failure
RestartSec=60
TimeoutStopSec=120

[Install]
WantedBy=default.target
```

If you use email intake, put the login in the secrets file, readable only by you:

```sh
mkdir -p ~/.config/ai-taskyard
printf 'AI_TASKYARD_IMAP_USER=you@example.com\nAI_TASKYARD_IMAP_PASSWORD=your-app-password\n' \
    > ~/.config/ai-taskyard/env
chmod 600 ~/.config/ai-taskyard/env
```

Then start it, and have it start when you log in:

```sh
systemctl --user daemon-reload
systemctl --user enable --now ai-taskyard
systemctl --user status ai-taskyard
journalctl --user -u ai-taskyard -f     # what `run` prints
```

To keep it running while you're logged out (on a server, say):

```sh
loginctl enable-linger "$USER"
```

To stop it, or stop it starting:

```sh
systemctl --user stop ai-taskyard
systemctl --user disable ai-taskyard
```

## macOS: launchd

These steps follow launchd's documentation but haven't been run on a Mac yet. If you try them,
please report how it went.

Save this as `~/Library/LaunchAgents/local.ai-taskyard.plist`, with `YOU` replaced by your user
name:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
    "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>local.ai-taskyard</string>
    <key>ProgramArguments</key>
    <array>
        <string>/Users/YOU/.local/bin/ai-taskyard</string>
        <string>run</string>
    </array>
    <key>EnvironmentVariables</key>
    <dict>
        <key>AI_TASKYARD_HOME</key>
        <string>/Users/YOU/ai-taskyard-home</string>
        <!-- Add the folders your AI tools are installed in. -->
        <key>PATH</key>
        <string>/Users/YOU/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin</string>
    </dict>
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <dict>
        <key>SuccessfulExit</key>
        <false/>
    </dict>
    <key>ThrottleInterval</key>
    <integer>60</integer>
    <key>ExitTimeOut</key>
    <integer>120</integer>
    <key>StandardOutPath</key>
    <string>/Users/YOU/ai-taskyard-home/service.log</string>
    <key>StandardErrorPath</key>
    <string>/Users/YOU/ai-taskyard-home/service.log</string>
</dict>
</plist>
```

A plist is a plain file, so don't put the mail password in it. Keep it in your keychain and
start AI Taskyard through a small script that reads it. Save the script as
`~/.local/bin/ai-taskyard-service`, make it executable (`chmod 700`), and put its path in
`ProgramArguments` instead of the two lines above:

```sh
#!/bin/sh
# Store the password once with:
#   security add-generic-password -s ai-taskyard-imap -a you@example.com -w
export AI_TASKYARD_IMAP_USER="you@example.com"
AI_TASKYARD_IMAP_PASSWORD="$(security find-generic-password -s ai-taskyard-imap -w)"
export AI_TASKYARD_IMAP_PASSWORD
exec "$HOME/.local/bin/ai-taskyard" run
```

Start it, and stop it:

```sh
launchctl bootstrap "gui/$(id -u)" ~/Library/LaunchAgents/local.ai-taskyard.plist
launchctl bootout "gui/$(id -u)/local.ai-taskyard"
```

It starts again each time you log in, until you remove the plist file.

## Windows: Task Scheduler

Native Windows is supported on a best-effort basis (SPEC.md section 7). For AI Taskyard
running all the time on a Windows machine, the better choice is WSL2 with systemd, as above.

With Task Scheduler, AI Taskyard runs while you're logged in, in a console window you can
minimise. Tested on Windows 11. In PowerShell:

```powershell
$exe = (Get-Command ai-taskyard).Source
$action = New-ScheduledTaskAction -Execute $exe -Argument "run"
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) -MultipleInstances IgnoreNew `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
Register-ScheduledTask -TaskName "AI Taskyard" -Action $action -Trigger $trigger -Settings $settings
Start-ScheduledTask -TaskName "AI Taskyard"
```

`-ExecutionTimeLimit ([TimeSpan]::Zero)` matters: without it, Windows stops the task after 3
days. To use another workspace, add `--workspace PATH` before `run` in `-Argument`, or set
`AI_TASKYARD_HOME` as a user environment variable. Email intake reads its login from your user
environment variables (`AI_TASKYARD_IMAP_USER`, `AI_TASKYARD_IMAP_PASSWORD`).

**To stop it, press Ctrl-C in its window.** Closing the window, or ending the task in Task
Scheduler, stops AI Taskyard without letting it stop the AI tools it started: they carry on
until they finish, and the next `run` records their tasks as interrupted. Ticking "Run whether
user is logged on or not" in Task Scheduler needs an administrator, and has the same problem
when the task is ended.

To remove it:

```powershell
Unregister-ScheduledTask -TaskName "AI Taskyard"
```
