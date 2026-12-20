# Yandex stations as voice satellites (Pulsar)

Three household speakers — one **Yandex Station Mini 2** (the one with the
clock display) and two **Yandex Station Lite** — run
[Pulsar](https://github.com/Morvex885/pulsar) instead of the stock Yandex
firmware. Each one is then two things:

- a **Home Assistant Assist satellite**: the ESPHome API on port 6053, wake
  word «Алиса», answers spoken through Home Assistant's text-to-speech;
- a **Music Assistant player**: a Sendspin client (8928 on the station, the
  server's sendspin provider is 8927), in its room's HA area, and a member of
  the «Везде» group for «включи музыку везде».

They are off-cluster LAN devices: no manifest in this repository runs them,
Flux applies nothing here, and they hold no secret of the lab. This page is
the device-side runbook, kept for a rebuild or a fourth speaker. The Music
Assistant side is [`clusters/lab/music-assistant/README.md`](../../clusters/lab/music-assistant/README.md);
the local speech engines are [`clusters/lab/voice/README.md`](../../clusters/lab/voice/README.md).

## What a station needs

- **Owned outright** — a speaker still on a Yandex subscription is the
  carrier's, not ours, to reflash.
- **Root**, from the community procedure for these boards (HackAlice DNS
  substitution with `hu553in/yandex-station-root`). Pulsar replaces the
  software on the board but does not root it; this step is the owner's, on a
  workstation, outside the cluster.
- **A DHCP reservation on the Deco.** Home Assistant's ESPHome entry and
  Music Assistant's player both key on the station's address; a pool change
  would break both. The addresses are in [`docs/network.md`](../network.md).
- **A Yandex account is no longer involved** after the conversion: the stock
  stack is what Pulsar disables, so nothing on the lab side signs the station
  in. Its old cloud player record from Music Assistant's Yandex Station
  provider is stale; ignore or delete it.

## What was done to each station, in order

### 1. Root and lock the boot

1. Read the station's address and device id from the router's client list
   (the hostname carries the id) and its platform: `yandexmini_2` for the
   Station Mini 2, `yandexmicro` for the Station Lite.
2. On a Mac on the LAN, start a helper for the window only: a DNS server the
   router's DHCP hands out instead of Pi-hole, and a reverse proxy with a
   certificate the station's factory image trusts. **Restore the router's DNS
   to Pi-hole as soon as the station is rooted.**
3. The helper answers the station's update check with a firmware manifest
   bound to that one address, device id and platform; every other client gets
   `NO_UPDATE`. The station downloads the build and installs it by itself —
   **never cut power during that install**.
4. When the station boots the target build, the helper's answer to its
   configuration request turns on network ADB on port 5555 without wiping the
   data partition. `adb connect <address>:5555` gives a root shell
   (`uid=0(root)`).
5. Run the persistence tool twice: install the **ADB guard** (a script on the
   root filesystem that restores ADB if a stock boot would remove it) and
   **disable OTA updates** in the launcher configuration. After a reboot,
   `make status` prints:

   ```
   Firmware 0.369.1.46.4778262442.20261013.297
   ADB guard installed
   OTA disabled in launcher configuration
   Updater in this boot: not observed
   Root filesystem: read-only
   ```

   The lines after the firmware are the ones that matter: guard in place,
   launcher updates off, no updater running, root filesystem read-only again.
6. Stop the helper and put the router's DNS back to Pi-hole.

### 2. Pulsar

From the Pulsar checkout, with the station on ADB:

```bash
./pulsar-install --lang en --yes <address>
```

`--list` shows the stations it can see (`station-mini2` or `station-micro`).
Expect `health check ok`, a `PID pulsar` line, and in the log the Sendspin
client being admitted:

```
sendspin: сервер подключён: Music Assistant (node04)
```

Pulsar stops the stock Yandex stack, so its leftover connection errors are
expected. The station now advertises `_sendspin._tcp` on 8928 and serves the
ESPHome API on 6053.

### 3. Home Assistant

1. **Settings -> Devices & services -> ESPHome -> Add device.** Home Assistant
   runs as a pod and does not hear mDNS, so give the station's address and
   port `6053` by hand. Set the device's **area**.
2. Give the device an **Assist assistant and wake word**. Each Home Assistant
   assistant has one fixed language — there is no per-utterance auto-detect —
   so the stations are pointed at the Russian-first assistant (the one the
   Russian STT/TTS pair serves) with the wake word **«Алиса»**.
3. Smoke test next to the speaker: **«Алиса, который час?»** — it should
   answer in Russian through Home Assistant's TTS.

### 4. Music Assistant: the player

1. With Pulsar running, the station connects to Music Assistant's Sendspin
   provider on its own (no pairing code; the server has the station's address
   or hears mDNS). Name the player, put it in **the same room's area** as the
   Home Assistant device, and turn on **Expose this player to Home Assistant**
   and **Expose to Assist**.
2. **A station that says it is connected but is not a player:** set the
   Sendspin provider's log level to **Debug** (Settings -> Players -> Sendspin
   -> Show advanced settings -> Log level) and read MA's log for

   ```
   Ignoring disabled sendspin client: <id>
   ```

   Music Assistant keeps a stored player record per Sendspin client id, and
   drops a client whose record is `enabled: false`. Fix it in **Settings →
   Players -> Status filter -> Disabled -> open the record -> Enable**, then
   restart Pulsar (below). Set the log level back to Global afterwards.
3. **Pulsar → Settings → Music** (Настроить → Музыка): this is what gives the
   spoken music skills. Each phrase — «Включи мою волну», «Включи избранное»,
   «Включи музыку» — takes a playlist in the wizard. The Music step's player
   check wants the MA player in the same HA area and exposed to Assist; press
   **Check again** after changing either.
   Music commands are local Pulsar skills driven by those playlist URIs. For
   a request Pulsar does not know by heart (anything the AI agent should
   resolve), add Home Assistant's **Model Context Protocol Client**
   integration pointed at Music Assistant's `/mcp` endpoint and tick the
   Music Assistant toolset for the conversation agent.

### 5. Music everywhere: the group

1. **Music Assistant -> Settings -> Players -> + Add group player**: tick the
   stations (Sendspin keeps them in sync), name it («Везде»).
2. Turn on **Expose this player to Home Assistant** for the group, then
   **reload the Music Assistant integration in Home Assistant** (Settings →
   Devices & services -> Music Assistant -> ⋮ -> Reload). New players and groups
   reach HA only on a reload.
3. In **Pulsar -> Settings -> Music**, the «Включи музыку везде» step lists
   only Home Assistant `media_player` entities from the Music Assistant
   integration whose state attribute `mass_player_type` is `group` — Pulsar
   reads Home Assistant's registry, not MA's API. A group that is missing
   there is either not exposed or HA has not been reloaded. Pick the group in
   the step and set «Включи музыку» to the playlist it should start.
4. **«Алиса, включи музыку везде»** applies the «Включи музыку» choice to the
   ready-made group. It does not create a group and does not move the queue;
   «Алиса, стоп» stops the whole group. «Включи мою волну» stays on the one
   speaker that answers.

If the speakers are slightly out of step: measure it with the Sendspin
provider's speaker-sync option, or set a static playback delay per player.

## Traps that cost time

- **A station that booted a newer stock build rejects the helper's
  certificate** (`tls alert bad certificate` / `unknown ca`) and goes silent.
  Power-cutting during an install, or not resetting a speaker that had
  already updated, is how it happens. Recover with a **factory reset**, which
  boots the factory image that trusts the helper again, then re-pair through
  the app.
- **A factory reset erases root and Pulsar.** Hardware reset on a Station
  Lite / Mini 2: unplug the power, plug it back in and hold **▶⏸** for
  6–10 seconds until the ring turns yellow-green. The station returns to the
  factory image and setup screen; root and Pulsar need repeating.
- **The station asks for updates only every few minutes.** If the armed
  offer does not seem to be picked up, power-cycle the station; it re-asks
  shortly after boot.
- **A reset station appears in the router's client list only once it has
  joined Wi-Fi** (paired through the app up to the Wi-Fi screen). A fresh
  station has no entry before that.
- **Leave OTA off and the ADB guard installed.** A stock update would replace
  Pulsar and close root; that is what the guard and the disabled launcher
  updates prevent across reboots.
- **A helper run is a DNS window for the whole house**: every device using
  the router's DNS resolves through it until the router is set back to
  Pi-hole. Restore it the moment the station is rooted.

## Useful commands from a workstation

```bash
adb connect <address>:5555
```

```bash
adb -s <address>:5555 shell '/data/pulsar/ctl.sh restart'
```

```bash
adb -s <address>:5555 shell '/data/pulsar/ctl.sh log 100'
```

The restart brings the Sendspin client back, which is what makes Music
Assistant re-attach its player record; the log is where a failed voice turn
or Sendspin connection shows up.
