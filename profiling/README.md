# Mouse behavior profiling

The optional personalized simulator uses a profile derived from your own mouse
activity. Newly fitted profiles include resampled movement templates and
aggregate statistics; older statistical-only profiles remain supported. The
default simulator remains `legacy`; no recording is necessary to keep using it.
The recorder, analysis and comparison tools live in this directory. The
simulator still runs on the Pi.

## Privacy and limitations

- The recorder runs visibly in a console and starts only when launched. Press
  Enter or Ctrl+C to stop it. It records mouse-only Windows Raw Input from
  available mouse devices: relative counts, button transitions, wheel values,
  and monotonic timestamps. It does not record keyboard input, screenshots,
  window titles, or application contents. It does not upload data.
- Movement history and derived profiles can identify behavior or reveal habits.
  A template profile contains derived individual movement curves and their
  durations, so it reveals more about your movements than a statistical-only
  profile. It does not contain original session timestamps or absolute positions.
  Store them privately, collect only consenting users' input, and delete them
  when no longer needed. File permissions follow the chosen directory's
  Windows access controls. The `profiling/data/` directory is git-ignored; do
  not commit recordings or profiles from any other directory.
- This version models primary-button clicks and vertical scrolling only;
  other buttons and horizontal scrolling are not reproduced. It does not capture
  application context, screen positions, or keyboard activity.
- The recorder runs on a separate computer. Match its mouse, pointer settings
  and typical activities to the receiving computer as closely as practical,
  and keep a private note of any differences. Raw mouse counts are not screen
  pixels; DPI, polling, acceleration and display settings can change results.
  The recorder does not automatically collect those settings.
- The Pi has no feedback about the receiving cursor. The configured rectangle
  bounds its **logical** position only; actual cursor and click positions can
  differ. A click can activate a real control. Existing allowed-time and budget
  limits still apply.
- Comparisons below use held-out recordings and virtual Pi-side HID reports.
  They do not measure the receiving Windows computer, prove that the simulator
  matches the user, or establish that a detector cannot distinguish the two.

## Build standalone Windows executables

Build on a Windows machine with the repository checked out. Python and the
build dependencies are needed only on that machine; the resulting executables
do not require Python on the recording machine.

### Install Python

1. Download and install the [Python install manager](https://www.python.org/downloads/windows/)
   from python.org, or install it from the Microsoft Store.
2. Open a new PowerShell window and install Python 3.14:

   ```powershell
   pymanager install 3.14
   ```

3. Check that Python and pip are available:

   ```powershell
   pymanager exec -V:3.14 --version
   pymanager exec -V:3.14 -m pip --version
   ```

If `pymanager` is not recognized, reopen PowerShell and see the
[Python Windows troubleshooting guide](https://docs.python.org/3.14/using/windows.html#pymanager-troubleshoot).
If you already have Python 3.14 and the Python launcher installed, you can use
`py -3.14` instead of `pymanager exec -V:3.14` in the commands below.

### Build the executables

In PowerShell at the repository root:

```powershell
pymanager exec -V:3.14 -m pip install -r profiling/requirements-build.txt
pymanager exec -V:3.14 -m PyInstaller --onefile --name mouse-recorder profiling/windows_mouse_recorder.py
pymanager exec -V:3.14 -m PyInstaller --onefile --name mouse-profiler --paths . --hidden-import mouse.mouse_simulate profiling/profile_tool.py
```

Copy `dist/mouse-recorder.exe` and `dist/mouse-profiler.exe` to the separate
Windows recording computer. Build for the same Windows architecture as the
recording computer, since PyInstaller does not cross-compile. Build only on a
trusted machine; the build tool is not required on the Pi. The executables are
not checked into the repository.

## Record and derive a profile

In PowerShell on the recording computer, choose a private local directory:

```powershell
$data = Join-Path $env:USERPROFILE "raspicontrol-data"
New-Item -ItemType Directory -Force $data
.\mouse-recorder.exe "$data\session-1.jsonl"
```

Use the computer normally, then press Enter in the recorder console to stop.
Repeat with different filenames across representative sessions. Keep at least
one entire session separate for evaluation; do not use it to fit the profile.
The recorder does not overwrite existing files.

Fit a profile from the training sessions, then compare it against the held-out
session. Add more session paths to either list as needed:

```powershell
.\mouse-profiler.exe fit --output "$data\profile.json" --area-width 600 --area-height 300 "$data\session-1.jsonl" "$data\session-2.jsonl"
.\mouse-profiler.exe compare --train "$data\session-1.jsonl" "$data\session-2.jsonl" --holdout "$data\session-3.jsonl" --area-width 600 --area-height 300 > "$data\comparison.json"
```

Pass the same area dimensions as in the Pi's `config.ini` to both commands.
The fitter ignores movement segments whose full horizontal or vertical span in
raw counts exceeds the logical area. It reports how many it excluded; the
original recordings are not modified. Counts are only an approximation of the
Pi's logical coordinates, not a reliable measurement of Windows screen pixels.
For a template profile, the simulator checks the complete varied path before
replay and chooses another if it would cross the logical boundary; it does not
clip the path. If none fits, the move is skipped and a warning is logged. More
varied training movements or a larger area can help. Statistical-only profiles
may still be clipped near edges.

The fit command requires at least 10 remaining segmented movements and 20
actions and fails explicitly on insufficient or malformed data. Those minimums
make a profile possible, not necessarily representative. The default template
profile retains up to 1,000 movements selected from eligible training segments.
It resamples each relative curve at uniform intervals, with up to 128 points,
and does not retain original timestamps. Movements longer than 10 seconds are
excluded from the template library; the fit output reports eligible, retained,
and excluded counts.

The simulator makes small smooth changes to the chosen template's curve,
direction, scale and timing, and avoids recently used templates when another
fits. These fixed variation ranges are heuristics, not calibrated proof of a
match. Use `fit --movement-model statistical` for a statistical-only profile;
existing version 1 profiles continue to use that model. Refit existing profiles
without that option to use templates.

The comparison rejects duplicate session files and reports the `legacy`,
`statistical`, and template-based `personalized` simulators separately, including
action and transition rates, movement/timing quantiles and the number of moves
skipped because no template fit. It reports variation between held-out sessions
when multiple are supplied. A normalized quantile distance is descriptive, not
a pass/fail detector. Hold-out comparisons include oversized movements, so the
report can show the difference caused by the chosen area. `--duration` and
`--seed` adjust the virtual simulation duration and random seed; use area
dimensions matching the Pi configuration.

Alternatively, on a machine with Python, run the same commands as
`python -m profiling.profile_tool fit ...` and
`python -m profiling.profile_tool compare ...` from the repository root.

## Enable on the Pi

Transfer only the derived profile to a private, root-readable location on the
Pi, for example `/var/lib/raspicontrol/profile.json`. In `config.ini` set:

```ini
[simulation]
algorithm = personalized
profile_path = /var/lib/raspicontrol/profile.json
```

Keep the other existing simulation settings. Relative profile paths are
resolved from the repository root. Restart the simulation service to apply the
change. A missing, invalid, incompatible or insufficient profile prevents the
personalized simulator from starting; it does not silently fall back. If the
logical area changes, refit the profile using the new dimensions. To
return to the original behavior set `algorithm = legacy`.
