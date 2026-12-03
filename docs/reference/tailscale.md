# Tailscale — this node

Watcher reaches the broker and co-status over the tailnet, not over the
public internet, so the node's identity is infrastructure rather than
convenience. This is the reference for it (#296 step 25).

## Identity

| | |
|---|---|
| Tailnet | `cannobserv.org.github` |
| Node name | **`watcher`** — MagicDNS `watcher.taild0fb76.ts.net` |
| OS hostname | **`co-watcher`** (they differ on purpose — see below) |
| Address | `100.66.24.24` |
| Tag | `tag:watcher`, non-expiring, pre-approved at join |
| Region | exe.dev `pdx`; nearest DERP **Seattle** |

**The two names differ, and both are load-bearing.** The tailnet node is
`watcher` because peers' ACLs and `WATCHER_BUS_REDIS_URL` name it; the OS
hostname is `co-watcher` because the backup's object prefix defaults to it, and
a host named `watcher` would have written into the retired VM's timeline
(`docs/RECOVERY.md` → *Restore*). A rename is survivable — `WATCHER_BACKUP_PREFIX`
overrides the prefix — but it is never *just* a rename: set that variable in the
same change, or the next nightly lands in the wrong timeline.

The exe.dev proxy is a separate path: `https://co-watcher.exe.xyz` is the VM's
public name, and from *inside* the VM that name
resolves to the VM's own address and skips the proxy — so a proxy check has to
come from outside.

**The old name is gone, and it is not ours any more.** The shared `lax` VM was
deleted on 2026-09-16 (#296 step 30, D12) and its tailnet node removed with it.
`watcher.exe.xyz` is therefore **released into exe.dev's global namespace, where
any account may claim it** — so every link delivered before the cutover is dead,
and anything that answers at that host in future is a stranger's, not a stale
copy of ours. Never treat it as this service, and never re-point anything at it.
The node name `watcher-lax` it carried at the end belongs to nothing.

## Who this node talks to

| Peer | Address | Used for |
|---|---|---|
| `broker` | `100.97.91.19` | the Redis bus — `WATCHER_BUS_REDIS_URL`, five streams out, four in |
| `status` | `100.88.216.92` | `http://status:9000` — co-status, the backup's dead-man check-in (#330); the ACL grants `tag:watcher → tag:status:9000` only |

Watcher held a notifier client until #379 (`notifier`, `100.98.9.17`, ports
`9000`/`9001`); it no longer talks to notifier at all.

## The cold-boot race (R4)

**MagicDNS answers after the address is up**, so a service that starts the
moment `tailscaled` does will resolve nothing. `deploy/watcher.service` orders
`After=tailscaled.service` but deliberately takes **no** `Wants=`/`Requires=`:
ordering alone does not close the race, and a Tailscale upgrade restarting the
agent must not take watcher down with it. What actually closes it is the
retry window on the startup probe in `src/core/bus.py`.

The first packets after a boot go by **DERP relay**, and a direct path forms a
few seconds later. Measured on the 2026-09-15 reboot: the bus PING answered in
52 ms on attempt 1 while relayed through DERP(sea), the direct path formed at
16:46:37, and latency settled at ~1 ms. Recorded for broker#8 as cold p50
7.31 ms, warm p50 1.55 ms. A single slow first reading is therefore normal and
not evidence of a problem; a *sustained* relay is.

Every number above came from this host and is re-derivable here; the reboot and
latency figures are the #296 step 22/24 records, posted on that issue and on
broker#8. Check which path is live:

```bash
tailscale status | grep broker      # "direct 16.145.19.221:13487" vs "relay sea"
tailscale netcheck | head -20
```

## DNS triage

MagicDNS runs in direct mode here: tailscaled writes `/etc/resolv.conf`
(`nameserver 100.100.100.100`) and forwards public names upstream. Two
failures look alike from inside, a name that won't resolve. **Which names
fail tells them apart:**

| Fails | For how long | Cause |
|---|---|---|
| every name, tailnet ones included | seconds after a boot or a tailscaled start | the cold-boot race, above |
| **public names only** (SERVFAIL); `broker` and `status` still resolve | until tailscaled is fixed and restarted | tailscaled kept no upstream (#473) |

The second leaves `/ready` green: the bus and co-status are tailnet names, so
the service's one casualty is the nightly backup's upload to GCS. The host
loses everything public at once: agent sessions, `gh` and `git`, apt, a `uv
sync` that downloads. Read its signature:

```bash
getent ahosts storage.googleapis.com; echo $?   # 2: the public lookup fails
getent ahosts broker                            # still answers
journalctl -u tailscaled -b | grep 'dns: \['    # "resolvconf=openresolv": failing now
tailscale status                                # a dns-read-os-config-failed health warning: failing now
dpkg -S /usr/sbin/resolvconf                    # "systemd-resolved: …": exposed
```

A healthy start logs `dns: [rc=unknown ret=direct]`.

**The mechanism** (CannObserv/provisioner#250, which took down
CannObserv/power-map on 2026-12-02): the `systemd-resolved` package ships a
`/usr/sbin/resolvconf -> resolvectl` shim, present even with the service
masked. At a start that finds its own `/etc/resolv.conf` still in place,
tailscaled reads that file's header as resolvconf's, takes the shim for
openresolv, and keeps no upstream.

**This host is not exposed** (checked 2026-12-03, #473): the image build purged
`systemd-resolved` on 2026-09-09, and with it the shim. Reinstalling it re-arms
the trap, by hand or through a metapackage that depends on it (`ubuntu-server`,
`ubuntu-minimal`), as a patch run could. The next tailscaled start hits it,
at the latest the patch reboot. So the patching knob's `health` lines include
that same `getent` of `storage.googleapis.com`. The post-boot check runs it
once: a race failure clears on a re-run, this doesn't. The `tailscale` held
step restarts tailscaled too, and polls it until it passes twice in a row,
failing past `--health-within`.

**The fix is CannObserv/provisioner#250's standard**, a diversion of the shim
plus its sensor, once that settles; #473 stays open for it. Until then, **only
with the operator's OK at that time**, the interim diversion measured on
power-map:

```bash
sudo dpkg-divert --local --rename --divert /usr/sbin/resolvconf.disabled-by-cannobserv --add /usr/sbin/resolvconf
sudo systemctl restart tailscaled   # DNS blips for about 2 s; a bus outage for that long
# revert: the same dpkg-divert with --remove in place of --add, then the restart
```

It applies only where the shim is present; here there is none to divert.

## Policy

Two rules matter here and are checked at every policy edit (#296 D3):

- **No `tag:watcher` source in any `ssh` or `:22` rule.** The tag carried
  operator reach on its first join, which is why the policy edit was a
  prerequisite to joining rather than a follow-up. This node must not be an SSH
  origin for anything.
- `autogroup:member → *:*` stays, so operators keep their own reach.

The two VMs of the migration **cannot reach each other** by design (D3/D10);
the temporary one-way edge used to copy the workspace was removed on
2026-09-15.

## If the node has to rejoin

Mint a key that is `tag:watcher` only, pre-approved, tagged, and **not**
ephemeral — an ephemeral node disappears from the tailnet on a clean shutdown
and takes its ACL grants with it. Then confirm, in this order: `tailscale
status` shows the tag; `curl
http://status:9000/health` answers with `environment` `production` — without it
the backup's check-in fails and only co-status's missed-check-in alarm says so
(#330); the bus PING in the service log succeeds on boot. Removing the VM does **not** remove its
node record — that is a separate deletion in the admin console (#296 step 30).
