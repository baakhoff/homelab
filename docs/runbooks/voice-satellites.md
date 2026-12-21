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

They are off-cluster devices on the home Wi-Fi: no manifest in this repository
runs them and Flux applies nothing here. They run a modified system, so they
belong on a trusted network only. This page is the device-side runbook, kept
for a rebuild or a fourth speaker. The Music Assistant side is
[`clusters/lab/music-assistant/README.md`](../../clusters/lab/music-assistant/README.md);
the local speech engines are [`clusters/lab/voice/README.md`](../../clusters/lab/voice/README.md).

## What a station needs

- **Owned outright** — a speaker still on a Yandex subscription is not ours
  to reflash.
- **Root access**, obtained beforehand. Pulsar replaces the software on the
  board but does not root it. Rooting is the owner's step, on a workstation,
  outside the cluster; its notes are kept privately and are not part of this
  repository.
- **A DHCP reservation on the Deco** — still to do. Home Assistant's ESPHome
  entry and Music Assistant's player both point at the station's address, so
  a changed lease breaks both until the reservation exists. The addresses are
  not recorded in this repository.
- **A Yandex account is no longer involved** after the conversion: the stock
  stack is what Pulsar disables, so nothing on the lab side signs the station
  in. Its old cloud player record from Music Assistant's Yandex Station
  provider is stale; ignore or delete it.

## What was done to each station, in order

### 1. Root

The station is rooted first, by the owner, from the private notes. Three
things from that step matter to the rest of the lab:

- While a station is being rooted, the router's DNS does not point at
  Pi-hole, for the whole house. Set it back the moment the station is done.
- Never cut the station's power while it installs a build.
- Afterwards stock updates stay switched off, so an update cannot replace
  Pulsar or undo the root.

### 2. Pulsar

From the `pulsar` directory of Pulsar's release archive, with the station
rooted and on the network:

```bash
./pulsar-install --lang en --yes <address>
```

`--list` shows the stations it can see (`station-mini2` or `station-micro`).
Expect `health check ok`, a `PID pulsar` line, and in the log a
`sendspin: сервер подключён` line naming Music Assistant.

Pulsar stops the stock Yandex stack, so its leftover connection errors are
expected. The station now advertises `_sendspin._tcp` on 8928 and serves the
ESPHome API on 6053. Add it to Home Assistant straight away: Pulsar's README
says the API is unencrypted until Home Assistant writes a key.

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

1. With Pulsar running, Music Assistant finds the station on its own: the
   station announces itself over mDNS and Music Assistant's Sendspin provider
   connects to it, with no pairing code. Name the player, put it in **the same
   room's area** as the Home Assistant device, and turn on **Expose this player
   to Home Assistant** and **Expose to Assist**.
2. **A station that says it is connected but is not a player:** set the
   Sendspin provider's log level to **Debug** (Settings -> Players -> Sendspin
   -> Show advanced settings -> Log level) and read MA's log for

   ```
   Ignoring disabled sendspin client: <id>
   ```

   Music Assistant keeps a stored player record per Sendspin client id, and
   drops a client whose record is `enabled: false`. Fix it in **Settings ->
   Players -> Status filter -> Disabled -> open the record -> Enable**, then
   restart Pulsar (the **Restart** button on its Home Assistant device). Set the
   log level back to Global afterwards.
3. **Pulsar -> Settings -> Music** (Настроить -> Музыка): this is what gives
   the spoken music skills. Each phrase — «Включи мою волну», «Включи
   избранное», «Включи музыку» — takes a playlist in the wizard. The Music
   step's player check wants the MA player in the same HA area and exposed to
   Assist; press **Check again** after changing either.
   Music commands are local Pulsar skills driven by those playlist URIs. For
   a request Pulsar does not know by heart (anything the AI agent should
   resolve), add Home Assistant's **Model Context Protocol Client**
   integration pointed at Music Assistant's `/mcp` endpoint and tick the
   Music Assistant toolset for the conversation agent.

### 5. Music everywhere: the group

1. **Music Assistant -> Settings -> Players -> + Add group player**: tick the
   stations (Sendspin keeps them in sync), name it («Везде»).
2. Turn on **Expose this player to Home Assistant** for the group, then
   **reload the Music Assistant integration in Home Assistant** (Settings ->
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

- **A factory reset erases root and Pulsar.** Hardware reset on a Station
  Lite / Mini 2: unplug the power, plug it back in and hold **▶⏸** for
  6–10 seconds until the ring turns yellow-green. The station returns to the
  factory image and setup screen; root and Pulsar need repeating.
- **A reset station appears in the router's client list only once it has
  joined Wi-Fi** through the app's setup. A fresh station has no entry
  before that.
- **Leave stock updates off.** A stock update would replace Pulsar and undo
  the root.

## Restart and log

The **Restart** button on the station's Home Assistant device restarts
Pulsar. Pulsar's own control script does the same and prints the log, for
whoever has a shell on the station:

```bash
/data/pulsar/ctl.sh restart
```

```bash
/data/pulsar/ctl.sh log 100
```

The restart brings the Sendspin client back, which is what makes Music
Assistant re-attach its player record; the log is where a failed voice turn
or Sendspin connection shows up.
