# Setup guide: the driver and the control service

This guide takes a blank SD card to a fireplace you can control from the Pi's command line, through layers 1 and 2
(see [How it fits together](../README.md#how-it-fits-together)). The optional web remote is in
[web-remote.md](web-remote.md).

| Section | Result | Transmits? |
|---|---|---|
| [1. Prepare the Pi](#1-prepare-the-pi) | The Pi boots and you can log in over SSH | No |
| [2. Wire the module](#2-wire-the-module) | The module is wired and draws a healthy current | No |
| [3. Install the driver and check the wiring](#3-install-the-driver-and-check-the-wiring) | The radio passes the wiring and configuration checks | No |
| [4. Learn your remote](#4-learn-your-remote) | Your remote's identity is saved on the Pi | No |
| [5. First transmissions](#5-first-transmissions) | The fireplace responds to the Pi | **Yes** |
| [6. Install the control service](#6-install-the-control-service) | The fireplace is controlled by the service, with fail-safes | On command |
| [Troubleshooting](#troubleshooting) | Common symptoms and fixes | |
| [Credits](#credits) | The work this builds on | |

**Conventions**

- Commands run on the Pi unless a step says otherwise.
- Each step ends with a **Check**. Don't move on until it holds.
- Every bring-up stage prints `RESULT: PASS`, `FAIL` or `NOT RUN`. A failure names the likely cause and the next
  check.
- Steps marked **Transmits** key the radio. Run them yourself, at the fireplace.

---

## 1. Prepare the Pi

1. On your computer, open [Raspberry Pi Imager](https://www.raspberrypi.com/software/) and choose:

   | Setting | Choice |
   |---|---|
   | Device | Your Pi model (tested: Raspberry Pi 3) |
   | Operating system | Raspberry Pi OS Lite (64-bit) |
   | Hostname | `smartfire` |
   | User | A username and password (the password is needed for `sudo`) |
   | Wireless LAN | Your Wi-Fi network and country, or use Ethernet |
   | Services | SSH on, with public-key authentication |

2. Write the card. **Don't enable SPI yet**: the first power-up in step 2 relies on the Pi leaving the radio's signal
   lines alone, which is the default on a fresh install.

**Check:** with the card in the Pi and the module not yet connected, the Pi boots and you can log in with
`ssh YOUR_USER@smartfire.local` (your username from step 1). Then power it off: `sudo poweroff`.

---

## 2. Wire the module

1. With the Pi off, wire the module as shown in [Wiring](../README.md#wiring), with a resistor in series with VCC
   for the first power-up.
2. Follow [First power-up](../README.md#first-power-up): power on and measure the voltage across the resistor.
3. Power off, and replace the resistor with a direct wire.

**Check:** about 2 mA at idle (about 0.1 V across a 51 Ω resistor), and the Pi boots normally with the module
connected directly.

---

## 3. Install the driver and check the wiring

1. Enable SPI, then reboot:

   ```sh
   sudo raspi-config nonint do_spi 0
   sudo reboot
   ```

2. Install the packages, get the code, and add a `smartfire` command:

   ```sh
   sudo apt update
   sudo apt install -y git python3-spidev python3-libgpiod
   git clone https://github.com/VictorLegros/smartfire_pi.git ~/smartfire
   mkdir -p ~/.local/bin
   printf '#!/bin/sh\nPYTHONPATH="$HOME/smartfire/src" exec python3 -m smartfire "$@"\n' > ~/.local/bin/smartfire
   chmod +x ~/.local/bin/smartfire
   ```

   Log out and back in so `~/.local/bin` is on your `PATH`.

3. Run the receive-only checks:

   ```sh
   smartfire ladder
   ```

   | Stage | What it checks | Common fixes |
   |---|---|---|
   | 0 · platform | Python version, SPI enabled, device files, group access | Enable SPI and reboot |
   | 1 · spi | The SPI link and the chip's identity | Recheck SCK, MOSI, MISO, CSN and power; try `smartfire diag spi --hz 50000` |
   | 2 · gdo | The GDO0 and GDO2 lines | Recheck those two wires; `--gdo0` and `--gdo2` select other GPIO lines |
   | 3 · configure | Radio configuration, calibration and frequency lock | Usually the module itself (crystal, power) |

**Check:** `Ladder stages 0-3 PASSED`.

---

## 4. Learn your remote

The Pi needs your remote's identity, its exact frequency and its burst timing. It gets all three by listening to
the remote. Nothing is transmitted.

**About the remote:** it's modal. The mode button cycles FLAME, FAN and LIGHT, and the arrows change the selected
item. Each change sends one burst, and the fireplace beeps. Put fresh batteries in the remote and the receiver
first: weak cells can cut bursts short.

### 4.1 Find the frequency

```sh
smartfire diag listen --sweep
```

Follow the prompts. From about 1 m away, change the light and the fan a few times. The sweep takes about 30 seconds.

**Check:** a PASS with `Proflame bursts decoded`, and a line `strongest at <frequency> MHz`. Note that frequency in
hertz (314.925 MHz is `314925000`).

### 4.2 Learn the identity

```sh
smartfire diag learn --freq 314925000    # replace with your frequency from 4.1, in hertz
```

You have 120 seconds. With the fire on:

| Press | Then |
|---|---|
| LIGHT, up | Wait for the beep |
| LIGHT, down | Wait for the beep |
| FAN, up | Wait for the beep |
| FAN, down | Wait for the beep |
| Repeat the four presses once | |
| **OFF, as the last press** | The replay check in step 5 needs the last state to be OFF |

**Check:** `profile learned`, `encoder reproduces all N captured frames bit for bit`, and the profile saved to
`~/.config/smartfire/profile.json`.

> **Keep the profile private.** It is your remote's identity: anyone with it can operate your fireplace. Don't
> share it, post it or commit it.

Don't press any remote button between learning and step 5.1.

---

## 5. First transmissions

**Transmits.** Before you start:

- [ ] You are at the fireplace, with the receiver's switch or the handheld remote within reach.
- [ ] A working CO alarm is nearby.
- [ ] You are at the Pi's console, or in an interactive SSH session (`ssh -t`; `tmux` helps).
- [ ] Each stage shows what it will send and waits for you to type `YES` exactly.

### 5.1 Check the transmit path

```sh
smartfire diag replay --transmit
```

It sends the learned OFF state back unchanged. The receiver beeps only when its state changes, so expect silence.

**Check:** the stage reports the burst sent, `TX -> IDLE` in its trace, and the airtime within tolerance. Whether
the fireplace hears the Pi is checked in 5.2.

### 5.2 Single commands

Each command stage sends one change. Light the fire with the handheld remote, then work through the table. Every
command starts with `smartfire diag command --transmit`:

| Add | Starting point | What happens |
|---|---|---|
| `--step light-up` or `--step light-down` | Fire on | The light moves one level |
| `--step fan-up` or `--step fan-down` | Fire on | The fan moves one level |
| `--step flame-down` | Fire on, flame 2 or higher | The flame drops one level |
| `--step off` | Fire on | The Pi sends OFF |
| `--step light` | Fire off, if your fireplace's light works while it's off | The light comes on, then it is restored |

For the adjustments (`-up` and `-down`):

1. The stage listens for 30 seconds. Make one light change with the handheld remote, so the Pi knows the current
   state, then take the remote's batteries out.
2. Check that the fire is still burning and that the target the stage shows is what you expect, then type `YES`.
3. Answer its questions about the beep and the change you saw. The change stays in place.

For `--step off`: after it sends, type `OFF` only once you can see the fire is out. If you say it's still on, it
tries again, up to three times in all. After that, use the receiver switch or the handheld remote.

The command stage also has a `--step flame` test that lights the fire and turns it off within 60 seconds. Some
fireplaces take longer than that to light, so skip it: step 6 lights the fire from the Pi through the control
service, with no time limit.

When you're done, make sure the fire is off, put the batteries back, and press OFF on the handheld remote so its
state matches.

**Check:** a beep and the expected change for each command.

---

## 6. Install the control service

The control service (`smartfire-radiod`) takes over the radio. It runs at boot under its own unprivileged user,
applies the [command rules](control-service.md#commands-and-rules), and sends OFF if the internet is down
for 30 minutes (adjustable).

1. Install:

   ```sh
   cd ~/smartfire
   sudo apt install -y python3-venv python3-setuptools python3-wheel
   sudo bash deploy/install.sh --profile "$HOME/.config/smartfire/profile.json"
   ```

   | It creates | Where |
   |---|---|
   | A Python environment with the code | `/opt/smartfire/venv` |
   | Service users | `smartfire` (radio), `smartfire-web` (web remote), `smartfire-camera` |
   | A private copy of your profile | `/etc/smartfire/profile.json`, readable only by the service |
   | Settings | `/etc/smartfire/radiod.toml`, `/etc/smartfire/web.toml` |
   | systemd services, enabled at boot | `smartfire-radiod`, `smartfire-web` |

   The web remote's service is installed too. With no allowed logins and no Tailscale, nothing can reach it. To
   leave it off: `sudo systemctl disable --now smartfire-web`.

2. Optional: adjust the settings with `sudoedit /etc/smartfire/radiod.toml`. For example, `turn_on_fan = 4` under
   `[policy]` sets the fan when you turn the fire on, and `window_s` under `[failsafe.connectivity]` sets the
   internet-down fail-safe's delay. All the settings are in [Configuration](control-service.md#configuration). If
   you used non-default wiring or radio settings with the bring-up tool, put them in `/etc/smartfire/config.toml`.

3. **Check at the fireplace that the fire is off, then take the handheld remote's batteries out.** From here on, the
   Pi is the remote.

4. Start the service and check it:

   ```sh
   sudo systemctl start smartfire-radiod
   sudo /opt/smartfire/venv/bin/smartfire-ctl state
   ```

   **Check:** the service is active and shows no radio fault. The state is unknown until the first command.

5. **Transmits.** Try it, at the fireplace:

   ```sh
   sudo /opt/smartfire/venv/bin/smartfire-ctl off              # the fire is already off: no beep expected
   sudo /opt/smartfire/venv/bin/smartfire-ctl on               # flame 6
   sudo /opt/smartfire/venv/bin/smartfire-ctl step flame down
   sudo /opt/smartfire/venv/bin/smartfire-ctl off
   ```

   **Check:** a beep and the expected change for each command, the fire is out at the end, and `smartfire-ctl state`
   shows commanded OFF.

**Afterwards**

| Task | How |
|---|---|
| Update the code | With the fire off: `cd ~/smartfire && git pull && sudo bash deploy/install.sh`, then `sudo systemctl restart smartfire-radiod smartfire-web` |
| Use the bring-up tool again | With the fire off, `sudo systemctl stop smartfire-radiod` first: only one program can use the radio at a time |
| Hand control back to the handheld remote | With the fire off, stop the service (stopping sends nothing), put the batteries back, and press OFF on the remote so its state matches |
| Read the command log | `sudo tail /var/lib/smartfire/audit.jsonl` |
| Run without `sudo` | Add your user to the `smartfire-cmd` group and log in again. The command is `/opt/smartfire/venv/bin/smartfire-ctl`; add that folder to your `PATH` if you like |

---

## Troubleshooting

| Symptom | Likely cause | What to do |
|---|---|---|
| The Pi won't boot with the module connected | VCC and GND swapped, or a faulty module | Power off at once. Recheck the pins, then repeat the [first power-up](../README.md#first-power-up) |
| The `spi` stage finds no chip | A wiring fault on SCK, MOSI, MISO, CSN or power | Follow the stage's next-check line. Check each wire end to end |
| `listen` hears nothing | Too far, the wrong frequency range, or weak batteries | Move closer, change batteries, use `--sweep` |
| Commands are sent but the fireplace doesn't beep | Interference near the module, or distance | Move USB cameras and their cables away from the module. Move the Pi closer to the fireplace |
| A command reports the radio is in use | Another program holds the radio | Wait for it to finish, or stop `smartfire-radiod` |
| The fire changes or relights minutes after a command | The handheld remote re-sending its last state | Take the remote's batteries out while the Pi is in control |
| The service reports a radio fault | The module lost power or its configuration | The service reconfigures it automatically. If it persists, stop the service and run `smartfire ladder` |

## Credits

| Credit | For |
|---|---|
| [johnellinwood/smartfire](https://github.com/johnellinwood/smartfire) | The original reverse engineering of the Proflame 2 protocol, which the driver implements |
| [jeffgregx2/HACS-Proflame2](https://github.com/jeffgregx2/HACS-Proflame2) | CC1101 register values and protocol observations, used as a reference |
| [Zaitronics CC1101 guide](https://zaitronics.com.au/blogs/guides/cc1101-guide-instruction-manual) and the Tinytronics CC1101 module listing | The module pinout used in [Wiring](../README.md#wiring) |
