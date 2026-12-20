# Web remote (layer 3, an example)

A phone-friendly page for the fireplace, with live status and an optional camera snapshot. It's served only inside
your own [Tailscale](https://tailscale.com) network (a tailnet), so it works from anywhere your phone or laptop
has internet, with no open ports on your router.

This is how the author uses the project, included as a worked example of building on the
[control service](control-service.md). It assumes you've finished [setup §6](setup.md#6-install-the-control-service).

| Contents | |
|---|---|
| [How it works](#how-it-works) | The path from your phone to the fireplace, and what protects it |
| [1. Create a tailnet](#1-create-a-tailnet) | A Tailscale account and an access policy |
| [2. Add the Pi to the tailnet](#2-add-the-pi-to-the-tailnet) | Tailscale on the Pi, tagged and without key expiry |
| [3. Allow your login](#3-allow-your-login) | Who may use the page |
| [4. Optional: add a camera](#4-optional-add-a-camera) | A USB camera snapshot on the page |
| [5. Publish the page](#5-publish-the-page) | `tailscale serve`, then open it |
| [Using the page](#using-the-page) | The controls and what they do |
| [Troubleshooting](#troubleshooting) | Common problems |
| [Credits](#credits) | The tools it uses |

## How it works

```
  Phone or laptop, signed in to your tailnet
        |
        |  HTTPS to https://smartfire.<your-tailnet>.ts.net
        v
  tailscale serve (on the Pi)  ------  adds the signed-in user's Tailscale login to each request
        |
        |  Unix socket /run/smartfire-web/web.sock
        v
  smartfire-web  ----------------  checks the login against allowed_logins
        |              \
        |               \  http://127.0.0.1:8081 (snapshot)
        |                v
        |             smartfire-camera (µStreamer, optional)
        |
        |  command socket
        v
  smartfire-radiod  -->  radio  -->  fireplace
```

| Protection | How |
|---|---|
| No open ports | Tailscale connects out from the Pi. Nothing on your router is forwarded. |
| Only your tailnet | The page is published with `tailscale serve`, which is reachable only from devices in your tailnet. |
| Only allowed people | Tailscale tells the page who is signed in. Logins not listed in `allowed_logins` are refused. |
| No cross-site commands | Commands must come from the page itself; requests from other sites are refused. |
| No hardware access | `smartfire-web` runs as its own user. It can only send commands to the control service, which applies its rules and fail-safes. |
| A record | Every command is logged with the Tailscale login of the person who sent it. |

## 1. Create a tailnet

The free Personal plan is enough.

1. Sign in to the admin console at [console.tailscale.com](https://console.tailscale.com) with a personal account (Google, Apple, Microsoft or
   GitHub). The first sign-in creates your tailnet. Turn on multi-factor authentication for that account: it
   controls who can reach your fireplace.
2. In the admin console, under **DNS**, turn on **MagicDNS** and **HTTPS certificates**. The page needs both. Your
   tailnet's name appears in public certificate logs, so avoid personal details in device names.
3. Under **Access controls**, set a policy that lets your devices reach only the Pi's web page. For a tailnet used
   only for this, with one account on all your devices:

   ```json
   {
     "tagOwners": {"tag:smartfire-pi": ["autogroup:admin"]},
     "grants": [
       {"src": ["autogroup:member"], "dst": ["tag:smartfire-pi"], "ip": ["tcp:443"]}
     ],
     "tests": [
       {"src": "you@example.com", "accept": ["tag:smartfire-pi:443"],
        "deny": ["tag:smartfire-pi:22", "tag:smartfire-pi:8080", "tag:smartfire-pi:8081"]}
     ]
   }
   ```

   Replace `you@example.com` with your Tailscale login. The tests confirm the page is reachable and SSH and the
   local ports aren't. If your tailnet has other devices, merge these entries into your existing policy instead of
   replacing it, and remove any broader rule that also lets devices reach the Pi.
   [deploy/tailscale-acl.example.hujson](../deploy/tailscale-acl.example.hujson) has a variant with a group of
   several people.

**Check:** the policy saves, and its tests pass.

## 2. Add the Pi to the tailnet

1. On the Pi, install Tailscale from its package repository, following the instructions for
   [Debian trixie](https://pkgs.tailscale.com/stable/#debian-trixie) (the base of the tested Raspberry Pi OS), then
   sign in:

   ```sh
   sudo tailscale up
   ```

   Open the URL it prints and sign in. Keep that URL private. Leave Tailscale SSH off (the default); you keep your
   normal SSH access on your home network.
2. In the admin console, under **Machines**, give the Pi the tag `tag:smartfire-pi`, and check that key expiry is
   disabled for it, so it stays connected without a periodic sign-in.
3. Install Tailscale on your phone and laptop and sign in with the same account.

**Check:** `tailscale status` on the Pi lists your devices, and the Pi shows the tag in the admin console.

## 3. Allow your login

Edit the web remote's settings with `sudoedit /etc/smartfire/web.toml`:

```toml
socket = "/run/smartfire/command.sock"
unix_socket = "/run/smartfire-web/web.sock"
allowed_logins = ["you@example.com"]   # exact Tailscale login names
```

Then enable it (in case you turned it off during setup) and restart it:

```sh
sudo systemctl enable smartfire-web
sudo systemctl restart smartfire-web
```

**Check:** `systemctl is-active smartfire-web` prints `active`.

## 4. Optional: add a camera

Tested with a USB action camera in its webcam ("PC cam") mode. Any USB camera that offers 1280×720 MJPEG should work.
The page shows snapshots only: no audio, no recording.

1. Install the streamer and check the camera:

   ```sh
   sudo apt install -y ustreamer v4l-utils curl
   v4l2-ctl -d /dev/video0 --list-formats-ext     # look for MJPG at 1280x720
   ```

2. Reinstall with the camera service, and start it:

   ```sh
   cd ~/smartfire && sudo bash deploy/install.sh --camera
   sudo systemctl start smartfire-camera
   ```

3. Add the camera to `/etc/smartfire/web.toml`, then `sudo systemctl restart smartfire-web`:

   ```toml
   camera_url = "http://127.0.0.1:8081"
   ```

| Tip | Why |
|---|---|
| **Keep the camera and its cable away from the CC1101** | A USB camera next to the module blocked its transmissions in testing |
| Check what's in the frame | Anyone you allow sees the snapshot |
| Some action cameras need their webcam mode chosen after every power-up | The tested one did. A plain USB webcam avoids this |

**Check:** `curl -fsS http://127.0.0.1:8081/state` on the Pi shows the source online.

## 5. Publish the page

```sh
sudo tailscale serve --bg --https=443 unix:/run/smartfire-web/web.sock
tailscale serve status
```

If it asks you to enable HTTPS, follow the link. The setting persists across reboots.

**Check:** `tailscale serve status` shows `https://smartfire.<your-tailnet>.ts.net (tailnet only)` proxying to the
socket. Open that address on your phone: the status line says **Connected** within a couple of seconds.

## Using the page

| Control | What it does |
|---|---|
| Status line | **Connected** when status updates are arriving, live or by polling. **Controller unavailable** if the page can't reach the service; it reconnects by itself. |
| Fireplace | The last commanded state, and how long ago it was sent. "State unknown" until the first command. |
| **OFF** | Always shown. Sends OFF. |
| **Turn on** | Tap once, then tap **Confirm turn on** between 0.4 and 6 seconds later. Sends ON at flame 6. |
| Flame, Light, Fan arrows | One level per tap. Buttons the rules wouldn't accept are disabled. |
| **Keep on** | Restarts the maximum-run timer, if you've enabled it |
| Camera | The latest snapshot. It's marked when the image is more than 5 seconds old or the camera is offline. |

- Commands go out in the order you tapped them. If one gets no reply within 15 seconds, the page says so. The command
  may still have been sent: check the fireplace.
- Every open page updates live, so a change from your phone shows on your laptop too.
- The page shows what was last commanded, not what the fireplace is doing. Use the camera, or your eyes.

## Troubleshooting

| Symptom | Likely cause | What to do |
|---|---|---|
| The address doesn't load | The device isn't signed in to your tailnet, or Serve isn't running | Check Tailscale on the device; run `tailscale serve status` on the Pi |
| "Login is not allowed" | Your login isn't in `allowed_logins` | Add the exact login shown in the Tailscale app, then restart `smartfire-web` |
| "Tailscale identity required" | The request didn't come through `tailscale serve` | Open the page at its `ts.net` address |
| "Same-origin command required" | A proxy in between changed the request headers | Open the page directly at its `ts.net` address |
| Status stays at **Connecting** | Live updates are blocked on the way | The page falls back to polling; if it never connects, check `journalctl -u smartfire-web` |
| **Controller unavailable** | The control service is stopped or restarting | `sudo systemctl status smartfire-radiod` |
| Camera shows offline | The camera is unplugged, or in the wrong mode | Reconnect it or choose its webcam mode; the page recovers by itself |
| Commands sent, no beep | Interference or distance | Move USB cameras and cables away from the module |

## Credits

| Credit | For |
|---|---|
| [Tailscale](https://tailscale.com) (client licensed BSD-3-Clause) | The private network and `tailscale serve` |
| [µStreamer](https://github.com/pikvm/ustreamer), from the PiKVM project (GPL-3.0) | The camera snapshots |

Both run as separately installed programs. This project isn't affiliated with either.
