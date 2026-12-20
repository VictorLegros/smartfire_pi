# Control service (layer 2)

`smartfire-radiod` is a small daemon that owns the radio. Everything that wants to operate the fireplace, the
`smartfire-ctl` command line, the example web remote or your own integration, sends it a command over a local
socket. The daemon applies the rules, sends the burst, records the result and runs the fail-safes.

Use this layer when you build on the project: it keeps the rules, the fail-safes and the log in one place. To
install it, see [setup §6](setup.md#6-install-the-control-service).

| Contents | |
|---|---|
| [At a glance](#at-a-glance) | Programs, files and permissions |
| [Commands and rules](#commands-and-rules) | What each command sends, and when it's refused |
| [Fail-safes](#fail-safes) | What the daemon does on its own, and what it can't know |
| [The command socket](#the-command-socket) | The protocol, for integrations |
| [smartfire-ctl](#smartfire-ctl) | The local command line |
| [Configuration](#configuration) | `/etc/smartfire/radiod.toml` |
| [Building an integration](#building-an-integration) | Guidance for bridges and front ends |
| [Credits](#credits) | The work this builds on |

## At a glance

```
  smartfire-ctl  ---+
  web remote     ---+-->  /run/smartfire/command.sock  -->  smartfire-radiod  -->  driver  -->  CC1101
  your program   ---+     (JSON lines, local only)          rules · fail-safes
                                                            state · audit log
```

| Item | Value |
|---|---|
| Program | `/opt/smartfire/venv/bin/smartfire-radiod`, systemd unit `smartfire-radiod.service` |
| Runs as | User `smartfire`, with the `spi` and `gpio` groups. It holds the radio lock while running, so no other SmartFire program can use the radio. |
| Command socket | `/run/smartfire/command.sock`, mode 0660, group `smartfire-cmd` |
| Settings | `/etc/smartfire/radiod.toml` (unknown keys and out-of-range values are rejected) |
| Remote profile | `/etc/smartfire/profile.json`, mode 0600, readable only by the service |
| Last commanded state | `/var/lib/smartfire/state.json`, written only when the state changes |
| Command log | `/var/lib/smartfire/audit.jsonl`: one line per command and per fail-safe action (who, when, what, result); successful status reads aren't logged; rotates at 1 MiB, keeps 3 |
| Radio lock | `/run/smartfire-radio/radio.lock`: one program uses the radio at a time |

The daemon never puts your remote's identity, raw frames, frequency or transmit power in a reply or a log.

## Commands and rules

The rules copy the handheld remote's power and arrow buttons: turn on, one-level flame, light and fan changes, and
off. Nothing else is accepted. There are no rate limits: like the remote, the daemon sends what you ask, and the
receiver acts on the last command it hears.

| Command | Accepted | What it sends |
|---|---|---|
| `turn_on` | Always | Power on at flame 6, like the remote's ON button. Light and fan keep their last values, or use `turn_on_light` and `turn_on_fan` if set. |
| `step` (flame, light or fan; up or down) | When the fire is commanded on and the result stays in range (flame 1–6, light and fan 0–6) | The last state with that one level changed |
| `off` | Always | Power off, the other levels kept. Sent twice, with a 2.5-second pause between the bursts. |
| `check_in` | Always | Nothing; restarts the optional maximum-run timer |
| `get_state` | Always | Nothing; returns the status |

| Refusal code | Meaning |
|---|---|
| `no_state` | Nothing has been sent yet, so there's no state to step from |
| `not_on` | The fire is commanded off; turn it on first |
| `unsupported` | This fireplace doesn't have that feature |
| `out_of_range` | The step would leave the allowed range |

**The daemon never sends power on by itself.** Only a `turn_on` or `step` request sends power on. Fail-safes only
ever send OFF.

## Fail-safes

| Fail-safe | What it does | Default |
|---|---|---|
| **Internet down** | Every 60 seconds it tries a TCP connection to a few well-known addresses. If none answers for the whole window while the fire is commanded on, it sends OFF. The window starts at the later of the turn-on and the first failed check. | On, 30 minutes |
| **Maximum run time** | Sends OFF a set time after the last `turn_on` or `check_in`. | Off; 4 hours when enabled |
| **Radio health** | Checks the radio's identity and configuration at start and every 10 minutes. On a fault it shows the fault in the status and, on the next tick, reopens the radio, which rewrites its configuration. Commands are still attempted. | On |
| **Failed OFF** | If every burst of a fail-safe OFF fails, it tries again on later ticks, up to 10 times. | On |

**What the daemon can't know**

- Whether a burst reached the receiver. There is no radio acknowledgement. The beep, a camera or your own eyes are the
  only evidence.
- The fireplace's real state after a restart. When the daemon starts, it loads the last commanded state as it was,
  and sends nothing. Timers start again from the restart.
- What happens when the Pi loses power. The fireplace stays in its last state. These fail-safes are conveniences,
  not safety systems.

## The command socket

Newline-delimited JSON over the Unix socket. Send one request per line; a connection can carry several. Lines are
limited to 4096 bytes, and an idle connection closes after 5 seconds.

**Who may connect:** root, the daemon's own user, and members of the `smartfire-cmd` group. The daemon checks the
caller's credentials on every connection, and no single user can take more than half the connection slots.

**Request**

```json
{"v": 1, "op": "step", "args": {"field": "flame", "delta": -1}, "actor": "my-script"}
```

| Field | Value |
|---|---|
| `v` | `1` |
| `op` | `get_state`, `turn_on`, `step`, `off` or `check_in` |
| `args` | For `step`: `{"field": "flame" \| "light" \| "fan", "delta": 1 \| -1}`. Otherwise `{}` or left out. |
| `actor` | A label the caller chooses, 1–128 printable characters. It's recorded in the log next to the caller's user ID, which the daemon checks itself. |

Unknown fields, wrong types or bad JSON get a `bad_request` reply. Bad input never stops the daemon.

**Reply**

```json
{"v": 1, "ok": true, "error": null, "status": {
  "state": {"power": true, "flame": 5, "light": 2, "fan": 4},
  "age_s": 12.4,
  "allowed": {"turn_on": true, "off": true, "check_in": true,
              "step": {"flame": {"up": true, "down": true},
                       "light": {"up": true, "down": true},
                       "fan": {"up": true, "down": true}}},
  "failsafe": {"connectivity": {"enabled": true, "online": true, "down_for_s": null, "off_in_s": null, "window_s": 1800},
               "max_run": {"enabled": false, "off_in_s": null}},
  "fault": null,
  "last_action": {"op": "step", "actor": "my-script", "at": "2026-12-19T20:15:03Z", "result": "sent"},
  "features": {"light": true, "fan": true, "front": false, "aux": false},
  "daemon": {"version": "0.1.0", "started_at": "2026-12-19T18:00:00Z"}}}
```

| Field | Meaning |
|---|---|
| `ok`, `error` | Whether the command succeeded; for a command that transmits, that the burst was sent. On failure, `error` is `{"code": ..., "message": ...}`. |
| `status` | In every reply, on success or failure. Empty (`{}`) in a `forbidden` reply. |
| `state` | The last commanded state, or `null` if nothing has been sent. Only the fireplace's features appear. |
| `allowed` | Which commands would be accepted now. A front end can enable its buttons from this. |
| `failsafe` | The fail-safe timers. `off_in_s` counts down while a fail-safe is about to send OFF. |
| `fault` | `radio_fault`, `off_failed`, `storage_fault`, or `null` |

Error codes, besides the refusals above: `bad_request`, `forbidden` (not allowed to connect), `send_failed` and
`off_failed` (the radio didn't confirm the burst), and `stopping` (the daemon is shutting down).

**Try it from Python** (as root or a member of `smartfire-cmd`):

```python
import json, socket

with socket.socket(socket.AF_UNIX) as sock:
    sock.connect("/run/smartfire/command.sock")
    sock.sendall(b'{"v": 1, "op": "get_state", "actor": "example"}\n')
    reply = json.loads(sock.makefile().readline())
    print(reply["status"]["state"])
```

## smartfire-ctl

| Command | Does |
|---|---|
| `smartfire-ctl state` | Shows the last commanded state and any fault. Add `--json` for the fail-safe timers. |
| `smartfire-ctl on` | `turn_on` |
| `smartfire-ctl step {flame,light,fan} {up,down}` | One level |
| `smartfire-ctl off` | `off` |
| `smartfire-ctl check-in` | Restarts the maximum-run timer |
| `--json` | Prints the full reply |
| `--socket PATH` | Uses another socket |

Commands are logged with the actor `local:<your user name>`.

## Configuration

`/etc/smartfire/radiod.toml`; edit it with `sudoedit`, then `sudo systemctl restart smartfire-radiod`. A missing
file means the defaults. [deploy/radiod.toml.example](../deploy/radiod.toml.example) lists every key.

| Key | Default | Allowed | What it does |
|---|---|---|---|
| `policy.turn_on_light` | unset | 0–6 | The light level for `turn_on`; unset keeps the last value |
| `policy.turn_on_fan` | unset | 0–6 | The fan level for `turn_on`; unset keeps the last value |
| `policy.off_repeats` | 2 | 1–3 | Bursts per `off` |
| `policy.off_repeat_spacing_s` | 2.5 | 2–5 | Seconds between them |
| `policy.off_retry_max` | 10 | 1–60 | Retries of a failed fail-safe OFF |
| `failsafe.connectivity.enabled` | true | | The internet-down fail-safe |
| `failsafe.connectivity.window_s` | 1800 | 300–604800 | How long the internet may be down while the fire is on |
| `failsafe.connectivity.probe_interval_s` | 60 | 15–600 | Seconds between checks |
| `failsafe.connectivity.probe_timeout_s` | 5 | 1–15 | Seconds per connection attempt |
| `failsafe.connectivity.hosts` | `1.1.1.1:443`, `8.8.8.8:443`, `9.9.9.9:443` | 1–5, IP addresses only | Where to check |
| `failsafe.max_run.enabled` | false | | The maximum-run fail-safe |
| `failsafe.max_run.max_run_s` | 14400 | 900–604800 | Seconds after the last `turn_on` or `check_in` |
| `radio.self_test_interval_s` | 600 | 60–3600 | Seconds between radio health checks |

The probe hosts must be IP addresses: name lookups can stall, and a stalled check counts as down.

## Building an integration

- **Talk to the socket, not the driver.** The daemon is the only program that may use the radio, and it keeps the
  rules, fail-safes and log consistent for every client.
- **Run as a member of `smartfire-cmd`,** not as root. Set `actor` to something that identifies the client or user.
- **Read `status` for display,** and use `allowed` to decide which controls to offer. Poll `get_state`, or reuse the
  status returned with each command.
- **Show uncertainty honestly.** The state is what was last commanded, not what the fireplace is doing.
- **If your integration listens on a network,** authenticate every request before it reaches the socket. The example
  web remote does this with Tailscale identities and an allowlist; see [web-remote.md](web-remote.md).

## Credits

The control service builds on the driver and on the Proflame 2 protocol work of [johnellinwood/smartfire](https://github.com/johnellinwood/smartfire). Its command rules follow the
behavior of the Proflame 2 handheld remote.
