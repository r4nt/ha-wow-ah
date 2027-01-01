# Gaming PC Setup Runbook (Agent-Executable)

This runbook is designed for an AI coding/desktop agent running on the user's **gaming PC** (Windows, Linux/Steam/Lutris/Bottles/Wine, or macOS) to:

1. Install (or update) the strictly read-only **`HaWowAhCompanion`** World of Warcraft Retail addon from this repository.
2. Configure a persistent, auto-starting background watcher (`scripts/sync_savedvars.py`) that uploads `HaWowAhCompanion.lua` to the user's Home Assistant `ha-wow-ah` add-on (`:8180/api/v1/companion/import`) every time WoW writes SavedVariables (on `/reload`, logout, or clean exit).

---

## Security Rules (Non-Negotiable)

- **Use ONLY the dedicated write-only `COMPANION_UPLOAD_TOKEN` (`haw_sync_...`)** generated in the `ha-wow-ah` UI under **Characters & KP → Automated Gaming-PC Sync**.
  - Do **not** ask for or use `AGENT_TOKEN` (it is read-only and returns `401` on `/api/v1/companion/import`).
  - Do **not** ask for Battle.net API credentials or Home Assistant admin passwords.
- **Never commit, echo to shared logs, or put the raw token in process CLI arguments.** Store it in a user-only file (`--token-file`) outside the git repo:
  - Linux / macOS: `~/.config/ha-wow-ah/sync-token` (`chmod 600`)
  - Windows: `%LOCALAPPDATA%\ha-wow-ah\sync-token.txt` (user-only NTFS ACL)
- **Zero in-game automation:** `HaWowAhCompanion` is strictly read-only. Do not modify `Core.lua` to add automation or hardware-event hooks.

---

## Inputs Needed From the User

Before executing, collect only what is not already provided by the user:

1. **Home Assistant Upload URL** (port `8180`, e.g., `http://homeassistant.local:8180/api/v1/companion/import` or `http://192.168.1.50:8180/api/v1/companion/import`).
   - If the user only gives a hostname/IP (e.g., `192.168.1.50`), construct `http://<HOST>:8180/api/v1/companion/import`.
2. **Dedicated `COMPANION_UPLOAD_TOKEN`** (starts with `haw_sync_`).
   - If the user hasn't generated one yet, instruct them to open `ha-wow-ah` in Home Assistant → **Characters & KP** → click **Generate Upload Token** and paste the `haw_sync_...` token once.

---

## Multi-Person, Multi-Account & Multi-PC Support

`ha-wow-ah` natively supports pulling from **multiple people's WoW installations, multiple Battle.net accounts, and multiple gaming PCs** into the same Home Assistant instance:

- **Non-destructive merge:** Each upload upserts characters strictly by `Name-Realm` (`character_key`) and never deletes other people's characters. Shared global recipe schematics (`recipe_slot_reagents`) benefit everyone automatically.
- **Stale-upload protection:** If the same character is played on two machines (e.g., desktop + laptop/Steam Deck), an older SavedVariables timestamp will never overwrite a newer import.
- **Automatic multi-account discovery (`--wow-retail-dir`):** Passing `--wow-retail-dir "<WOW_RETAIL>"` (repeatable!) automatically discovers and watches **every** `WTF/Account/<ACCOUNT>/SavedVariables/HaWowAhCompanion.lua` inside each WoW installation — including new accounts or people who log in later.
- **Multiple installations / OS users / network shares:** Pass `--wow-retail-dir` multiple times (once per `_retail_` install / Wine prefix / mounted folder) and/or combine with repeatable `--file` flags.
- **Multiple separate gaming PCs:** Run this same setup on each person's PC pointing at the same `http://<HA-HOST>:8180/api/v1/companion/import` and `COMPANION_UPLOAD_TOKEN`.

---

## Step 1: Locate All WoW `_retail_` Installations & Account Folders

Find **all** World of Warcraft `_retail_` directories on this machine (there may be more than one if multiple people use separate OS accounts, drives, or Wine/Proton/Lutris/Bottles prefixes). Check standard locations first before running broad disk scans:

- **Windows:**
  - `C:\Program Files (x86)\World of Warcraft\_retail_`
  - `C:\Program Files\World of Warcraft\_retail_`
  - `D:\Games\World of Warcraft\_retail_` / `D:\World of Warcraft\_retail_`
  - Battle.net install registry or `%ProgramData%\Battle.net\Agent\product.db`
- **Linux (Lutris / Bottles / Steam / Wine / Heroic):**
  - `~/Games/**/World of Warcraft/_retail_`
  - `~/.local/share/Steam/steamapps/compatdata/**/drive_c/Program Files (x86)/World of Warcraft/_retail_`
  - `~/.var/app/com.usebottles.bottles/data/bottles/bottles/**/drive_c/Program Files (x86)/World of Warcraft/_retail_`
  - `~/.wine/drive_c/Program Files (x86)/World of Warcraft/_retail_`
  - Other local users' prefixes if accessible (e.g., `/home/*/Games/**/World of Warcraft/_retail_`)
- **macOS:**
  - `/Applications/World of Warcraft/_retail_`

Inside each `<WOW_RETAIL>/WTF/Account/`:
- Passing `--wow-retail-dir "<WOW_RETAIL>"` to `sync_savedvars.py` automatically discovers **all** account subfolders (`WTF/Account/<ACCOUNT_ID>/SavedVariables/HaWowAhCompanion.lua`) while ignoring `WTF/Account/SavedVariables`.
- Only use explicit `--file` flags if you specifically want to restrict syncing to one account or point at a standalone copied/mounted `HaWowAhCompanion.lua` file.
- **Important:** `HaWowAhCompanion.lua` will **not exist yet** until WoW launches once with the addon enabled and the player runs `/reload` or logs out. That is expected — `sync_savedvars.py --watch` waits cleanly for it to be created.

---

## Step 2: Install (or Update) the `HaWowAhCompanion` Addon

Install into **every** discovered `<WOW_RETAIL>` directory. Source folder in this repository:
```text
<REPO>/ha-wow-ah/addon/HaWowAhCompanion/
```

Target folder:
```text
<WOW_RETAIL>/Interface/AddOns/HaWowAhCompanion/
```

### Linux / macOS
```bash
mkdir -p "<WOW_RETAIL>/Interface/AddOns"
rm -rf "<WOW_RETAIL>/Interface/AddOns/HaWowAhCompanion"
cp -R "<REPO>/ha-wow-ah/addon/HaWowAhCompanion" "<WOW_RETAIL>/Interface/AddOns/HaWowAhCompanion"
```
*(Do not symlink across Wine/Proton prefixes unless verified; plain `cp -R` works reliably in every sandbox and Wine prefix.)*

### Windows (PowerShell)
```powershell
$Target = "<WOW_RETAIL>\Interface\AddOns\HaWowAhCompanion"
New-Item -ItemType Directory -Force -Path (Split-Path $Target) | Out-Null
if (Test-Path $Target) { Remove-Item -Recurse -Force $Target }
Copy-Item -Recurse -Force "<REPO>\ha-wow-ah\addon\HaWowAhCompanion" $Target
```

### Verify Addon Install
Confirm both of these files exist in the target directory:
- `<WOW_RETAIL>/Interface/AddOns/HaWowAhCompanion/HaWowAhCompanion.toc`
- `<WOW_RETAIL>/Interface/AddOns/HaWowAhCompanion/Core.lua`

---

## Step 3: Install the Uploader Script & Store the Token Securely

`scripts/sync_savedvars.py` uses **Python 3.9+ standard library only** (no `pip install` or virtualenv needed).

Copy `scripts/sync_savedvars.py` into a stable local path (so moving or cleaning the git checkout won't break the background service) and store the token in a restricted file:

### Linux / macOS
```bash
mkdir -p ~/.config/ha-wow-ah ~/.local/share/ha-wow-ah
cp "<REPO>/scripts/sync_savedvars.py" ~/.local/share/ha-wow-ah/sync_savedvars.py
chmod 700 ~/.config/ha-wow-ah

# Write token safely (replace <TOKEN> with user's haw_sync_... value; avoid saving in shell history)
umask 077
printf '%s\n' '<TOKEN>' > ~/.config/ha-wow-ah/sync-token
chmod 600 ~/.config/ha-wow-ah/sync-token
```

### Windows (PowerShell)
```powershell
$CfgDir = "$env:LOCALAPPDATA\ha-wow-ah"
New-Item -ItemType Directory -Force -Path $CfgDir | Out-Null
Copy-Item -Force "<REPO>\scripts\sync_savedvars.py" "$CfgDir\sync_savedvars.py"

$TokenFile = "$CfgDir\sync-token.txt"
Set-Content -NoNewline -Encoding UTF8 -Path $TokenFile -Value "<TOKEN>"
icacls $TokenFile /inheritance:r /grant:r "$($env:USERNAME):(R,W)" | Out-Null
```

---

## Step 4: Verify Home Assistant `:8180` Reachability

Run the built-in health check before creating the background service:

```bash
python3 ~/.local/share/ha-wow-ah/sync_savedvars.py \
  --url "http://<HA-HOST>:8180/api/v1/companion/import" \
  --check-health
```
(On Windows, use `python "$env:LOCALAPPDATA\ha-wow-ah\sync_savedvars.py" ...`.)

Expected output:
```text
[...] [sync_savedvars] Server reachable -> HTTP 200: {"status":"ok","surface":"agent_api"}
```

If this fails:
- Check that the `ha-wow-ah` add-on is running in Home Assistant and port `8180` is exposed in the add-on's Network configuration.
- Confirm the gaming PC can reach `<HA-HOST>:8180` over LAN (or Tailscale/VPN if remote).

---

## Step 5: Install Persistent Auto-Starting Background Uploader

Configure the watcher with `--watch --interval 10`. It only uploads when `HaWowAhCompanion.lua` is created or changes (`mtime`/`size` stabilized for 0.5s), so idle CPU/network usage is near zero while uploads happen within ~10 seconds of every `/reload` or logout.

### Option A: Linux (`systemd --user` service)

Create `~/.config/systemd/user/ha-wow-ah-sync.service`:

```ini
[Unit]
Description=ha-wow-ah WoW SavedVariables Uploader
After=network-online.target

[Service]
Type=simple
ExecStart=/usr/bin/python3 %h/.local/share/ha-wow-ah/sync_savedvars.py \
  --wow-retail-dir "<WOW_RETAIL>" \
  --url "http://<HA-HOST>:8180/api/v1/companion/import" \
  --token-file "%h/.config/ha-wow-ah/sync-token" \
  --interval 10 \
  --watch
Restart=always
RestartSec=10

[Install]
WantedBy=default.target
```
*(Repeat `--wow-retail-dir "<OTHER_WOW_RETAIL>"` or add `--file "..."` lines inside `ExecStart` to watch additional WoW installs, Wine prefixes, or mounted directories.)*

Enable and start immediately:
```bash
systemctl --user daemon-reload
systemctl --user enable --now ha-wow-ah-sync.service
systemctl --user status ha-wow-ah-sync.service --no-pager
journalctl --user -u ha-wow-ah-sync.service -n 20 --no-pager
```

### Option B: Windows (Scheduled Task — Headless via `pythonw.exe`)

Find `pythonw.exe` (`(Get-Command pythonw.exe).Source`; fall back to `python.exe` with `-WindowStyle Hidden` if `pythonw.exe` is unavailable):

```powershell
$CfgDir = "$env:LOCALAPPDATA\ha-wow-ah"
$PythonW = (Get-Command pythonw.exe -ErrorAction SilentlyContinue).Source
if (-not $PythonW) { $PythonW = (Get-Command python.exe).Source }

$Script = "$CfgDir\sync_savedvars.py"
$WowRetailDir = "<WOW_RETAIL>"
$Url = "http://<HA-HOST>:8180/api/v1/companion/import"
$TokenFile = "$CfgDir\sync-token.txt"
$LogFile = "$CfgDir\sync.log"

# Repeat --wow-retail-dir "..." (or add --file "...") to watch additional WoW installs or shares
$Args = "`"$Script`" --wow-retail-dir `"$WowRetailDir`" --url `"$Url`" --token-file `"$TokenFile`" --log-file `"$LogFile`" --interval 10 --watch"

$Action = New-ScheduledTaskAction -Execute $PythonW -Argument $Args
$Trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$Settings = New-ScheduledTaskSettingsSet `
  -AllowStartIfOnBatteries `
  -DontStopIfGoingOnBatteries `
  -ExecutionTimeLimit (New-TimeSpan -Days 0) `
  -RestartCount 999 `
  -RestartInterval (New-TimeSpan -Minutes 1)

Register-ScheduledTask `
  -TaskName "HaWowAhCompanionSync" `
  -Description "Watches WoW HaWowAhCompanion.lua and uploads to Home Assistant ha-wow-ah" `
  -Action $Action `
  -Trigger $Trigger `
  -Settings $Settings `
  -Force | Out-Null

Start-ScheduledTask -TaskName "HaWowAhCompanionSync"
Start-Sleep -Seconds 3
Get-Content "$LogFile" -Tail 20
```

### Option C: macOS (`launchd` LaunchAgent)

Create `~/Library/LaunchAgents/com.ha-wow-ah.sync.plist` (replace `<USER>`, `<WOW_RETAIL>`, `<ACCOUNT_ID>`, `<HA-HOST>`):

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.ha-wow-ah.sync</string>
  <key>ProgramArguments</key>
  <array>
    <string>/usr/bin/python3</string>
    <string>/Users/<USER>/.local/share/ha-wow-ah/sync_savedvars.py</string>
    <string>--wow-retail-dir</string>
    <string><WOW_RETAIL></string>
    <string>--url</string>
    <string>http://<HA-HOST>:8180/api/v1/companion/import</string>
    <string>--token-file</string>
    <string>/Users/<USER>/.config/ha-wow-ah/sync-token</string>
    <string>--log-file</string>
    <string>/Users/<USER>/Library/Logs/ha-wow-ah-sync.log</string>
    <string>--interval</string>
    <string>10</string>
    <string>--watch</string>
  </array>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
</dict>
</plist>
```

Load and verify:
```bash
launchctl bootout gui/$(id -u) ~/Library/LaunchAgents/com.ha-wow-ah.sync.plist 2>/dev/null || true
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.ha-wow-ah.sync.plist
sleep 3
tail -n 20 ~/Library/Logs/ha-wow-ah-sync.log
```

---

## Step 6: End-to-End Verification & User Handoff

Before finishing, verify all 4 items and report their exact status to the user:

1. **Addon installed:** Confirm `HaWowAhCompanion.toc` and `Core.lua` exist under `<WOW_RETAIL>/Interface/AddOns/HaWowAhCompanion/`.
2. **Server reachable:** Confirm `--check-health` returned `HTTP 200`.
3. **Watcher running:** Confirm the service/task is active and inspect its log:
   - If `HaWowAhCompanion.lua` already exists, verify the log shows `Uploaded ... -> HTTP 200: N char(s), ...`.
   - If `HTTP 401` appears, the token is invalid, revoked, or accidentally an `AGENT_TOKEN` instead of a `haw_sync_...` `COMPANION_UPLOAD_TOKEN` — ask the user to rotate/re-paste it from `/characters`.
   - If `HaWowAhCompanion.lua` does not exist yet, verify the log shows `Waiting for WoW to create ...`.
4. **Tell the user the 1-time in-game step:**
   - Launch WoW Retail (enable **HaWowAhCompanion** in the AddOns list if needed).
   - Log into each crafting alt and **open each profession window once** (prints a scan confirmation in chat; `/hawow status` shows captured alts).
   - Type `/reload` or log out cleanly — WoW writes `HaWowAhCompanion.lua`, and the background watcher uploads it automatically within ~10 seconds.

---

## Updating Later

When this repo is updated (`git pull`):
1. Re-run **Step 2** (re-copy `ha-wow-ah/addon/HaWowAhCompanion` to `_retail_/Interface/AddOns/`).
2. Re-copy `scripts/sync_savedvars.py` to `~/.local/share/ha-wow-ah/sync_savedvars.py` (or `%LOCALAPPDATA%\ha-wow-ah\sync_savedvars.py`) and restart the service/task.
3. Keep the existing token file untouched unless rotating the token in Home Assistant.
