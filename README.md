# Raspberry Pi Bluetooth Keyboard & Mouse Emulator

Turn your Raspberry Pi into a Bluetooth keyboard and mouse for Windows 10/11, macOS, Linux, Android, and iPad.

Forked from [thanhlev/keyboard_mouse_emulate_on_raspberry](https://github.com/thanhlev/keyboard_mouse_emulate_on_raspberry) with added Windows 10/11 support.

## What's different from the original

- Auto-pairing without PIN code (SSP "Just Works" agent)
- Windows 10/11 compatibility (audio profile rejection, correct device class)
- No `pybluez` dependency (uses raw `socket.BTPROTO_L2CAP`)
- Single process handles both pairing and HID serving
- Can run as a systemd service (auto-start on boot)
- Human-like mouse simulation (movements, clicks, scrolling)
- GPIO button to toggle simulation + ACT LED status indicator

## Setup

### Step 1: Install dependencies

```
sudo ./setup.sh
```

This installs BlueZ, Python packages, configures D-BUS permissions, and disables Bluetooth audio plugins (required for Windows compatibility).

### Step 2: Configure (optional)

Edit `config.ini`:

```ini
[device]
name = <your-device-name>

[mouse]
# Set to true if Windows has "swap mouse buttons" enabled
swap_buttons = false

[simulation]
# Set to true to start the simulation automatically at boot
auto_start = false
# Select legacy (default) or personalized, with a path to a derived profile
algorithm = legacy
profile_path =
# Personalized rest before each action, in seconds
pause_mean_seconds = 5
pause_stddev_seconds = 2
# Logical movement area (relative counts), centered at the assumed screen center
area_width = 600
area_height = 300
# Local-time window for simulation; end is exclusive
allowed_start_time = 08:00
allowed_end_time = 20:00
# Total simulation time per window, in hours
max_hours = 8
```

The Bluetooth name is read when `raspicontrol` starts. After changing it,
restart the service:

```
sudo systemctl restart raspicontrol
```

Simulation movement and limit settings are read on start. After changing them,
restart the GPIO service and, if running, the simulation:

```
sudo systemctl restart raspicontrol-gpio
sudo systemctl try-restart raspicontrol-sim
```

The `auto_start` setting is read at boot; changing it takes effect on the next
boot and does not start or stop a simulation that is already running.

### Step 3: Start the server

**Option A — Run manually:**
```
sudo python3 server/btk_server.py
```

**Option B — Install as systemd services (auto-start on boot):**
```
sudo ./install_service.sh
```

This installs these services:
- `raspicontrol` — Bluetooth HID server (pairing + input)
- `raspicontrol-sim` — mouse simulation (started manually by default)
- `raspicontrol-sim-autostart` — checks whether to start the simulation at boot
- `raspicontrol-gpio` — GPIO button + ACT LED control

After updating an existing installation, rerun `sudo ./install_service.sh` to
replace the old simulation boot configuration. This does not stop a simulation
that is already running.

### Step 4: Pair a host device (one-time)

On your host: **Settings → Bluetooth & devices → Add device** → find the device name → click to pair.

The device will pair automatically without a PIN.

### Step 5: Send input (after pairing)

**Keyboard (physical):**
```
./keyboard/kb_client.py
```

**Keyboard (send string programmatically):**
```
./keyboard/send_string.py "hello world"
```

**Mouse (physical USB mouse forwarded via Bluetooth):**
```
./mouse/mouse_client.py
```

**Mouse (programmatic):**
```
./mouse/mouse_emulate.py 0 10 0 0
```
Arguments: `[button_bitmask] [dx] [dy] [dz]`

## Mouse simulation

`mouse/mouse_simulate.py` generates mouse activity to keep the host machine active.
The default `legacy` algorithm simulates reading a web page:

1. **Reading phase** — scrolls down, moves cursor, clicks (15–40 actions with natural pauses)
2. **Return to top** — fast scroll up (simulating going back to the top of the page)
3. **Repeat**

Movement is modeled within a configurable Pi-side rectangle (`area_width` ×
`area_height` in `config.ini`), centered on an assumed screen center. Near
its edges, the legacy algorithm slows down and steers back toward the center.
The Pi sends relative input and cannot see the host cursor, so this is not a
guarantee of actual on-screen position or click location: pointer settings,
rounding and manual movement can cause drift. Clicks can activate real controls.
Both algorithms keep emitted steps within the Pi-side boundary and track the
relative deltas sent rather than assuming a requested target was reached.
Personalized movement balances horizontal and vertical directions by reflecting
paths and chooses the valid path closest to the logical center near edges. If
the estimated position is outside, it prioritizes recovery toward the window
and uses a corrective move if no recorded path can help. This reduces logical
drift but does not confine the host cursor.

An optional `personalized` algorithm uses a locally derived profile with
recorded movement templates instead.
See [profiling/README.md](profiling/README.md) for recording on a separate
Windows computer, profile generation, offline comparison and configuration.
The profile and recordings may be sensitive behavioral data. Similarity to
recordings from a different machine cannot guarantee a match on the host.

Personalized actions use the profile's move, click and scroll counts and
transitions; the move/non-move ratio therefore depends on the recording. The
simulator logs the training counts at startup and actual action counts during
operation. The running counts are accumulated for the day, including previous
simulation sessions. Before each personalized action it rests for a normally
distributed duration with configured `pause_mean_seconds` and `pause_stddev_seconds`
(defaults 5 and 2). Negative samples are redrawn, so the resulting mean and
standard deviation may differ from the configured parameters. The mean must be
greater than 0 and at most 86400 seconds; the standard deviation must be between
0 and 86400 seconds. A zero standard deviation gives a fixed pause. These
settings do not affect legacy mode.

Simulation can run only between `allowed_start_time` (inclusive) and `allowed_end_time`
(exclusive), using the Raspberry Pi's local clock. A window may cross midnight
(for example, `20:00` to `08:00`); the times must differ. `max_hours` is a
positive number, and limits the total running time across all starts in that
window. The budget resets at the next `allowed_start_time`. Simulation stops at
either limit and does not automatically resume when allowed again; the HID
server continues running. Set `auto_start = true` to attempt to start it at boot;
the same limits still apply. A correct system clock is required.

The budget is stored in `/var/lib/raspicontrol/simulation-limit.json` and
survives service and system restarts. Only one simulation can run at a time.
The budget is checkpointed every five minutes and on a clean stop. After an
unexpected termination, up to five minutes of reserved time may count
against the budget. Manual simulation runs must have permission to access this
shared state (for example, run them with `sudo`). Invalid settings or an
unreadable state file prevent simulation from running.

Statistics are logged every minute:
```
[3m00s] moves=42 clicks=18 scrolls=12 pos=(985,527)
```
Daily accumulated statistics are saved to
`/var/lib/raspicontrol/raspicontrol-sim-stats.json`. Existing statistics at the
old `/var/tmp` location are not imported.

Simulation process starts, stops and failures are appended to
`/var/lib/raspicontrol/simulation.log`, including for direct runs. Each line is
a JSON record with a local timestamp (including UTC offset), event (`start`,
`stop`, or `failure`), process ID, and an optional reason. A `start` records an
attempt, even if initialization or a simulation limit prevents it from running.
Failures include uncaught initialization, runtime and cleanup errors; recovered
errors are not termination events. Log write errors are reported to stderr.
An uncatchable termination (such as `SIGKILL` or power loss) cannot append a
stop or failure record, so a start without a matching final event may remain.
The log is retained across restarts and requires access to the shared state
directory, just like the simulation budget.

### Starting and stopping the simulation

If installed as a service, start or stop it with:

```
sudo systemctl start raspicontrol-sim
sudo systemctl stop raspicontrol-sim
```

Alternatively, press the GPIO button to toggle the service. Stopping or
restarting it does not reset the daily time budget, and starting it outside
the allowed window or after the budget is exhausted will not keep it running.
By default, the simulation stays off after boot until manually started. The HID
server remains running.

To run the simulator directly instead, first stop the simulation service if
it is installed, then run:

```
sudo python3 mouse/mouse_simulate.py
```

Press **Ctrl+C** to stop it. The same time limits apply.

## GPIO button + LED

Connect a momentary button between **GPIO 17** (pin 11) and **GND** (pin 9).

- **Press button** → toggle mouse simulation on/off
- **Green LED quick blink** → simulation is running
- **Green and red LEDs flash three times** → simulation is blocked by a limit or a state-file error
- **Green LED off** → simulation is stopped and may be started
- **Green LED solid while holding** → hold for 5 seconds to shut down the Pi

The HID server runs independently and is not affected by the button.
On a Raspberry Pi 4, the red power LED is controlled only while the simulation
is blocked; its previous trigger is restored when the block clears or the
GPIO service stops. While controlled, it cannot show its normal power or
undervoltage indication. If the red LED is unavailable, the green LED still
flashes and the GPIO service logs the error.

## Re-pairing

If pairing fails or you need to pair a different device:

1. Remove old pairing from RPi:
   ```
   sudo ./unpair.sh
   ```
2. Remove the device from your host (Windows: Bluetooth settings → Remove device)
3. If running as a service, restart it: `sudo systemctl restart raspicontrol`
4. Pair again from your host (the server is always ready for new pairings)

## Service management

After installing with `install_service.sh`:

```
sudo systemctl status raspicontrol         # HID server status
sudo systemctl status raspicontrol-sim     # mouse simulation status
sudo systemctl status raspicontrol-sim-autostart # boot startup status
sudo systemctl status raspicontrol-gpio    # GPIO control status
sudo journalctl -u raspicontrol -f         # server logs
sudo journalctl -u raspicontrol-sim -f     # simulation logs
```

## Uninstall

```
sudo ./uninstall.sh
```

This removes all four systemd services, restores the ACT LED, removes D-BUS config, Bluetooth noplugin settings, and all pairings. Installed packages are kept — remove manually if needed.

## Bluetooth service configuration

`setup.sh` configures bluetoothd via a systemd drop-in (`/etc/systemd/system/bluetooth.service.d/raspibt.conf`):
```
--compat --noplugin=sap,input,audio,a2dp,avrcp,network,hfp,hsp
```

This prevents Windows from detecting the Raspberry Pi as a microphone/audio device. To restore default Bluetooth behavior, run `uninstall.sh`.

## Background reading

- [Make Raspberry Pi3 as an emulator bluetooth keyboard](https://thanhle.me/make-raspberry-pi3-as-an-emulator-bluetooth-keyboard/)
- [Emulate Bluetooth mouse with Raspberry Pi](https://thanhle.me/emulate-bluetooth-mouse-with-raspberry-pi/)
