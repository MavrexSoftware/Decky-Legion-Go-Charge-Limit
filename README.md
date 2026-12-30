# Legion Go Charge Limit

[![Listed on DeckyHub](https://img.shields.io/badge/Listed_on-DeckyHub-1d75cc)](https://deckyhub.com/plugins/decky-legion-go-charge-limit.html)

A [Decky Loader](https://decky.xyz) plugin that limits the Lenovo Legion Go's
battery charge on SteamOS, from the Quick Access menu.

SteamOS has historically had no charge-limit control for the Legion Go. This
plugin uses whichever interface your system offers:

- **Adjustable limit (slider, 50-100%):** if the kernel exposes a standard
  `charge_control_end_threshold` for the battery.
- **80% toggle:** otherwise, through the Legion Go's firmware 80% limit, an ACPI
  call made with the `acpi_call` kernel module.

## Features

- Adjustable charge limit when the kernel supports it, 80% toggle otherwise
- Re-applies your setting at boot, after resume from sleep, when you plug or
  unplug the charger, and whenever the firmware setting drifts from yours
- Status line with battery level, power source, SteamOS version and kernel, to
  make bug reports easier
- Pop-up warning if the limit can't be applied (for example after a SteamOS
  update removes `acpi_call`)
- Built-in installer for `acpi_call` (SteamOS doesn't ship it)
- Toggle to lock/unlock the SteamOS read-only system partition
- **Check acpi_call** button that re-detects the module and explains step by step
  why it is or isn't working
- **Save diagnostics** button that writes a report file for bug reports

## Compatibility

- Lenovo Legion Go (1st gen, 83E1) on SteamOS
- Verified on SteamOS 3.9.10 (kernel 7.2.15): the ACPI path works, and the battery
  charges and stops at 80% on the charger
- Not tested on Legion Go S / Go 2, Bazzite, or other distros
- Decky Loader; the frontend uses the older plugin format

### SteamOS' own charge limit

Recent SteamOS releases reportedly include Valve's own charge-limit control
for Legion Go devices (listed as preliminary and Desktop Mode only in 3.8-era
notes; check Settings → Power in Desktop Mode on your device). **Use either
Valve's setting or this plugin, not both.** Two programs writing to the same
limit will undo each other, and this plugin puts its own value back within about
a minute.

## Install

1. Download the latest zip from Releases.
2. In Decky: Settings → Developer → Install plugin from ZIP file.
3. Open the plugin from the Quick Access menu (see Usage below).

Manual install:

```
sudo unzip legion-go-charge-limit.zip -d ~/homebrew/plugins/
sudo systemctl restart plugin_loader
```

## Update

If you already have the plugin installed:

1. Download the new zip from Releases.
2. In Decky: Settings → Developer → Install plugin from ZIP file, and pick the
   new zip. It replaces the installed copy.
3. Restart Decky so the new version loads:
   `sudo systemctl restart plugin_loader`, wait about 10 seconds, then close and
   reopen the Quick Access menu.
4. Check the version: `grep version ~/homebrew/plugins/*/package.json`

Manual update (if the ZIP installer doesn't replace it, or the panel still looks
old):

```
sudo rm -rf ~/homebrew/plugins/legion-go-charge-limit
sudo unzip legion-go-charge-limit.zip -d ~/homebrew/plugins/
sudo systemctl restart plugin_loader
```

Your saved limit is stored separately from the plugin folder, so it survives an
update. The `acpi_call` module is also not part of the plugin, so you don't need to
reinstall it (a SteamOS update is what removes it).

## Usage

1. Open the Quick Access menu (the `...` button) and find **Charge Limit**.
2. If you see an **acpi_call module** section, press **Install acpi_call**,
   confirm, and wait for it to finish (needs internet, takes a few minutes).
   When it says "Done", the section disappears. If your kernel offers an
   adjustable threshold you won't see this section at all.
3. Set the limit:
   - **Slider:** pick 50-100% (100% turns the limit off).
   - **Toggle:** switch on **Limit charge to 80%**.
4. Check the line under the control. It shows what the firmware reports
   ("Firmware limit: 80%" or "Firmware reports: limit ON").
5. Plug the Go in while the battery is **below** your limit. It should stop
   charging at the limit and show as plugged in, not charging.

The battery will not discharge down to the limit by itself. If it's already
above the limit when you set it, it simply won't charge any further.

It may also not resume charging right below the limit. On the author's Go, a
plugged-in battery sitting at 75% showed "Not charging", and after discharging to
69% it charged normally and stopped at 80%. That looks like the firmware waiting
for the level to drop a few percent before it charges again, which is normal for
charge limiters. The exact restart level isn't documented, so treat "a little below
the limit" as the rule.

### Unlock system partition toggle

The **System** section has a switch that runs `steamos-readonly disable` /
`enable`. You only need it if you're installing or changing something by hand.
The acpi_call installer unlocks the system partition itself and re-locks it when
it's done.

### After a SteamOS update

Updates remove the `acpi_call` module. Your saved setting is kept. The plugin
shows a warning pop-up within a couple of minutes of starting. Open the plugin
and press **Install acpi_call** again.

## Diagnostics

The **Diagnostics** section at the bottom of the panel has two buttons.

**Check acpi_call** re-detects the module if the plugin doesn't find it on its
own. It tries to load it and then lists what it found: whether
`/proc/acpi/call` exists, whether the module is built for your current kernel,
what `dkms` says, whether kernel headers are present, and whether a test ACPI
call works. It ends with a one-line verdict. If the check succeeds, your saved
limit is applied straight away.

**Save diagnostics** writes `diagnostics.txt` to the plugin's log folder
(under `~/homebrew/logs/`) and shows a short summary in the panel. It contains
the plugin, SteamOS, kernel and BIOS versions, which mode is in use, your saved
setting versus what the firmware reports, the last error, battery and charger
state, `acpi_call` and `dkms` status, whether hhd is running, free space, and
the tail of the install and plugin logs. Serial numbers and UUIDs are not
collected, and home folder names are replaced with `/home/USER`. Read it
before posting it anyway.

## About the acpi_call installer

The button temporarily unlocks the system partition, installs kernel headers,
`dkms`, `gcc`, `make` and `acpi_call-dkms` with pacman, builds the module,
and locks the partition again (even if the install fails). It aborts if less
than 300 MiB is free on the system partition. The full log is saved as
`install.log` in the plugin's log folder.

## Troubleshooting

| What you see | What to do |
| --- | --- |
| No **Charge Limit** entry in the menu | `sudo systemctl restart plugin_loader`, wait ~10 seconds, reopen the menu |
| Panel looks like an old version | Check `grep version ~/homebrew/plugins/*/package.json`. If it's old, delete the old plugin folder, restart `plugin_loader` and reinstall the zip |
| `acpi_call kernel module not available` | Press **Check acpi_call** to see why. If the module isn't built for your kernel, press **Install acpi_call** |
| Install fails | Read the log lines in the panel. The full log is `install.log` in the plugin's log folder under `~/homebrew/logs/` |
| "Firmware state: unknown" | The call failed or the read-back couldn't be parsed. Read the error text under the control |
| Plugged in but "Not charging" a few percent below the limit | Normal. The firmware waits for the level to fall a bit before charging again |
| Battery sits at 82%, 90%, etc. instead of the limit | See "Limit not holding" below |
| Limit keeps changing back | Something else is controlling it (hhd's charge-limit setting, or SteamOS' own). Turn that one off |
| System toggle says "State unknown" | Open an issue with the output of `steamos-readonly status` |

### Limit not holding

Work through these in order:

1. **Was the battery already above the limit, or just under it?** Above, it won't
   charge and also won't drop. Just under, it may wait before charging again.
   Use it down 10% or more below the limit, then plug in and watch.
2. **Is the panel showing an error or an acpi_call warning?** A SteamOS update
   may have removed the module. Reinstall it from the plugin.
3. **Is another tool controlling the limit?** hhd, Valve's own setting or a
   leftover script. Only one should be active.
4. **Does the firmware line match your setting?** If it says the limit is off
   or shows a different number while the plugin says it's on, that is a bug.

For a bug report, press **Save diagnostics** and attach `diagnostics.txt`. Also
tell us what the firmware line in the panel says.

## Uninstall

1. Turn the limit off first (slider to 100% or the toggle off), so the
   firmware goes back to normal charging.
2. Remove the plugin:
   `sudo rm -rf ~/homebrew/plugins/legion-go-charge-limit`, then
   `sudo systemctl restart plugin_loader`.
3. Optional, to remove the module: unlock the system partition, run
   `sudo pacman -R acpi_call-dkms`, then lock it again.

## Caveats

- The ACPI call comes from reading Handheld Daemon's source and has had
  limited testing, on one device.
- The ACPI path is an on/off 80% cap, not adjustable. The slider only appears
  when the kernel exposes a standard threshold, and that path is untested here
  because the author's Go doesn't expose one (if yours does, please report it).
- Don't use this together with hhd's charge-limit setting or Valve's; they
  will fight.
- The installer runs `pacman -Sy` against SteamOS's pinned repos and modifies
  the system partition. Read the code before running it.

## Credits

The ACPI method (`\_SB.GZFD.WMAE`, feature `0x03010001`) was identified from
[Handheld Daemon](https://github.com/hhd-dev/hhd)
(`src/adjustor/core/lenovo.py`).

## License

GPL-3.0-or-later (matches hhd). See LICENSE.
