# Mouse behavior profiling

The optional personalized simulator uses a profile derived from your own mouse
activity. Profiles include resampled movement templates and aggregate
statistics. The default simulator remains `legacy`; no recording is necessary
to keep using it. Version 1 statistical-only profiles are no longer supported
and must be refitted as template profiles.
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
  durations. It does not contain original session timestamps or absolute positions.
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
clip the path. If no path fits inside the window, the move is skipped and a
warning is logged. More varied training movements or a larger area can help.

The fit command requires at least 10 remaining segmented movements and 20
actions and fails explicitly on insufficient or malformed data. Those minimums
make a profile possible, not necessarily representative. The default template
profile retains up to 1,000 movements selected from eligible training segments.
It resamples each relative curve at uniform intervals, with up to 128 points,
and does not retain original timestamps. Movements longer than 10 seconds are
excluded from the template library; the fit output reports eligible, retained,
and excluded counts.

The simulator makes small smooth changes to the chosen template's curve,
direction, scale and timing. Away from edges it avoids recently used templates
when another fits in the preferred direction; recentering takes precedence near
edges. Personalized movement balances direction by
reflecting horizontal and vertical components. Once the estimated position
reaches 70% of the rectangle's half-width or half-height from the center, it
chooses the valid candidate whose endpoint is closest to the logical center. If
the estimate is already outside, it prioritizes
recovery instead of clicks or scrolling. Recovery paths must bring the estimate
closer to both the window and its center, cannot travel farther outside than
the initial position, and cannot leave the window after re-entering it. If no
recorded path can do this, a warning is logged and a bounded corrective move is
sent toward the center. This intentionally changes the recorded direction
distribution. It reduces logical drift but cannot ensure the actual host cursor
stays inside the area. These heuristics and the fixed variation ranges are not
calibrated proof of a match.

The comparison rejects duplicate session files and reports the `legacy` and
template-based `personalized` simulators separately, including
action and transition rates, movement/timing quantiles and the number of moves
skipped because no template fit or corrected for outside-window recovery. It
reports variation between held-out sessions when multiple are supplied. A
normalized quantile distance is descriptive, not
a pass/fail detector. Hold-out comparisons include oversized movements, so the
report can show the difference caused by the chosen area. `--duration` and
`--seed` adjust the virtual simulation duration and random seed; use area
dimensions matching the Pi configuration.
Pass `--pause-mean-seconds` and `--pause-stddev-seconds` to match the Pi's
personalized pause settings; they default to 5 and 2 seconds.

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
pause_mean_seconds = 5
pause_stddev_seconds = 2
```

Keep the other existing simulation settings. Relative profile paths are
resolved from the repository root. Restart the simulation service to apply the
change. A missing, invalid, incompatible or insufficient profile prevents the
personalized simulator from starting; it does not silently fall back. If the
logical area changes, refit the profile using the new dimensions. To
return to the original behavior set `algorithm = legacy`.

The simulator selects moves, clicks and scrolls from the profile's action
counts and transitions. It logs the training counts and move/non-move percentages
at startup; the running proportions depend on transitions and may differ.
Actual successful action counts are logged during operation. Before every
personalized action, a rest is sampled from a normal distribution with the
configured mean and standard deviation in seconds. Negative samples are
redrawn; consequently the sampled mean can be higher than configured. The mean
must be in (0, 86400] and the standard deviation in [0, 86400]; set the latter
to 0 for a fixed pause. These settings replace recorded pause timing for
personalized execution and do not affect legacy mode.
