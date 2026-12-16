# The local UDP protocol, as this repository uses it

This document describes only what the code in this repository sends and reads. It was
written from observation of one installation, not from vendor documentation, and the vendor
does not publish the protocol. Firmware versions may differ. If your unit answers
differently, please open an issue that describes the difference without any identifiers in it.

The implementation is `src/solar_follower/drivers/pomcube/protocol.py` (class `LocalControl`).

## Transport

- The unit listens on UDP port 11018 and answers to port 11018 of the sender. The reply is
  sent to port 11018 whatever source port the request used.
- Every datagram is one JSON object in plain text (UTF-8). The unit may pad a reply with
  trailing zero bytes, and the client removes them before parsing.
- There is no encryption, no key and no token in this path. The unit decides whether to obey
  a command only from the identity fields described below.
- The client and the unit must be on the same layer-2 network (the same broadcast domain).
  Routing the traffic through a NAT device breaks it.

## Identity: the DevCode

Every request carries both `DevId` and `DevCode`, and both are set to the unit's **DevCode**.
The DevCode is a device identifier that is different from the serial number. A request that
carries the serial number in its place gets no reply. Finding your DevCode is described in
`docs/HOWTO-SETUP.md`.

## Request format

A request is a JSON object with an integer `Cmd` and these fields added by the client:

| Field | Meaning |
|---|---|
| `Cmd` | The command number (see the table below). |
| `DevId` | The DevCode. |
| `DevCode` | The DevCode. |
| `IP` | The IPv4 address of the sending machine on the network that faces the unit. |
| `Time` | The current Unix time in seconds. |
| `Timezone` | The whole-hour UTC offset that is in effect now in the unit's own zone (for example `1` or `-3`). The client takes the zone from the `Location` field of the unit's configuration and falls back to the offset of the sending machine until it has read the configuration. |

Commands that change the unit add their own fields next to these.

A reply echoes `Cmd`. The client accepts a reply only if all of these hold: it comes from the
address it sent to, it is a JSON object, its `DevCode` (when present) equals ours, and its `Cmd`
equals the `Cmd` it asked for. Unsolicited frames with other `Cmd` values are skipped.

## Commands used

| `Cmd` | Hex | Name in this code | Purpose |
|---|---|---|---|
| 100 | 0x64 | status | Live readings. Read only. |
| 101 | 0x65 | info | Device information. Read only. |
| 110 | 0x6e | config | The device configuration object. Read only. |
| 130 | 0x82 | set config | Field-level patch of the configuration. The reply is `{"Cmd":130,"Ret":0}` on success. |
| 135 | 0x87 | set timers | Create, modify or delete schedule (timer) slots. |
| 136 | 0x88 | timers | The list of schedule slots. Read only. |

The command line `python3 -m solar_follower.drivers.pomcube.protocol` can send the four read commands and never
sends a write.

### Status (Cmd 100)

The reply is a tree. The paths below are the ones this repository reads. Power values are in
watts. The raw SoC and voltage values are scaled as shown, and `config/telemetry.example.json`
carries the same scales.

| Path | Meaning | Scale to real unit |
|---|---|---|
| `Bms.Soc` | State of charge | multiply by 0.1 to get percent |
| `Bms.TotalVolt` | Pack voltage | multiply by 0.01 to get volts |
| `Bms.TotalCurr` | Pack current | multiply by 0.01 to get amperes |
| `Battery.P` | Battery power. Positive while charging, negative while discharging. | watts |
| `Grid.P` | Grid power. Positive when importing, negative when exporting. | watts |
| `Solar.P` | Array power | watts |
| `Load.P` | House load | watts |
| `Inverter.TotalGridVolt` | Grid voltage, present on some firmware | multiply by 0.01 to get volts |
| `Inverter.TotalGridCurr` | Grid current, present on some firmware | multiply by 0.01 to get amperes |

The Python class `Telemetry` in `src/solar_follower/common/readings.py` uses the opposite sign for
battery power (positive means discharging), and the Pomcube codec negates `Battery.P` once, in
`PomcubeCodec.snapshot` (`src/solar_follower/drivers/pomcube/codec.py`). A status frame without `Bms.Soc` is treated as a failed read and
never as 0 percent, because a controller that read 0 percent would start a grid charge on a pack
whose state it does not know.

### Configuration (Cmd 110 and Cmd 130)

The reply to Cmd 110 is the whole configuration object. Cmd 130 takes only the fields to change,
so a write is a patch. Fields the controllers in this repository read or write:

| Field | Meaning |
|---|---|
| `DumpEnergy_En`, `Meter_En` | Together they select the operating mode. 0 and 0 is Self Sufficiency. 1 and 1 is Excess Solar To Grid. |
| `LowBatterySoc` | Low-battery threshold, in units of 0.1 percent (200 is 20 percent). |
| `OnGridLoadDSGSOC`, `OnGridLoadStopDSGSOC` | State of charge at which the battery starts and stops covering the load while on grid, in units of 0.1 percent. |
| `ACDCForceCHGEN`, `ForceGridCHG_SOC`, `ForceGridStopCHG_SOC`, `ACDCStopCHGSOC` | Forced grid charging switch and its start and stop thresholds, in units of 0.1 percent. |
| `BMSMaxDSGPower`, `BMSMaxCHGPower` | The pack's maximum discharge and charge power in watts, as read from the unit. |
| `TimeZone`, `Location` | The whole-hour offset the unit uses for its own clock, and the zone name. The unit does not apply daylight saving by itself, so `src/solar_follower/drivers/pomcube/unitclock.py` and the controller keep `TimeZone` current. |

Behaviour observed on one installation, which the controllers rely on:

- A configuration write can interrupt the output for 10 to 20 seconds. The controller therefore
  writes a configuration only when it has changed (`config_delta`) and spaces writes at least
  60 seconds apart.
- The unit discharges outside its configured plan window only while a timer slot forces it.
- The unit keeps the last configuration written to it, so switching a controller off does not
  restore the previous configuration. Keep a copy of your configuration from before the first
  live run (the logger stores one every hour in the `config_snap` table of its database).

### Schedule slots (Cmd 135 and Cmd 136)

A slot tells the unit to hold the battery plus solar output at a set power between two times.

Read: send Cmd 136. The slots are in `Rept`, keyed by slot id, each with `StartTime`, `EndTime`
(Unix seconds), `Power` (watts), `Week` and `Valid`.

Write: send Cmd 135 with a `Rept` object that is keyed by the action:

```json
{"Cmd": 135, "Rept": {"Create": ["<id>"], "List": {"<id>": {
  "StartTime": 1700000000, "EndTime": 1700000900, "Power": -2000,
  "Week": "", "Valid": 1, "TimeId": "<id>", "Time": "<id>"}}}}
```

- Actions are `Create`, `Modify` (same shape, the same id) and `Delete`
  (`{"Rept": {"Delete": ["<id>"], "List": {}}}`).
- `Power` is negative to discharge. The client takes a positive number of watts from its caller
  and negates it.
- `Week` is the empty string for a one-shot slot, or a string such as `0,1,2,3,4,5,6,` for every day.
- The unit re-reads its schedule about every 15 seconds.
- A slot sets the total of battery plus solar output, not the battery alone. It does not follow
  the load: a setpoint above the house load exports the difference.
- A `Modify` retargets a live slot without interrupting the output. The setpoint is delivered on
  the AC side to about 1 percent.

Because a reply of `Ret` 0 alone proved unreliable on a lossy link, every slot write is **verified
against a fresh read of the slot list** and is re-sent until the unit's own list agrees (up to
five attempts). A `Modify` is verified on power **and** on both times, so that a renewal that
only moves `EndTime` is not reported as landed when it was lost. A missing or unparseable slot
list means "unknown" and is never read as "no slots".

## Finding the unit: discovery

When the client has no address, or three reads in a row got no answer, it runs discovery:

1. It lists the machine's IPv4 interfaces that have a broadcast address (loopback, tailscale,
   docker, bridge and veth interfaces are skipped).
2. On each it sends one Cmd 100 request to the interface's broadcast address on port 11018, with
   `IP` set to the interface's own address.
3. It listens for 3 seconds. A datagram counts as the unit's answer only if it is a JSON object
   with `Cmd` 100, our DevCode and at least one of `Battery`, `Solar`, `Grid`, `Load`, and it
   comes from a private IPv4 address that is not one of this machine's own addresses. The last
   rule exists because the machine hears its own broadcast request.
4. If exactly one distinct address answered, it becomes the unit's address and is written to
   `<data dir>/unit_addr.json`. If none or several answered, the old address is kept.

Discovery runs at most once per 300 seconds across all processes (the limit is stored next to the
cache file). Discovery needs the DevCode, because the request carries it.

A client that is given an explicit `--host` is pinned to that address and never discovers.

## Write safety built into the client

- A write is sent only to an address that answered a read within the last 600 seconds, and never
  to a broadcast or otherwise unusable address.
- Configuration writes are rate limited to one per 60 seconds, and slot creates and modifies to
  one per 30 seconds. Deletes have their own bucket of 30 seconds, because a delete is the safe
  direction and must not be refused because a create happened a moment earlier. The limit state
  is kept in the data directory so that it holds across processes and restarts.
- Reads are retried up to 8 times with a 2.5 second timeout, because UDP over a weak wireless
  link loses datagrams. Writes are not blindly re-sent: a configuration write that gets no
  acknowledgement raises `NoAckError`, because the patch may have been applied even though the
  acknowledgement was lost.

## The port-sharing lock

The unit always replies to port 11018. Every program that talks to the unit must therefore bind
port 11018 to hear the reply. On Linux, with `SO_REUSEADDR`, all traffic goes to the socket that
bound **most recently**, so two programs that overlap do not share the port: one starves the
other. On one installation, samples taken within 5 seconds of another process's poll succeeded
only about 19 percent of the time, against about 77 percent when no other poll was near.

To prevent that, `LocalControl` binds the port only for one request and reply, and it holds an
advisory `flock` on the file `<data dir>/.pomcube_udp_11018.lock` for as long as it holds the
socket. Overlapping callers queue on the lock. The lock fails open: when it cannot be created or
the wait times out (30 seconds), the call goes ahead without it, because a degraded poll is
better than a poller that stops. Any program of your own that talks to the unit should take the
same lock (`solar_follower.common.portlock.hold("pomcube_udp_11018")`), and only one **long-lived**
process should bind the port.

## Security

The protocol has no authentication. Anyone on the same network who knows the DevCode can read
the unit and change its configuration. See `SECURITY.md`.
