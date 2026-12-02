# exitnode — the Pi 3B+ build

How the Pi became the house's DNS server and the tailnet's door, in the order
that worked. Written after the build; the detours that cost an evening are
folded in as rules rather than retold.

Why these roles, and why on this box: [ADR 0005](../decisions/0005-pi-house-dns-and-tailnet-door.md).

The Pi is disposable. Nothing on it is backed up; this page plus a blank card
rebuilds it in about an hour.

---

## Parts

- Raspberry Pi 3B+ with the official 5 V / 2.5 A supply.
- SanDisk Extreme 32 GB microSDHC (A1 / V30). Card quality is the single
  biggest factor in a Pi's lifespan.
- Raspberry Pi OS Lite, 64-bit, on the Debian 13 ("trixie") base.

## Network facts used below

| What | Value |
|---|---|
| LAN | `192.168.68.0/22`, router `192.168.68.1`, DHCP from the router — [the network](../network.md) |
| The Pi | `192.168.68.65`, a DHCP reservation on its **wired** interface |
| Upstream DNS | Cloudflare's malware-filtering resolver first — `1.1.1.2`, `1.0.0.2` — then Quad9 filtered as the backup — `9.9.9.9`, `149.112.112.112` (section 5) |

The Pi was built on Wi-Fi and moved to ethernet once the switch went in.
Sections 1–7 are unchanged by that; section 8 is the Wi-Fi chapter, kept as
history, and section 9 is the move.

---

## 1. Image the card

Raspberry Pi Imager → Raspberry Pi OS Lite (64-bit). In the customisation
dialog: hostname `exitnode`, a user, Wi-Fi credentials, locale, SSH enabled.

On the Debian 13 image these settings are applied on **first boot by
cloud-init**, not written into the image. Two consequences that bit:

- First boot ends on the console with `completed socket interaction for boot
  stage final`. That is cloud-init finishing, not a hang.
- After an unclean power-off, cloud-init re-ran on the next boot and **dropped
  the Wi-Fi profile it had created**: `nmcli connection show` listed only the
  wired profile and `wlan0` sat disconnected. Section 8 disables cloud-init's
  networking for good. Until then, and as a habit after: `sudo poweroff`
  before pulling the plug.

If the Wi-Fi profile is ever missing, recreate it at the console:

```
sudo nmcli --ask device wifi connect "<SSID>"
```

`--ask` prompts for the password instead of taking it on the command line, so
it stays out of the shell history.

## 2. Find it and get in

From the workstation:

```bash
sudo nmap -sn 192.168.68.0/22 | grep -B2 -i raspberry
```

mDNS (`exitnode.local`) was unreliable from the workstation; the address is the
dependable handle. Reserve it on the router before doing anything else so the
address survives rebuilds.

```bash
ssh <user>@192.168.68.65
```

## 3. SSH: keys only

Push the workstation key, then close password login with the drop-in from
`hosts/exitnode/00-hardening.conf`.

```bash
ssh-copy-id <user>@192.168.68.65
```

On the Pi:

```
sudo install -m 0644 00-hardening.conf /etc/ssh/sshd_config.d/00-hardening.conf
sudo sshd -t && sudo systemctl reload ssh
```

The `00-` prefix is load-bearing. sshd keeps the **first** value it reads for
a keyword, and the `Include /etc/ssh/sshd_config.d/*.conf` line sits at the
top of the main config, so the drop-in that sorts first wins over both the main
file and every other drop-in. A file named `hardening.conf` loses to the
image's own `50-cloud-init.conf`, which turns password authentication back on.

Test from the workstation, in this order: key login works; then a forced
password attempt is refused.

```bash
ssh -o PubkeyAuthentication=no -o PreferredAuthentications=password <user>@192.168.68.65
```

Expected: `Permission denied (publickey)`. Never run the second test before
the first has passed — locking yourself out of a headless box means the
keyboard and screen come out again.

## 4. log2ram

Pi OS writes logs to the card continuously; log2ram mounts `/var/log` in RAM
and flushes it to the card daily and at shutdown. The package comes from its
maintainer's repository (azlux), where the suite name is the Debian codename:

```
echo "deb [signed-by=/usr/share/keyrings/azlux-archive-keyring.gpg] http://packages.azlux.fr/debian/ trixie main" | sudo tee /etc/apt/sources.list.d/azlux.list
sudo wget -O /usr/share/keyrings/azlux-archive-keyring.gpg https://azlux.fr/repo.gpg
sudo apt update && sudo apt install log2ram
sudo sed -i 's/^SIZE=.*/SIZE=256M/' /etc/log2ram.conf
sudo reboot
```

256 MiB, not the package's 128: Pi-hole's query log lives here too, and on
a busy day it took `/var/log` to 77% of 128 MiB before the nightly rotation
(2026-12-01), close to the 80% disk alert. The Pi has 1 GiB of RAM. To
change it later, the same `sed`, then `sudo systemctl restart log2ram`,
which writes the logs to the card and mounts the new size.

After the reboot:

```
systemctl status log2ram
df -h /var/log
```

Expected: `active`, and `/var/log` on a 256 MB tmpfs.

## 5. Pi-hole

```
curl -sSL https://install.pi-hole.net -o pihole-install.sh && sudo bash pihole-install.sh
```

Choices made in the installer: interface `wlan0` — `eth0` on a rebuild, and see
section 9; upstream Quad9 (filtered, DNSSEC), changed after the install, below; the default blocklist; web
interface and query logging on. Then set the admin password:

```
pihole setpassword
```

Pi-hole v6 listens only on the LAN interface by default. The tailnet's queries
arrive on `tailscale0`, so the listening mode has to be widened:

```
sudo pihole-FTL --config dns.listeningMode ALL
```

This is safe **only because the Pi sits behind NAT with nothing forwarded**.
Port 53 open to the internet is an amplification relay; never forward it.

**Upstreams and room for bursts** (2026-12-01). Two providers, in order, so
one provider's bad minutes do not take the house's DNS down; and room for
more queries waiting on them than dnsmasq's default 150:

```
sudo pihole-FTL --config dns.upstreams '["1.1.1.2", "1.0.0.2", "9.9.9.9", "149.112.112.112"]'
sudo pihole-FTL --config misc.dnsmasq_lines '["dns-forward-max=1000", "strict-order"]'
```

- `strict-order` makes the list an order: Cloudflare first, Quad9 only when
  Cloudflare does not answer. Without it dnsmasq sends each query to
  whichever server has been fastest, and the backup would be a co-primary.
  The cost of the order: while Cloudflare is down, a lookup waits for it to
  time out before Quad9 is asked.
- Cloudflare first for speed (about 25 ms against Quad9's 35 from here),
  with `1.1.1.2`, the resolver that blocks malware, as Quad9's filtered one
  does. Cloudflare's published, audited policy: no client
  addresses written to disk, and its query logs deleted within 25 hours.
  Quad9, a Swiss non-profit, keeps no client addresses at all.
- `dns-forward-max=1000`: on 2026-12-01 at 06:01, in kured's reboot window,
  more than 150 queries were waiting on the upstream at once - pods
  restarting together look names up together - and dnsmasq refused the
  rest for a quarter of a minute. `/var/log/pihole/FTL.log` says so:
  `Maximum number of concurrent DNS queries reached`.

`dns-metrics` (`hosts/exitnode/`) checks every minute that Pi-hole and the
upstream answer, and counts that warning; the alerts are in
`clusters/lab/monitoring/exitnode-rules.yaml`.

Blocklists were added in the admin UI (Lists), both in adblock format via
jsDelivr, then gravity rebuilt:

| List | URL |
|---|---|
| Hagezi Pro++ | `https://cdn.jsdelivr.net/gh/hagezi/dns-blocklists@latest/adblock/pro.plus.txt` |
| Hagezi Threat Intelligence Feed | `https://cdn.jsdelivr.net/gh/hagezi/dns-blocklists@latest/adblock/tif.txt` |

```
pihole -g
```

Hagezi's multi-tier lists already fold in the regional lists for most
languages, so nothing regional needs adding on top. Expect a larger gravity
database and slower `pihole -g` runs on a 3B+; false positives are allowlisted
from the query log.

Verify **on the Pi**, against Pi-hole directly:

```
dig @127.0.0.1 doubleclick.net +short
dig @127.0.0.1 example.com +short
```

Expected: `0.0.0.0` for the first, a real address for the second. `getent
hosts` on the Pi is not a Pi-hole test — NetworkManager keeps the Pi's own
resolver pointed at the router, which is correct (the Pi must resolve even
when its own Pi-hole is broken) but means only `dig @127.0.0.1` tests the
service.

## 6. The router's DNS field — last

The router hands the Pi out as the **only** DNS server: DHCP settings → DNS →
primary `192.168.68.65`, secondary empty. Reason for no secondary: clients
round-robin across resolvers, so a second one would leak half the queries
around the blocklists and turn a Pi outage into intermittent weirdness instead
of a clear failure.

**Do this last**, after the Pi has answered queries for a while from the spot
it will live in. During the build the field was flipped before the Wi-Fi was
stable; the Pi dropped off minutes later and the house had no DNS until the
field was reverted. Rollback is that same field, back to automatic.

Clients pick up the new resolver at lease renewal; toggling Wi-Fi forces it.
Verify from the workstation:

```bash
resolvectl status | grep -A2 'DNS Servers'
dig doubleclick.net +short
```

Expected: the Pi's address as the DNS server, `0.0.0.0` for the ad domain.
On a phone, `http://pi.hole/admin` loads and the query log shows its lookups.

Two bypasses to know about on clients: Firefox's DNS-over-HTTPS (check
`about:networking#dns` — TRR must be off) and Android's Private DNS setting.
Both send queries past any local resolver.

## 7. Tailscale

Install, enable forwarding (the file is `hosts/exitnode/99-tailscale.conf`),
bring it up:

```
curl -fsSL https://tailscale.com/install.sh | sh
sudo install -m 0644 99-tailscale.conf /etc/sysctl.d/99-tailscale.conf && sudo sysctl --system
sudo tailscale up --ssh --advertise-exit-node --advertise-routes=192.168.68.0/22 --accept-dns=false
```

Each flag has a reason:

- `--ssh` — Tailscale SSH, authenticated by the tailnet identity. A second door
  that does not depend on the sshd config from section 3.
- `--advertise-exit-node` — offer full-tunnel through home.
- `--advertise-routes=192.168.68.0/22` — offer the LAN. This is the out-of-band
  path: the router's UI and the switch are LAN-only, and through this route they
  are reachable from any tailnet device. The mini PCs' management engines hold
  the same addresses as the machines themselves but answer nothing — AMT is
  enabled in firmware and unconfigured
  ([bring-up](node-bring-up.md)).
- `--accept-dns=false` — the Pi must never take its own DNS from the tailnet.
  The tailnet's DNS *is* this Pi; a loop here would take the Pi's own
  resolution down with it.

In the Tailscale admin console:

1. Machines → the Pi → Edit route settings → approve the exit node and the
   subnet route. Advertised routes do nothing until approved.
2. Same machine → Disable key expiry. A DNS server whose auth key expires in
   180 days is a scheduled outage.
3. DNS → Nameservers → Add nameserver → Custom → the Pi's tailnet address,
   with **Use with exit node** on. Without it, a device that selects the Pi as
   its exit node hands DNS to the Pi's own resolver — the router — and loses
   blocking exactly when it routes through home.
4. DNS → Add nameserver → **Cloudflare** (`1.1.1.1`), below the Pi. The
   backup: Tailscale gives the first nameserver a head start and takes the
   first answer, so the Pi answers while it can be reached and blocking holds.
   When a device's path to the Pi is down - a laptop waking from sleep on
   another network while Tailscale reconnects - Cloudflare answers instead of
   nothing. Added 2026-12-02, after exactly that blanked a MacBook's DNS.
5. DNS → **Override DNS servers** on, so every tailnet device uses these
   nameservers instead of whatever network it is sitting on.

Then take the servers out of that dependency. On `node02`, `node03` and
`node04`:

```
sudo tailscale set --accept-dns=false
```

Servers keep explicit nameservers of their own, so a dead Pi cannot blind the
cluster or its alerting.

Verify from a phone on mobile data with Tailscale connected (no exit node
selected): `http://pi.hole/admin` loads. From a tailnet Linux box:

```bash
dig @<the Pi's tailnet address> doubleclick.net +short
```

Expected `0.0.0.0`. Then select the Pi as exit node on the phone and confirm a
what-is-my-IP site shows the home connection.

## 8. Wi-Fi on a mesh: what had to change

**History.** The Pi ran on Wi-Fi from its build until the switch went in, and
now runs on ethernet — section 9. This section is kept rather than deleted: it
is an accurate record of what a 3B+ does on a mesh, the profile it describes
still exists as the fallback path, and a rebuild that happens before the cable
is plugged in needs it.

The Pi joins a TP-Link Deco mesh over Wi-Fi. Three behaviours of the 3B+ radio
on that mesh cost most of the build evening, and three settings fixed them.
Each is a `nmcli` property on the connection profile, applied once and
persistent:

```
sudo nmcli connection modify "<SSID>" wifi.powersave 2
sudo nmcli connection modify "<SSID>" wifi.band bg
sudo nmcli connection modify "<SSID>" connection.autoconnect-retries 0
sudo nmcli device reconnect wlan0
```

- **Power save off** (`2`). With it on, the Pi went silent for stretches and
  dropped its association.
- **2.4 GHz only** (`bg`). The mesh steers clients between bands and units; the
  3B+ driver handled the 5 GHz steering badly and dropped within minutes of
  joining near the main unit. Locked to 2.4 GHz: signal 100, ~1 % loss, 20 ms.
  The band caps throughput, which DNS does not notice.
- **Retry forever** (`0`). The default gives up after a few attempts, which on
  a headless box means a reboot.

And the cloud-init guard, so the connection profiles survive every boot
(`hosts/exitnode/99-disable-network-config.cfg`). This one is not Wi-Fi-specific
— it belongs on a wired rebuild too:

```
sudo install -m 0644 99-disable-network-config.cfg /etc/cloud/cloud.cfg.d/99-disable-network-config.cfg
```

**Operating rule that remains:** every time the mesh applies a settings change
(any save in its app, including the DNS field above), it kicks all clients.
Phones rejoin; the 3B+ can keep a *zombie* association — `nmcli` says
`connected`, the address is still there, and the gateway does not answer ARP.
After any router settings save, ping the Pi; if it is gone, at its console:

```
sudo nmcli device reconnect wlan0
```

A reboot does the same. A ping-the-gateway watchdog was drafted and not
installed: in steady state there are no kicks.

Diagnostics that were useful:

```
nmcli device status
nmcli device wifi list
vcgencmd get_throttled
ping -c 3 192.168.68.1
```

`get_throttled` returning `0x0` rules out the power supply, which is the
first suspect for any Pi that misbehaves.

## 9. The move to ethernet

Done when the switch went in. The whole job is keeping one address while
changing which interface holds it, on a machine that is the only DNS server in
the house.

**The address has to stay `192.168.68.65`.** The router hands it out as the
only resolver, and it is written into this page, ADR 0005 and the
disaster-recovery runbook. Ethernet and Wi-Fi have different hardware
addresses, and a router will not reserve one address for two of them — so the
Wi-Fi reservation is deleted first, then the same address reserved against the
wired interface.

Do the work over the **tailnet** address, not over `192.168.68.65`. Taking Wi-Fi
down kills a session riding on it; `tailscale0` survives both interfaces moving.

Order that worked:

1. Clear the router's DNS field back to automatic. The house resolves through
   the router meanwhile — no blocking, but working — and that removes all time
   pressure from the rest.
2. Plug in, and confirm what the Pi thinks: `ip -br a`, `nmcli device status`,
   `ip route`.
3. Stop Wi-Fi coming back on its own, but keep the profile:

   ```
   sudo nmcli connection modify "<SSID>" connection.autoconnect no
   sudo nmcli device disconnect wlan0
   ```

4. Reserve `192.168.68.65` against the wired interface on the router.
5. `sudo reboot` — not `nmcli device reconnect`. The point of this step is that
   the configuration is persistent, and the only way to know is to test it.
6. Point Pi-hole at the right interface:

   ```
   sudo pihole-FTL --config dns.interface eth0
   ```

7. Set the router's DNS field back to `192.168.68.65` — **last**, after
   verification, per section 6.

Why single-homed rather than ethernet-preferred: the Pi advertises the LAN to
the tailnet as a subnet router. With two interfaces on one subnet, replies can
leave by a different interface than the request arrived on, and neighbours end
up disagreeing about which hardware address owns the IP. One path, one address.

The Wi-Fi profile is kept, with its three tuned settings intact, as the escape
hatch: `sudo nmcli connection up "<SSID>"` at the console brings the Pi back if
the cable or the switch dies.

**Nothing in Tailscale changes.** Routes and exit-node status are properties of
the machine, not of the interface it uses, and the tailnet address is
unaffected. Nothing needs re-approving in the console.

**What Pi-hole did not notice**: `dns.listeningMode ALL` from section 5 means
FTL answers on every interface regardless of `dns.interface`, so DNS never
stopped during the swap. Correcting `dns.interface` afterwards is honesty
rather than repair — a configuration that describes hardware the machine no
longer uses is a trap for whoever reads it next.

**The operating rule from section 8 retires.** A wired client is not kicked
when the mesh applies a settings change, so the zombie-association check after
every router save no longer applies to this machine.

---

## Verification checklist

- On the Pi: `ip -br a` shows `eth0` holding `192.168.68.65`, `wlan0` with no
  address, and `ip route` exactly one default route.
- On the Pi: `dig @127.0.0.1 doubleclick.net +short` → `0.0.0.0`.
- From the workstation: `dig @192.168.68.65 doubleclick.net +short` → `0.0.0.0`.
  Querying from another machine is the test that matters; `@127.0.0.1` on the Pi
  only proves FTL is running, not that it is reachable.
- On the workstation: `resolvectl status` shows `192.168.68.65`.
- On a phone over mobile data with Tailscale on: `http://pi.hole/admin` loads.
- `sudo tailscale status` on the Pi lists the exit node and subnet route as
  advertised; the console shows them approved.
- `systemctl status log2ram` → active.
- `ssh` with a key works; forced password is refused.

## Rebuild

Blank card → sections 1 to 7 with the cable already in, skipping the Wi-Fi
parts of section 1 and choosing `eth0` in section 5; then the cloud-init guard
from section 8, which a wired rebuild needs just as much. The rest of section 8
only if the rebuild has to happen on Wi-Fi. Section 6 genuinely last.
Nothing is restored. The router's DHCP reservation keeps the address, so no
client notices. In the Tailscale console, delete the old `exitnode` machine
**before** running `tailscale up`, otherwise the new one registers as
`exitnode-1` with a new tailnet address and the DNS override keeps pointing at
the dead one. Allowlist entries are the only hand-made state; they are
recreated from the query log as things break.

## Known limits

- **Single resolver.** A dead Pi is a house without names until the router's
  DNS field is reverted — see the disaster-recovery runbook, Scenario F.
- **Exit-node throughput.** Measured at roughly 5 Mbit/s from a phone while the
  Pi was on 2.4 GHz Wi-Fi. On ethernet that link stops being the limit, and two
  others take over: the 3B+'s gigabit PHY hangs off a single USB 2.0 bus shared
  with the USB ports, so it tops out near 300 Mbit/s, and WireGuard in userspace
  on four A53 cores manages tens of Mbit/s. Expect a large improvement, not a
  gigabit. Adequate for DNS, SSH and a management console; still not a VPN for
  video.
- **DNS-level blocking has gaps.** First-party ad paths (an ad served from the
  publisher's own domain) and cosmetic elements are invisible to DNS. A
  browser extension handles those per device.
- **SD card.** log2ram removes the steady log churn; the card still wears.
  Treat the Pi as rebuildable rather than durable — hence this page.
