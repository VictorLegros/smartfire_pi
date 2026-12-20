# SmartFire Pi

Control a SIT Proflame 2 gas fireplace from a Raspberry Pi and a CC1101 radio module. The Pi acts as a second
remote: it learns your handheld remote's identity over the air, then sends the same radio commands the remote
does.

- **No changes to the fireplace:** it works entirely over the air, like a second handheld remote. The receiver,
  control board, wiring and gas valve are never opened or touched, so the appliance's own safety systems work as
  before. Remove the Pi and nothing about the fireplace has changed.
- **About $60 of hardware:** a Raspberry Pi, a CC1101 module and eight jumper wires.
- **No subscription:** local control runs entirely on the Pi. Remote access is optional and uses a free Tailscale
  account.
- **Three layers you can use separately:** a Python driver, a local control service, and an example web remote for
  a phone or laptop.

> **This software operates a gas appliance.** Read [Safety](#safety) before you wire anything. It is provided
> without warranty, and you are responsible for how you use it.

This is a fork of [johnellinwood/smartfire](https://github.com/johnellinwood/smartfire), whose reverse engineering
of the Proflame 2 protocol it builds on. See [Credits](#credits-and-license).

## Contents

| Section | What it covers |
|---|---|
| [Why radio, and not wiring](#why-radio-and-not-wiring) | No changes to the appliance |
| [How it fits together](#how-it-fits-together) | The three layers and the interfaces between them |
| [Safety](#safety) | What this does and doesn't do, and what you need to watch |
| [Hardware](#hardware) | Parts, the tested configuration, wiring and the first power-up |
| [Getting started](#getting-started) | The setup steps at a glance, with links to the full guides |
| [Building on it](#building-on-it) | Using the driver or the control service from your own code |
| [Repository layout](#repository-layout) | Where everything lives |
| [Development](#development) | Tests, linting and the radio simulator |
| [Protocol](#protocol) | A summary of the Proflame 2 radio protocol |
| [Credits and license](#credits-and-license) | Upstream work, references and the GPL |

## Why radio, and not wiring

A gas fireplace has household power, a gas valve and its own safety controls, and it can cost several thousand
dollars. Many people don't want to open one up. This project doesn't: the Pi sends the same radio signal as the
handheld remote, and the fireplace treats it as another remote.

| Approach | Changes to the appliance | Notes |
|---|---|---|
| **Radio, like this project** | None | Works with the existing receiver. The receiver keeps every decision it makes today. |
| Wiring a relay or controller into the receiver or its switch terminals | Opens the appliance and adds wiring | Needs electrical work near gas controls, and may affect the warranty |
| The manufacturer's Wi-Fi module | Adds a vendor module | A commercial option, with its own app and account |

## How it fits together

```
  Phone or laptop browser
        |
        |  HTTPS, inside your Tailscale network only
        v
 +------------------------------------------------------------ Raspberry Pi ---+
 |                                                                            |
 |   tailscale serve                                                          |
 |        |  Unix socket                                                      |
 |        v                                                                   |
 |   smartfire-web ------------------------------> smartfire-camera           |
 |   (3) example web remote        snapshot        (optional, µStreamer)      |
 |        |                                                                   |
 |        |  command socket, JSON lines                                       |
 |        v                                                                   |
 |   smartfire-radiod  <---------------------------  smartfire-ctl            |
 |   (2) control service: rules, fail-safes,         (local command line)     |
 |       audit log; the only program that                                     |
 |       uses the radio                                                       |
 |        |                                                                   |
 |        |  Python: Fireplace.send(state)                                    |
 |        v                                                                   |
 |   smartfire                                                                |
 |   (1) driver: Proflame 2 protocol, CC1101                                  |
 |       driver, bring-up tool                                                |
 |        |                                                                   |
 +--------|-------------------------------------------------------------------+
          |  SPI and two GPIO lines
          v
    CC1101 module  ~~~~~~~~ 315 MHz ~~~~~~~~>  Proflame 2 receiver (in the fireplace)
```

| Layer | Code | What it gives you | Its interface | Guide |
|---|---|---|---|---|
| 1 · Driver | `src/smartfire/` | Protocol encoder and decoder, CC1101 driver, remote learning, a staged bring-up tool with diagnostics, a radio simulator | Python: `Fireplace.open()`, `send(state)`, `self_test()` | [Setup guide](docs/setup.md) |
| 2 · Control service | `src/smartfire_service/` (daemon, policy, `ctl`) | A daemon that owns the radio, accepts only remote-like commands, sends OFF if the internet drops, and logs every command | A local Unix socket with newline-delimited JSON, and the `smartfire-ctl` command | [Control service](docs/control-service.md) |
| 3 · Web remote (example) | `src/smartfire_service/web/`, `deploy/` | A phone-friendly page with live status and an optional camera snapshot, served only to your Tailscale network | HTTPS through `tailscale serve` | [Web remote](docs/web-remote.md) |

Each layer uses only the one below it, through the interface in the table. Most people building their own
integration, such as a Home Assistant bridge, will want layer 2: it keeps the rules and fail-safes in one place.
Layer 3 is how the author uses it, included as a worked example.

## Safety

| Topic | What to know |
|---|---|
| **What it is** | A remote control, nothing more. It sends the same commands as the handheld remote. The fireplace's own safety systems (flame sensing, ignition, gas valve, thermal cut-offs) stay in charge, and nothing in the appliance is modified. |
| **No confirmation** | The receiver beeps when its state changes, but it sends nothing back over the radio. The software can't know whether a command was heard. Watch, listen, or use a camera, just as you would with the handheld remote. |
| **One remote at a time** | Take the batteries out of the handheld remote while the Pi is in control. The remote re-sends its last state several minutes after its last use, which can undo a command or relight the fire. |
| **Remote use** | Use a working CO alarm, keep the fireplace serviced, and follow its manufacturer's guidance. The control service sends OFF if the Pi loses the internet for a set time (30 minutes by default), and can also send OFF after a maximum run time. Check the result at the fireplace or on a camera. These are conveniences, not safety systems: a power cut or crash leaves the fireplace in its last state. |
| **Radio rules** | The Pi transmits near 315 MHz under the US FCC Part 15 rules for low-power devices. It sends short bursts only for commands and fail-safe OFFs, at −10 dBm by default. Use the lowest power that works. Rules differ in other countries. |
| **No warranty** | Provided as is under the GPL-3.0, without warranty of any kind. Not affiliated with or endorsed by SIT, Proflame or any fireplace manufacturer. |

## Hardware

### What you need

- A Raspberry Pi (tested: Raspberry Pi 3 Model B+)
- A CC1101 module with an antenna (tested: see below)
- 8 female-to-female jumper (Dupont) wires

Recommended for a safe first power-up and for troubleshooting:

- A multimeter
- A few resistors between 47 and 100 Ω, 1/4 W (see [First power-up](#first-power-up))
- A small breadboard, to put the resistor in the VCC line without soldering

### Tested configuration

| Part | Tested with |
|---|---|
| Computer | Raspberry Pi 3 Model B+, Raspberry Pi OS Lite (64-bit, Debian 13 "trixie"), Python 3.13 |
| Radio | Blue "CC1101 V2.0 433M" module: 8-pin header labeled by number only, 26 MHz crystal, SMA connector, with the antenna supplied with it |
| Fireplace | SIT Proflame 2 receiver and its handheld remote (314.925 MHz measured) |
| Range | About 1.5 m from the receiver, at −10 dBm (the default transmit power) |

The module is sold for 433 MHz but works at the Proflame's 315 MHz at this distance. A module tuned
for 315 MHz should give more range.

### Wiring

All eight wires go to one 2×4 block of the Pi's 40-pin header, pins 17 to 24. With the Pi viewed
from above, the header along the top edge and the USB and Ethernet ports on the right (`#` = used):

```
             pins 2 and 4: 5 V, never connect
             |  |
 edge row    o  o  o  o  o  o  o  o  #  #  #  #  o  o  o  o  o  o  o  o
 inner row   o  o  o  o  o  o  o  o  #  #  #  #  o  o  o  o  o  o  o  o   USB and
             |                       |        |                           Ethernet ports
             pin 1                   pin 17   pin 23
```

The connections, laid out as the block looks from above:

```
 CC1101 module            Raspberry Pi header            CC1101 module
 pin  signal   wire     signal  pin  pin signal     wire     signal pin

   2  VCC  --- red ---- 3.3 V  [17] [18] GPIO24 --- gray --- GDO0    3
   6  MOSI --- blue --- GPIO10 [19] [20] GND    -- black --- GND     1
   7  MISO -- green --- GPIO9  [21] [22] GPIO25 -- white --- GDO2    8
   5  SCK  -- purple -- GPIO11 [23] [24] GPIO8  -- yellow -- CSN     4
```

| Module pin | Signal | Wire | Pi pin | Pi signal | Purpose |
|---|---|---|---|---|---|
| 1 | GND | black | 20 | Ground | |
| 2 | VCC | red | 17 | 3.3 V | Power |
| 3 | GDO0 | gray | 18 | GPIO24 | Status line, used by the wiring checks |
| 4 | CSN | yellow | 24 | GPIO8 (SPI0 CE0) | SPI chip select |
| 5 | SCK | purple | 23 | GPIO11 (SPI0 SCLK) | SPI clock |
| 6 | MOSI | blue | 19 | GPIO10 (SPI0 MOSI) | SPI data to the module |
| 7 | MISO | green | 21 | GPIO9 (SPI0 MISO) | SPI data from the module |
| 8 | GDO2 | white | 22 | GPIO25 | Status line, used by the wiring checks |

- **Check your module's pin numbers.** CC1101 boards differ in pin order, and many are labeled only
  by number. On the tested board, pin 1 (the square pad) is GND: it has continuity to the antenna
  connector's outer body. Find GND and VCC on your board before powering it; a swapped VCC and GND
  is the easiest mistake to make.
- **3.3 V only.** Never connect the module to Pi pins 2 or 4 (5 V). The Pi's GPIO is 3.3 V, so no
  level shifting is needed.
- **Wire colors** are the ones used in the tested build. Red and black follow the usual power and
  ground convention; the signal colors follow one common hobbyist scheme, not a standard. Wire by
  pin number, and check each wire end to end.
- **Software defaults** match this wiring: SPI0 with CE0 (`/dev/spidev0.0`), GDO0 on GPIO24, GDO2 on
  GPIO25. A different wiring goes in the config file's `[wiring]` section.
- **Keep USB cameras away from the module.** A USB camera next to the CC1101 blocked its
  transmissions in testing.

### First power-up

Power a new module for the first time through a resistor in series with VCC (module pin 2 to Pi
pin 17), for example on a breadboard. A value from **47 to 100 Ω** limits the current to 33–70 mA
if something is wrong, little enough for the Pi's 3.3 V supply, while a healthy module (about 2 mA at
idle) still gets nearly the full 3.3 V and powers on normally.

1. Do this before enabling SPI on the Pi, so the Pi isn't driving the signal lines yet.
2. Power on and measure the voltage across the resistor. Divide by the resistance for the current:
   about 2 mA (0.1 V across 51 Ω) is healthy. 10 mA or more (0.5 V or more across 51 Ω) means VCC and
   GND are swapped or the module is faulty: power off at once and recheck the wiring.
3. Power off, replace the resistor with a direct wire, then enable SPI. Don't run the radio with the
   resistor in place: the drop across it grows with the radio's current and starves the module.

Then run the bring-up tool's receive-only `platform`, `spi` and `gdo` stages, which check the
wiring before anything transmits.

## Getting started

The [setup guide](docs/setup.md) walks through layers 1 and 2. The [web remote guide](docs/web-remote.md) adds
layer 3. Each step ends with a check, and nothing transmits until step 5.

| Step | What you do | Transmits? | Guide |
|---|---|---|---|
| 1 | Prepare the Pi: Raspberry Pi OS Lite (64-bit), SSH, SPI | No | [Setup §1](docs/setup.md#1-prepare-the-pi) |
| 2 | Wire the module, first power-up through a resistor | No | [Setup §2](docs/setup.md#2-wire-the-module) |
| 3 | Install the driver and run the wiring checks | No | [Setup §3](docs/setup.md#3-install-the-driver-and-check-the-wiring) |
| 4 | Find your remote's frequency and learn its identity | No | [Setup §4](docs/setup.md#4-learn-your-remote) |
| 5 | First transmissions, with you at the fireplace | **Yes** | [Setup §5](docs/setup.md#5-first-transmissions) |
| 6 | Install the control service | On command | [Setup §6](docs/setup.md#6-install-the-control-service) |
| 7 | Optional: the web remote over Tailscale, and a camera | On command | [Web remote](docs/web-remote.md) |

## Building on it

**From Python (layer 1).** The driver sends exactly the state you give it. It has no rules or fail-safes of its
own, so code that uses it directly owns those decisions.

```python
from smartfire import Fireplace, FireplaceState, load_config, load_record

config = load_config()   # ~/.config/smartfire/config.toml; a missing file means the defaults
record = load_record()   # the profile saved by the learn stage
with Fireplace.open(config, record) as fireplace:
    result = fireplace.send(FireplaceState(power=True, flame=3))
    print(result.sent, result.airtime_s)
```

Only one program may use the radio at a time. `Fireplace.open` takes a shared lock that `deploy/install.sh` sets
up, so stop `smartfire-radiod` first. Pass `simulate=True` to try it without hardware.

**From scripts or other programs (layer 2).** Talk to the control service, which applies the rules, runs the
fail-safes and keeps the audit log. The installer puts the command in `/opt/smartfire/venv/bin/`:

```sh
smartfire-ctl state            # the last commanded state and any radio fault (--json adds the fail-safe timers)
smartfire-ctl on               # flame 6, like the remote's ON button
smartfire-ctl step flame down  # one level, like an arrow press
smartfire-ctl off
```

Anything that can open the socket can do the same with one line of JSON. The
[control service guide](docs/control-service.md#the-command-socket) documents the protocol.

**Smart-home platforms.** Alexa and Google Home are usually reached through a hub such as Home Assistant. A
bridge from a hub to the command socket would be the natural route. None is included or tested here. If you build
one that listens on the network, put authentication in front of it, as the web remote does.

## Repository layout

```
src/smartfire/              layer 1: the driver
  proflame2/                  protocol: frame layout, codec, decoder, remote learning
  cc1101/                     CC1101 registers, settings and driver
  bus/                        SPI and GPIO access (spidev, libgpiod)
  radio/                      the radio interface used by everything above
  simulation/                 simulated CC1101 and GPIO, with fault injection
  bringup/                    the staged bring-up tool and its command line (`smartfire`)
  fireplace.py                the driver interface used by layer 2
src/smartfire_service/      layers 2 and 3
  policy/                     the command rules (pure functions)
  daemon/                     the control service (`smartfire-radiod`)
  ctl.py                      the local command line (`smartfire-ctl`)
  web/                        the example web remote (`smartfire-web`) and its page
deploy/                     systemd units, install script, example configs, Tailscale policy example
tests/                      unit, simulator and golden tests; no real remote identities
docs/                       setup, control service, web remote and protocol guides
smartfire_controller/       upstream's original controller (Python 2, YardStick One); not used here
alexa_smart_home/           upstream's unfinished Alexa skill; not used here
```

## Development

Everything except the radio hardware runs and tests on macOS or Linux, against the simulator. Python 3.11 or
newer; the runtime uses only the standard library.

```sh
python3 -m venv .venv
.venv/bin/pip install -e '.[dev]'
.venv/bin/pytest -q                                 # unit, simulator and golden tests
.venv/bin/ruff check src tests && .venv/bin/ruff format --check src tests
.venv/bin/mypy --strict src
.venv/bin/smartfire ladder --sim                    # rehearse the bring-up checks
.venv/bin/smartfire diag spi --sim miso_open        # ... with an injected wiring fault
```

`smartfire sim-faults` lists the faults the simulator can inject.

## Protocol

The Proflame 2 remote sends on-off keyed bursts near 315 MHz at 2400 chips per second. Each burst repeats one
182-chip packet five times. A packet holds seven 13-bit words: three identify the remote, two carry the whole
fireplace state (power, flame, fan, light, and the optional front burner, auxiliary outlet, pilot mode and
thermostat bits), and two are error-detection words computed from the state with constants unique to each
remote. Because every command carries the full state, the receiver simply adopts the last one it hears.

[docs/protocol.md](docs/protocol.md) has the full description, with corrections from testing on a real remote.

## Credits and license

| Credit | For |
|---|---|
| [johnellinwood/smartfire](https://github.com/johnellinwood/smartfire) | The original reverse engineering of the Proflame 2 protocol, its encoder, and the first controller. Their code stays in `smartfire_controller/` and `alexa_smart_home/`. |
| [jeffgregx2/HACS-Proflame2](https://github.com/jeffgregx2/HACS-Proflame2) | CC1101 register values and protocol observations used as a reference. If you use Home Assistant, its integration (with a LilyGO T-Embed CC1101 or a YardStick One) is an alternative. |
| [Zaitronics CC1101 guide](https://zaitronics.com.au/blogs/guides/cc1101-guide-instruction-manual), Tinytronics | The CC1101 module pinout used in [Wiring](#wiring) |

Licensed under the [GNU General Public License v3.0](LICENSE.txt). This README was rewritten in December 2026 for the
Raspberry Pi version; the original protocol description is preserved, with corrections, in
[docs/protocol.md](docs/protocol.md). SIT, Proflame, Raspberry Pi and Texas Instruments are trademarks of their
owners, named here only to describe compatibility.
