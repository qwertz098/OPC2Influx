# OpcUA → InfluxDB

A web-based gateway that bridges OPC UA servers and Modbus TCP devices to InfluxDB and SQLite databases — SQLite mainly as a local backup.
Browse OPC UA node trees or list Modbus registers, subscribe to signals, and record time-series data. Alarm rules, e-mail reports, reference tables and Modbus outputs build on the same signals — all configured through a browser UI.

## Concept

```text
 Sources                 This App                  Storage
 ┌────────────────┐      ┌──────────────────┐      ┌───────────────────┐
 │ OPC UA servers │─────>│ Subscriptions    │─────>│ InfluxDB          │
 │ (PLC / DCS)    │      │ + Polling        │      │ SQLite (backup)   │
 │                │      │                  │      └───────────────────┘
 │ Modbus TCP     │      │ Alarm rules      │       Notifications / Outputs
 │ devices        │      │ Reports          │      ┌───────────────────┐
 └────────────────┘      │ Reference tables │─────>│ E-mail (SMTP)     │
                         │ Outputs          │      │ Modbus TCP server │
                         └──────────────────┘      │ Modbus writes     │
                                  │                └───────────────────┘
                         Web UI @ :8000
                         Dashboard · Browser · Subscriptions
                         Chart · History · References · Outputs
                         Servers · InfluxDB · SQLite · Tags
                         Alerts · Settings
```

The app connects to one or more OPC UA servers and Modbus TCP devices, polls the selected variables and registers at configurable intervals, and writes the values to InfluxDB (and/or SQLite targets). A live chart lets you inspect any signal in real time without recording it.

The same values feed the alarm rules and periodic reports (sent by e-mail), the reference tables, and the outputs: the app can serve values as a Modbus TCP server and write them to external Modbus devices.

---

## Getting Started

### Prerequisites

- Python 3.11+
- At least one OPC UA server (or use the included demo server)
- InfluxDB 2.x instance (optional but intended primary use case, for time-series storage)

### Quick Start

1. **Start the demo OPC UA server** (optional):
   ```
   start_demo_server.bat
   ```
   This creates a virtual environment, installs dependencies, and launches a simulated OPC UA server at `opc.tcp://localhost:48400`.

2. **Start the application**:
   ```
   start_app.bat
   ```
   Opens the web UI at [http://localhost:8000](http://localhost:8000).

3. **Add your OPC UA server** in the Servers tab, then browse and subscribe to signals.

---

## Dashboard

The landing page shows a quick overview of the system state:

- **OPC UA Servers** — all configured servers with connection status (green/red dot) and endpoint URL. Errors are shown inline below each server.
- **InfluxDB Targets** — each target with write mode, row count, last write timestamp, and any errors.
- **Error Log — InfluxDB Field Type Conflicts** (only when there are any) — fields InfluxDB refused because of their type, each with **Convert to …**, **Write to value_…** and ✕; see [Field type conflicts](#field-type-conflicts).
- **Activity** — number of active subscriptions and active alarms.
- **Events** — recent system events (connections, errors, alarm triggers).
- **Incidents** (collapsed) — incidents over time, for a chosen zoom: hours (48), days (31), weeks (26), months (12) or years (5).
  - **Count**: incidents per segment as stacked bars.
  - **Raster** (strip plot): one dot per incident, the segment on x and its time within the segment on y (e.g. day × time of day, month × day of month). Dots closer than a dot merge into one with the number beside it; hovering shows the exact times.
  - Events: none chosen shows all (the 7 most frequent in colour, the rest as "Other"); pick one, add more with **+** (already chosen ones are not offered), remove one with ×. With more than 10 events the picker is a search field. A click on a legend entry hides that series.
  - Counted are every warning and error under Events and each time an alarm came back within its cooldown. They are kept in `events.db` in the data directory without a time limit (other events for 400 days), written every 10 s. Times are shown in the browser's time zone.
- **Log** (collapsed) — the newest log lines, newest first. *All* shows the last 1000 lines since the start (kept in memory); *Warnings and errors* and *Errors* come from `events.db` (the last 20 000 lines), so they include the time before a restart.

Use the Dashboard to verify that all servers are connected and data is flowing to your storage targets.

---

## Browser

The Browser tab lets you explore the OPC UA node tree of each connected server. Expand folders to navigate the address space — every variable, object, and method is displayed with its data type.

For variable nodes, you can:

- **Read** the current value in real time.
- **Subscribe** directly by clicking the subscribe button, which opens the subscription form pre-filled with the node's details.

For folder nodes, you can additionally:

- **⟳ Subscribe dynamically** — every folder row shows a small round ⟳ button. Click it to create a dynamic watcher: the app automatically subscribes to all current child variables and keeps the subscriptions in sync as nodes appear or disappear (see [Dynamic Folder Watchers](#dynamic-folder-watchers) in the Subscriptions section). Before the first scan runs, a dialog offers to add a matching [Name Strip Prefix](#name-strip-prefixes) for the server:
  - **Strip full path** — removes the entire folder path from measurement names
  - **Keep folder name out of prefix** (recommended, default) — keeps the folder's own name in the measurement so multiple watchers sharing a common root stay distinguishable
  - **No trim** — use full node paths as measurement names
  - **Do not subscribe** — cancels; no watcher is created

  The prefix must be chosen before the first scan — InfluxDB can't retroactively rename measurements already written, so changing the prefix afterward would split history across the old and new names.

### Color scheme: manual vs. dynamic

The tree uses one consistent color language (also mirrored on the Subscriptions page):

| Color | Meaning |
|---|---|
| **Green ✓** | Manually subscribed — variable checkbox, name, and badge turn green; a folder checkbox turns green once everything below it is subscribed |
| **Violet ⟳** | Managed by a dynamic folder watcher — managed variables show a violet checkbox, name, and ⟳ badge; the watched folder carries a violet **⟳ auto** pill |
| Blue | Neutral / not subscribed |

Unchecking a **violet (dynamically managed)** variable shows a confirmation first: the watcher would silently re-create the subscription on its next rescan, so to remove it permanently you release the watcher on the folder instead.

The tree loads lazily — child nodes are fetched only when you expand a folder, keeping the UI responsive even for servers with large address spaces. Expanding a folder costs a fixed three OPC UA service calls regardless of how many children it has (attributes, values, and has-children flags are read in bulk), so browsing stays fast even over slow VPN links. There is no limit on the number of children shown per node.

### Structured Variables (PLC Structs)

Some PLCs (notably WAGO/Codesys) expose a struct-typed Variable (e.g. a "MBC" variable whose value is a single custom `ExtensionObject`) that **also** publishes each struct member as its own scalar child Variable. The app detects this automatically: a Variable with a non-scalar data type gets an expand arrow and folder-style checkbox just like an Object, so you can drill down and subscribe to the individual scalar members (`Locked`, `RotSpeed`, `HourOn`, …) instead of the unsupported struct value itself.

---

## Subscriptions

The Subscriptions page has two sections: **Dynamic Folder Watchers** at the top, and the **Active Subscriptions** list below.

### Dynamic Folder Watchers

Instead of subscribing to individual nodes, you can point the app at a folder and it keeps subscriptions in sync automatically:

- **New child nodes** — subscribed automatically on the next rescan
- **Vanished nodes** — their subscriptions are disabled (not deleted), so historical data is preserved
- **Returned nodes** — re-enabled automatically

**Creating a watcher:** open the OPC UA Browser, navigate to a folder, and click the **⟳** button on the folder row. The app immediately scans the folder and creates subscriptions for all current children. The button turns to **✕⟳** (violet) and the folder gets a violet **⟳ auto** pill to indicate it is now dynamically managed. Click **✕⟳** again to remove the watcher (existing subscriptions are kept unless you choose to delete them).

Everything watcher-related is shown in violet throughout the UI — the watcher's **⟳ Active** status badge, the **⟳ dynamic** badge on managed subscriptions, and the managed variables in the browser tree — so it is always obvious which subscriptions are auto-managed and which are manual (green).

The watcher table shows:

| Column | Description |
|---|---|
| **Folder** | Browse path and optional display name |
| **Server** | Which OPC UA server the folder lives on |
| **Rescan Interval** | How often to re-check for new/removed nodes (minimum 15 s) |
| **Managed Subs** | Count of subscriptions created by this watcher |
| **Status** | **⟳ Active** (violet) / Disabled |
| **Actions** | **⟳ Scan now** (rescan immediately, bypassing the rescan interval), Enable/Disable, and Remove (with optional managed-sub deletion) |

The browser and the watchers use a second OPC UA session of their own. When the connection to the server is lost (PLC restart, program download), that session is dropped too and connected anew on the next use; a node that cannot be browsed shows **Browsing failed: …** in the tree (click ↻ on the server row to try again), a folder without children shows **(no child nodes)**. Up to v0.1.17 the tree stayed empty after a connection loss and the watchers picked up no new variables until the app was restarted.

**Scan now** and creating a watcher wait up to 15 s for the scan; a larger folder is scanned on in the background and its subscriptions show up when you reload the page. A scan that fails or times out is tried again after 5 minutes (or after the rescan interval, if that is shorter).

**Read errors:** when reading the signals of a server fails three times in a row although the server counts as connected (for example node ids that are gone after a PLC download), an entry under Events says so, and the old values no longer count as current (alarm rules, outputs and the SQLite snapshot see no value). Another entry follows when reading works again. Text values that are no number are not recorded; the log says so once per signal.

### Active Subscriptions

This section lists all individual subscriptions. Each subscription defines:

| Field | Description |
|---|---|
| **Name** | Human-readable label for the signal |
| **Server** | Display name of the OPC UA server to read from |
| **Node ID** | The OPC UA node identifier (e.g. `ns=2;i=5`) |
| **Measurement** | InfluxDB measurement name, shown with the server's [Name Strip Prefixes](#name-strip-prefixes) already applied (e.g. `TotalPower_kW` instead of `PowerMonitor.TotalPower_kW`) — hover to see the full unstripped name |
| **Interval** | How often to poll the value (e.g. `1 s`, `5 s`) |
| **Write Mode** | `always` writes every poll; `on_change` writes only when the value differs |
| **Heartbeat** | Maximum time between writes even in `on_change` mode |
| **Tags** | Key-value pairs attached to each data point in InfluxDB |

Subscriptions created by a dynamic folder watcher show a violet **⟳ dynamic** badge under the name. Hovering over the badge shows the source folder path.

The **Status** column shows Active/Disabled, plus a red **Offline** indicator when the subscription's OPC UA server is currently disconnected — so you can see at a glance which points are not delivering data right now.

Actions per subscription: **Edit**, **Disable/Enable**, **Delete**.

Use **Check for stale** to verify that all subscribed nodes still exist on their server — useful after OPC UA server updates or address-space restructures.

### Unsupported value types

Structs, arrays, and other non-scalar OPC UA values have no direct InfluxDB/SQLite field representation. If a subscription's node ever returns such a value, the poller skips that write (no data recorded) and logs a one-time warning naming the subscription and its browse path. Dynamic Folder Watchers avoid this automatically by only auto-subscribing to data types allowed in **Settings → Dynamic Folder Auto-Subscribe** (see below) and by drilling into struct Variables to reach their scalar members instead of subscribing to the struct itself.

---

## Chart (Live Scope)

The Chart tab is a real-time oscilloscope for any OPC UA signal — independent of subscriptions. Use it to inspect signals without recording them.

### Selecting Signals

The left column has two parts:

- **From Subscriptions** (only shown if any subscriptions exist) — a filterable flat list of all configured subscriptions, grouped by server. Type in the filter box to narrow by name or server, then check a row to add it to the chart. Uses the same signal-selection mechanism as the tree below, so no separate re-browsing is needed for signals you've already subscribed to.
- **Select Signals** — the same OPC UA server tree as the Browser. Check any variable node to add it to the chart. Uncheck to remove it.

### Controls

| Button | Function |
|---|---|
| **▶ Start** | Begin polling selected signals and plotting |
| **⏸ Pause / ▶ Resume** | Freeze the chart without losing data — useful for inspecting a value with the cursor |
| **■ Clear** | Stop polling and erase all chart data |
| **✕ Unselect All** | Stop charting and remove all signals, legend entries, and buffered data — resets the page to its initial state |
| **⏱ Log Time** | Toggle logarithmic time axis (see below) |

### Settings

- **Interval** — polling period (0.5 s to 10 s)
- **Time frame** — a sliding window (∞, 1 min, 5 min, 10 min, 30 min, 1 h, 5 h, 24 h, 7 d). Polling never stops on its own — older points simply scroll off the left edge as new ones arrive, keeping only the selected window visible. Choose **∞** to keep everything (bounded only by the [memory cap](#memory-safety) below).

### Signal Multiplier

Each signal in the legend has a **multiplier input** (default `1.0`). Change it to scale the signal visually in the chart — useful when plotting signals with very different magnitudes on the same axis.

```
—— PowerMonitor.TotalPower_kW     85.3   ×  [ 1.0 ]
—— PowerMonitor.Frequency_Hz      50.0   ×  [ 2.0 ]
```

The tooltip always shows the **original un-scaled value**, so you can read engineering units directly.

### Logarithmic Time Axis

Toggling **Log Time** compresses the time axis logarithmically:

- The rightmost tick is **1 s** ago (most recent data with full resolution)
- Next tick to the left is **10 s**, then **100 s**, **17 min**, etc.
- Old data compresses into the left side; recent data spreads out on the right

This is useful for keeping the full history visible while maintaining high resolution on recent values.

### Saved Views

A chart configuration (selected signals, multipliers, interval, time window, log/scale mode) can be saved under a name and reloaded later:

- **Save view** — prompts for a name and saves the current state to `config/saved_charts.yaml`
- **Select…** dropdown — lists all saved views
- **Load** — restores the selected view (signals, multipliers, all settings)
- **✕** — deletes the selected view
- **↗** — opens the selected view as a standalone embed in a new browser tab

Saved views are included in the config backup/restore.

### History

The **History** page shows the same signals over the values recorded in InfluxDB: pick a range (15 min to 1 year, from – to, or start + duration), zoom and pan. Each point of the chart covers a time window; the band around the line is the smallest and largest value of the window.

- **Line** — what the line shows per window: **Mean**, **Median** or **Last** value. For true / false signals the mean is the share of the window the signal was on (0.6 = on in 6 of 10 stored values); choose Last to see on / off as it was. The median needs every stored value and is slow for long ranges.
- **Export CSV** — downloads the selected signals of the visible window from InfluxDB: one row per window (as in the chart, or 1 s to 1 day), one column per signal with the chosen Mean / Median / Last, local time and UTC, in the same three formats as the SQLite export.
- **Downsampled buckets** — if InfluxDB tasks copy the bucket into coarser ones (e.g. `raw` 30 days → `medium` one value per minute for a year → `archive` one per 15 minutes forever), enter them at the InfluxDB target in the table *History: levels with downsampled data* — one row per level with the bucket name, its window (*one value per*), how long it keeps the values and optionally the day it has values from — together with the days the main bucket keeps. Any number of levels is possible; **Suggestion** fills in two usual ones. When the form opens, the app asks InfluxDB which levels exist (buckets with a downsampling task) and shows those greyed: their values come from InfluxDB and are changed there. A level that InfluxDB does not have is marked *⚠ not in InfluxDB*; until it exists (create it with *Initialize buckets for archiving* or in InfluxDB), History reads those ranges from the main bucket. **Read from InfluxDB** replaces the table by what it finds (the token needs read access to buckets and tasks); nothing is saved until you press Save. **Initialize buckets for archiving** creates the listed buckets (with their retention) and a task per bucket that copies each window from the main bucket — the last value of every field, and for number fields also the window's mean, minimum and maximum as `<field>_mean`, `<field>_min`, `<field>_max`, where they do not exist yet (the token needs the right to create buckets and tasks); existing buckets and tasks and the main bucket are left as they are. The tasks copy new values only, so a new bucket is noted with `since <date>` and earlier ranges keep coming from the main bucket — do not shorten its retention before the new buckets cover the time you want to keep. To go back to a single bucket, remove the levels from the table and save; buckets and tasks in InfluxDB stay until you remove them there. History and its CSV export then read each range from the coarsest bucket that still has at least one value per point of the chart and reaches back far enough — a year comes from `archive` instead of every stored value. The status line names the bucket. The app only reads these buckets; where the task kept mean, minimum and maximum (tasks created by the app do), line and band are exact; otherwise they are built from the last values the task kept, so short peaks between them are not visible. Both can be mixed in one range without a gap. The newest minutes may be missing until the task has run.
- The border between the signal list and the chart can be dragged (double-click resets it); the list shows each signal's current value.
- **📋 Share** (also on the Live Chart) — the chart as a picture, with a heading (site name, time range, Mean / Median / Last) and the legend below it:
  - **Copy PNG / SVG** puts it into the clipboard: PNG pastes into an e-mail, Word, Teams or PowerPoint; SVG is a vector graphic (pasted as SVG text where the browser cannot copy SVG pictures, e.g. into Inkscape or Figma). The clipboard works on HTTPS or `localhost` only; on plain HTTP (e.g. `http://192.168.1.10:8080`) the picture is downloaded instead.
  - **Download PNG / SVG** saves it as a file.
  - **🔗 Copy link** (History only) copies a link to this view: signals, multipliers, Y axes, Line, source and time range. A view that follows *Last …* stays relative: the link shows the last hours at the time it is opened. With **Fixed time range** (and for any view that does not follow) it shows exactly the range shown now. The view is in the link itself (after `#view=`), nothing is stored on the server; whoever opens it needs access to this app and sees it in place of their own last History view.

### Embedded Chart

Any saved view can be embedded in an external page (dashboard, HMI, wiki) via an iframe:

```html
<iframe src="http://yourserver:8000/chart/embed/{id}" width="100%" height="400"></iframe>
```

The embed auto-starts polling on load, shows a live legend with current values and multipliers, and the view name with a timestamp in the footer bar.

#### Appearance

Append parameters joined by `+` to choose the appearance; order and case do not matter, unknown parameters are ignored:

| Parameter | Values | Default |
|---|---|---|
| Colour scheme | `dark`, `light`, `medium`, `solarized-light`, `solarized-dark`, `system` (follows the viewing device) | `dark` |
| Look | `studio`, `mono`, `contrast` | `studio` |
| Area fill | `shaded` | off |

Examples: `/chart/embed/{id}` (dark, studio), `/chart/embed/{id}/light+shaded`, `/chart/embed/{id}/solarized-dark+contrast+shaded`.

The colours are the same as the app's themes (Settings › Appearance); the embed does not depend on the viewer's app settings.

### Persistence

Chart state (selected signals, data buffers, running/paused state) is preserved when you navigate to other tabs. Return to the Chart tab and polling resumes automatically from where it left off. Only **■ Clear** erases the data.

### Memory Safety

Each signal buffer is capped at 2000 data points. When the limit is reached, the oldest half is decimated (every other point removed), keeping memory usage bounded during long charting sessions.

---

## Reference Tables

The **References** tab keeps characteristic values for later comparison, e.g. at commissioning, after maintenance or for an acceptance test.

- Create any number of tables, each with its own fixed list of signals (= columns) and an optional unit per signal.
- **Capture values** writes one row with the current value of every signal, the time, your name / initials (remembered in the browser) and an optional comment. The values come from the latest poll; a signal that has not been polled yet is read from its server.
- Each value carries a quality: ⚠ = the server was not connected (last known value), – = no value.
- Comments can be changed later; rows are deleted after a confirmation.
- **Export CSV**: all rows, oldest first, with the time in the browser's zone and in UTC; standard (`,` and `.`), Excel German (`;` and `,`) or Excel with decimal point (`;` and `.`).
- **Automatic capture** (optional, per table): a condition like an alarm rule (signal, `<` `=` `>` `<>`, value, delay). Each time it becomes true, one **event** is written: the rows before it (from a buffer in memory, e.g. the last 10 s in 1 s steps), the trigger row with the comment "Auto: …" and optionally rows after it. All rows of an event share its number and show their offset to the trigger (⚡ 3 −2 s); "Delete event" removes them together. The next event needs the condition to clear after the rows after it are written; a condition that is already true when the trigger is saved or the app starts does not count. At most 300 rows before and 300 after; the CSV has the columns Event and Offset (s).
- Rows are stored in `references.db` in the data directory, with each signal's label and unit at capture time, so old rows stay correct when the signals of a table change. Table definitions are in `reference_tables.yaml` (part of the configuration backup); the rows themselves are not in the backup.

---

## Outputs

The **Outputs** tab passes values on to other systems. Each function is a tile that is added with its button and switched on and off on its own; removing a tile switches the function off and keeps its settings. The settings are in `outputs.yaml` (part of the configuration backup).

### Modbus TCP server

The app itself answers as a Modbus TCP server, so a PLC or SCADA system can read values, alarms and status bits from it.

- **Port** `5020` by default (in Docker the port is published by `docker-compose.yml`), **Order** of 32/64-bit values for the whole map; a register can override it. The server answers every unit id.
- The **register map** lists what is where. Addresses are 0-based protocol addresses.

| Kind | What it holds | Where |
|---|---|---|
| **Value** | the latest value of a subscription, `register = value × scale` | holding or input registers; coils or discrete inputs for on/off values |
| **Alarm** | 1 while the condition of an alarm rule holds (after its delay) | coil or discrete input |
| **Write** | a register that clients write into; optionally recorded to InfluxDB (measurement = its name), `value = register / scale` | holding register or coil |

- **+ Signals** adds many subscriptions at once at the next free addresses, optionally each with a status bit. **+ Alarms** adds every alarm rule that is not in the map yet.
- **Status bit** (a discrete input, optional per value): 1 while the value is valid — the subscription is on, its server connected and a value was read. Without a valid value the register keeps its last value and the status bit is 0, so read the two together.
- A value that does not fit the register type (NaN, or 40000 into an `int16`) counts as not valid; it is not clipped.
- **Writable**: clients may write the registers of kind *Write*. Every other write is refused, all of them when the server is not writable.
- Two entries must not use the same register; the page marks the one that overlaps.
- **Export CSV** downloads the register map for whoever programs the reading side.

### Write to Modbus devices

Values and alarm states are written to external Modbus devices. The device is a Modbus server of the **Servers** page, whose connection is used, so add it there first.

- Each entry names a source (a subscription or an alarm rule) and a target: holding register or coil, 0-based address, type, order and scale (`register = value × scale`), optionally a unit id other than the device's.
- A value is written when it changes and again after the **Resend unchanged** time (60 s by default; it can be switched off, then only on change), so a device that was restarted gets every value back. After a reconnect and after a target was edited, the value is written again as well.
- **Status coil** (optional): a coil on the device that is 1 while the value is valid. Without a valid value nothing is written to the register and the status coil is set to 0.
- The master switch of the tile stops all writing. The page shows per entry what was written last and when, or why not.
- **Alarm entries** never leave a 1 behind: a deleted or disabled alarm rule counts as "no alarm" (0 is written), and when an alarm entry is switched off or deleted, or the master switch is turned off, an alarm output that was 1 is set to 0 once.

> Writing changes values in another device. Check the target addresses against the device documentation before switching it on.

---

## Servers

Configure the servers the app reads from — OPC UA servers and Modbus TCP devices (see [Modbus TCP](#modbus-tcp)). For OPC UA:

- **Display Name** — friendly name shown in the UI
- **Endpoint URL** — the OPC UA endpoint (e.g. `opc.tcp://192.168.1.10:4840`)
- **Security Policy** — `None`, `Basic256Sha256`, etc.
- **Authentication** — anonymous or username/password

Servers connect automatically on startup. Connection status is shown on the Dashboard and as a green/red dot throughout the UI.

### Name Strip Prefixes

If all subscriptions on a server share a common leading path segment (e.g. `Factory.Site_A.ProductionArea`), you can configure it as a strip prefix. The app removes the prefix from the measurement name before writing to InfluxDB, keeping names short.

Use the **Suggest** button to auto-detect the longest common prefix across all current subscriptions for that server. Click **Use this** to apply the suggestion directly to the input field.

Creating a Dynamic Folder Watcher also offers to add a prefix automatically — see [⟳ Subscribe dynamically](#browser) in the Browser section.

### InfluxDB field types

OPC UA data types are mapped to InfluxDB field types as follows:

| OPC UA type | Python | InfluxDB field type |
|---|---|---|
| Float / Double | `float` | float |
| Int16 / Int32 / Int64 / UInt* | `int` | integer |
| Boolean (default) | `bool` | boolean (`true`/`false`) |
| Boolean + **Log as 0/1** | `int` | integer (`0`/`1`) |

The **Log booleans as integer 0/1** option is available per server in the server edit form. Use it when:
- Your InfluxDB bucket already has these fields stored as integers (from a previous version of this app), or
- You want to apply arithmetic Flux functions (`mean()`, `sum()`) on boolean signals.

> **Schema conflict warning:** InfluxDB locks the field type on the first write. Switching a field between boolean and integer (or any other type combination) causes a field type conflict. By default the app then converts the values of that field to the stored type; see [Field type conflicts](#field-type-conflicts).

---

## Modbus TCP

Besides OPC UA, the app reads Modbus TCP devices. A device is added on the **Servers** tab with **Protocol: Modbus TCP**; its registers then behave like any other subscription — they are recorded to InfluxDB and SQLite and can be used in charts, alarm rules, reports, reference tables and outputs.

### Device settings

- **Host / IP** and **Port** — address of the device (port `502` by default; `host:port` in the host field works too)
- **Unit ID** — default unit / slave id of the registers (a register can use another one)
- **Timeout** — per request
- **Byte / word order** — default order of 32/64-bit values: `ABCD` (big-endian), `CDAB` (word swap), `BADC` (byte swap) or `DCBA` (little-endian)
- **Max. registers / read** (125 by protocol; some devices accept fewer) and **Max. gap** — registers that lie close together are read in one request, reading up to this many unused registers along
- **Write function** — function code used when the app writes to the device (Outputs): automatic (`0x06` for one register, `0x10` for several; coils `0x05` / `0x0F`), always `0x10` / `0x0F`, or always `0x06` / `0x05` with one request per register. Reading is set per register by its area: coil `0x01`, discrete input `0x02`, holding register `0x03`, input register `0x04`
- **Addresses count from** `0` (protocol addresses) or `1` (the first register is 1, as many manuals count). It changes how the register editor and the Register view show and take addresses; stored addresses and import / export lists stay 0-based
- **Register view** (button **View** in the server row) — for commissioning a device: add blocks of registers by mode (coil `0x01`, discrete input `0x02`, holding `0x03`, input `0x04`), start and length, with a default format (Dec, Dec ±, Hex, Bin, Float). Mode, start and length apply as soon as they are changed, ◀ ▶ step to the neighbouring block, and each register can get its own format. A click on a value of a holding register or coil writes a new one to the device (typed in the register's format, after a confirmation; not while the server is disabled). The blocks are read only while the page is open and are **not recorded**: they are no subscriptions and write nothing to InfluxDB. Values that change are highlighted
- A **new register** on the Registers page is set up inactive: tick its box (or **All on**) to record it
- **Registers page, for all (or the filtered) registers at once:** **Interval…** sets the polling interval, **Export text** gives the list as semicolon-separated text that **Paste list** takes back, **Delete all** removes them. In the Register view each block can have its own read rate (**Read**); the rate at the top applies to the others

### Registers

Each register has:

- **Name**, and optionally a **Measurement** (the name is used otherwise)
- **Area** — holding register, input register, coil or discrete input
- **Address** — the 0-based protocol address (register `40001` in Modicon numbering is holding register `0`)
- **Type** — `int16`, `uint16`, `int32`, `uint32`, `float32`, `int64`, `uint64`, `float64` or `bool`
- **Bit** (0–15) — a single bit of a register as an on/off value, e.g. from a status word; several bits of one register can be added in one step
- **Order** — only if it differs from the device's default
- **Scale** and **Offset** — `value = raw × scale + offset`
- **Unit ID** and **Interval** — only if they differ from the device's defaults

The form reads the register as it is being set up and shows the result, so type, order and scaling can be checked against a known value before saving. The list shows the latest value of every register and the device's error text if one cannot be read (e.g. *illegal data address*). A register that cannot be read has no value: it is not recorded, and alarms and outputs treat it as not valid.

### Many registers at once

- **Paste list** takes a register table copied from a spreadsheet, a manual or an AI answer: a Markdown table, tab / semicolon / comma separated text with a header line, or JSON. Column names are matched loosely in English and German (e.g. *Adresse*, *Datentyp*, *Faktor*), and Modicon numbers (`40001`), hex addresses and scales like `1/10` are understood. A preview shows every row and what is wrong with it before anything is added.
- The dialog offers a ready-made prompt: give it to an AI together with the device's Modbus documentation, and paste the table it returns.
- **Export CSV** / **Import CSV** save and load the register list; on import, a row whose name already exists updates that register.

### Trying it out

`python demo_modbus.py` starts a small Modbus TCP device with changing values on port `5020`; `python demo_modbus.py 5021` uses another port, e.g. when the app's own Modbus server (Outputs) already listens on `5020`.

---

## InfluxDB

Configure InfluxDB 2.x write targets:

- **URL** — InfluxDB instance URL (e.g. `http://localhost:8086`)
- **Organization** — InfluxDB organization name
- **Bucket** — target bucket for data points
- **Token** — authentication token. The token field offers two modes:
  - **Direct token** — entered as a password, stored in plaintext in `config/influxdb.yaml`
  - **Environment variable** — enter a variable name (e.g. `INFLUXDB_TOKEN`), stored as `${INFLUXDB_TOKEN}` in YAML and resolved at runtime from the process environment. If the variable isn't actually set in the process, the app fails loudly (clear error in the Test/Retention result and in `status.last_error`) rather than silently sending the placeholder text as the token.
- **Write Mode** — `always` or `on_change` (default for subscriptions that don't override)

Multiple InfluxDB targets can be configured to write the same data to different instances or buckets. Each target can use a different environment variable for its token (e.g. `INFLUX_TOKEN_1`, `INFLUX_TOKEN_2`).

**What the token must be allowed to do** (InfluxDB: *Load Data → API Tokens → Generate → Custom API Token*):

| For | Rights |
|---|---|
| Recording values | write on the target's bucket |
| History, its CSV export, reports | read on the target's bucket |
| Long ranges in History | read on every History level bucket (e.g. `medium`, `archive`); without it History falls back to the target's bucket and says so |
| *Read from InfluxDB* and the greyed levels in the table | read buckets, read tasks. The token dialog of the InfluxDB web UI only offers buckets (its `_tasks` entry is the bucket with the tasks' run logs, not this right); read tasks can be given with the CLI (`influx auth create … --read-tasks`) or by an All Access token. Without it, enter the levels by hand or with *Suggestion* — History works the same |
| *Initialize buckets for archiving* | create buckets and tasks, plus what the new tasks need (read the target's bucket, write the new ones) — an All Access token is the simple way and can be replaced by a smaller one afterwards |
| *Retention* | read and change the target's bucket |

The smallest token for normal operation has write and read on the target's bucket and read on the level buckets. With it the app cannot change other buckets, tasks, retention or tokens and cannot create or delete buckets. InfluxDB has no right that only adds values: write on a bucket also allows overwriting and deleting values in that bucket. The app itself only adds new values and never deletes.

**Security note:** Direct tokens are stored in plaintext in `config/influxdb.yaml`. For production deployments, use the "Environment variable" option instead. Inject the actual token via Docker environment variables, `.env` files (excluded from version control), or your deployment platform's secret management.

### Field type conflicts

InfluxDB fixes the type of a field (boolean, integer, unsigned, float or string) with its first value. When the same field later arrives with another type, InfluxDB refuses those values with `422 Unprocessable Entity` ("field type conflict"); all other values of the same write are still stored (partial write).

**Typical causes**

| Situation | Arrives → stored |
|---|---|
| **Log booleans as integer 0/1** switched on or off for a server, a Modbus coil read as register, a PLC variable changed from BOOL to INT | integer ↔ boolean |
| An OPC UA variant that changes between Int32 and Double, a Modbus register switched from `int16` to `float32` | integer ↔ float |
| A device that sends text such as `"Err"` or `"N/A"` in a fault | string ↔ number |

**What the app does: automatic conversion (default)**

With **Convert on field type conflicts** on (target settings, on by default):

1. A value arrives with another type than InfluxDB has for its field. InfluxDB refuses it; this one batch of that field is lost.
2. The app reads measurement, field and both types from InfluxDB's answer and adds a rule **convert** for exactly this measurement and field. The rule is saved in `influxdb.yaml` at once and works without a restart.
3. An entry under **Events** names the field and the conversion, e.g. *Field type conflict on PLANT.MBC.Locked.value (integer arrives, boolean stored): values are now converted to boolean*.
4. From the next write on, each value of this field is written in the stored type, so the history of the field goes on without a gap.

The rule only concerns this one field of this one measurement on this one InfluxDB target; other fields, measurements and targets are not touched. Values that already have the stored type are written unchanged.

**Conversion rules**

| Stored type | from a number | from a boolean | from text |
|---|---|---|---|
| boolean | 0 → `false`, anything else → `true` | — | `true` `1` `on` `yes` → `true`, `false` `0` `off` `no` → `false` (case and spaces ignored) |
| integer | rounded (2.7 → 3) | `false` → 0, `true` → 1 | read as a number, then rounded |
| unsigned | rounded; negative values are not written | `false` → 0, `true` → 1 | read as a number, then rounded |
| float | 5 → 5.0 | `false` → 0.0, `true` → 1.0 | read as a number |
| string | `"5"`, `"1.5"` | `"true"`, `"false"` | — |

A value that cannot be converted (text `"N/A"` as a number, `NaN` or infinity, a negative value as unsigned) is not written. The InfluxDB page counts these values per target (*… values could not be converted and were not written*); they do not cause a new conflict.

**Deciding yourself**

With the setting off, conflicts are listed on the **Dashboard** (*Error Log — InfluxDB Field Type Conflicts*). Each row offers:

- **Convert to …** — the rule above for this field.
- **Write to value_int** (or `_float`, `_bool`, `_str`, after the type that arrives) — values of the other type go to a field of their own next to the original one; values of the stored type stay in the original field. Use it when the other type carries information of its own, e.g. fault texts next to measured values.
- **✕** — dismiss the entry without a rule, e.g. after the field was deleted in InfluxDB (Data Explorer → Delete Data, filtered by measurement and field); InfluxDB then takes the new type with the next value.

**Convert all** above the list adds a convert rule for every listed conflict.

**Rules on the InfluxDB page**

All rules of a target are listed under it on the **InfluxDB** page: field, *converted to …* or *other types to …_int / _float / _bool / _str*, and ✕ to remove a rule. Without the rule, values are written in their own type again — which brings the conflict back unless the field was deleted in InfluxDB first. A rule can be changed by removing it; the next conflict then adds it again (automatic) or lists it again (manual).

**For all targets: `INFLUX_AUTO_CONVERT`**

| Value | Effect |
|---|---|
| not set or empty | the setting of each target decides (on by default) |
| `true` (`1`, `on`, `yes`) | conversion on for every target |
| `false` (`0`, `off`, `no`) | conversion off for every target: conflicts are listed on the Dashboard |

When the variable is set, the checkbox in the target's edit form is shown read-only with a note; the setting stored for the target is kept and used again once the variable is removed.

**Notes**

- Converting loses information that the stored type cannot hold: integer 2 becomes `true`, float 2.7 becomes integer 3. Choose **Write to value_…** where that matters.
- **Type-safe field names** (target settings) gives every type its own field (`value_float`, `value_integer`, …) from the start, so conflicts do not arise; rules are then not used.
- The values of the batch in which a conflict first shows up are lost; a rule acts from the next write on.

### Retention & Shard-Group Duration

Each target has a **Retention** button that opens a panel to view and edit the bucket's settings directly from InfluxDB (no local caching — always reads live):

- **Retention Duration (days)** — how long InfluxDB keeps data before deleting it; `0` = keep forever
- **Shard Group Duration** — **Auto** (recommended; InfluxDB picks a size based on the retention duration) or **Manual** (explicit size in hours)

Since this uses InfluxDB's bucket-management API (not the write path), it requires a token with `buckets:read`/`buckets:write` permission — a write-only token will show a permission error when opening the panel, but can still submit new values blind.

---

## SQLite

Configure local SQLite file targets for data recording:

- **File Path** — where to write the SQLite database file
- **Table Name** — table for data points
- **Total Rows** — shows the total row count across all tables in the database file (not just the current session)
- **Keep rows (days)** — rows older than this are deleted every hour, so the file does not grow without end on an edge device (365 for a new target; 0 = keep forever, the default of targets made before v0.1.18)

The **Historical Data Viewer** link at the bottom opens a query interface where you can select signals and time ranges from your SQLite data, and visualize the results as time-series charts.

### CSV Export

Each SQLite target has an **Export CSV** button. Its dialog lets you choose:

- **Signals** — all or a selection (with search)
- **Time range** — entered in local time; the file has the time in UTC
- **Downsampling** — none (every snapshot) or 1 min / 5 min / 15 min / 1 h / 1 day, as average, minimum, maximum or last value
- **Format** — standard (`,` and `.`), Excel German (`;` and decimal comma) or Excel with decimal point (`;` and `.`); both Excel formats open directly in Excel
- **ZIP** — optionally packed

The dialog estimates rows and size before the download and warns above 50 MB and above Excel's row limit; exports over 1 GB are refused. Signals of several servers are merged into one file on their timestamp.

Column headers use the current subscription measurement names. Columns for deleted subscriptions fall back to the raw sanitized column name.

---

## Tags

In InfluxDB, a **tag** is a key-value string pair that is indexed and stored alongside every data point. Tags are the primary way to filter, group, and aggregate data in queries. This app supports three independent tagging mechanisms that can be combined freely.

---

### Overview of tag sources

```
Data point written to InfluxDB
├── Measurement (from subscription, e.g. "Line_0.Speed_rpm")
├── Field      (value, e.g. 1234.5)
└── Tags
    ├── Central tags     (Tags config — reusable, activated per subscription)
    ├── Server tags      (Servers config — fixed per server, always applied)
    └── Per-sub tags     (Subscription config — inline, e.g. node attributes)
```

All three sources are merged before writing. If the same key appears in more than one source, per-subscription tags win over server tags, and server tags win over central tags.

---

### 1. Central Tags (Tags config tab)

Central tags are **reusable, named tag definitions** that you define once and then activate on any number of subscriptions. They come in two variants: static and dynamic.

#### Static central tags

A static tag always carries the same hard-coded value, regardless of which node it is attached to.

**Example use cases:**

| Key | Value | Purpose |
|---|---|---|
| `site` | `Building_A` | Group data by physical location |
| `line` | `ProductionLine_1` | Label the production line |
| `env` | `production` | Distinguish production data from test data |

Static tags are useful when a fixed label applies to an entire subscription or a group of subscriptions.

#### Dynamic central tags

A dynamic tag reads its value **live from a sibling OPC UA node** at poll time. Instead of a fixed string, you supply a **relative browse path** pointing to the node whose current value should become the tag value.

**How the relative path works:**

The path is resolved relative to the browse path of the subscribed node:

| Syntax | Meaning |
|---|---|
| `./SiblingName` | A node at the same level as the subscribed node |
| `../ParentSibling` | One level up, then into a sibling |
| `../../Area/Tag` | Two levels up, then down into a sub-path |

**Example:**

Your OPC UA tree looks like this:
```
ProductionArea/
  Line_0/
    Speed_rpm          ← subscribed node
    RecipeName         ← sibling node holding the current recipe
    ActiveBatch        ← sibling node holding the current batch ID
```

Define a dynamic tag:
- **Key:** `recipe`
- **Relative path:** `./RecipeName`

Every data point written for `Line_0.Speed_rpm` will carry the tag `recipe = "Recipe_A"` (or whatever `RecipeName` currently reads). When the recipe changes on the PLC, the tag value changes automatically on the next poll.

**Why dynamic tags matter:** InfluxDB data is partitioned by tag values, so you can later query "all speed data recorded while Recipe_B was active" with a simple `filter()` — even though you never explicitly wrote a recipe-aware subscription. The batch/recipe context is automatically embedded in every data point.

> **Implementation note:** The resolved value is cached after the first successful read and reused for subsequent polls. Changes to the referenced node take effect on the next cache refresh (restart or reconcile).

#### Activating central tags on subscriptions

Tags defined in the Tags config are **not automatically applied to every subscription**. Instead, each subscription has an explicit activation list. This lets you use the same tag definition selectively:

- A tag with **Default active: on** is activated automatically on every new subscription created via the browser.
- Tags can be toggled on or off per subscription in the subscription list (badge toggle).
- Disabling a tag on a specific subscription stops writing that tag for that subscription without affecting others.

---

### 2. Server Static Tags (Servers config)

Static tags can also be defined directly on a server. They are applied to **every data point from any subscription on that server**, without needing to activate them per subscription.

**Typical use:** stamp all data from a server with a fixed label.

```
server:  MyPLC_Line1
tags:    plc = "Siemens_S7_300"
         plant = "Hamburg"
```

Every subscription on `MyPLC_Line1` automatically carries `plc` and `plant` on each write. You do not need to configure anything per subscription.

---

### 3. Per-Subscription Tags (Subscription inline tags)

Each subscription can also carry its own inline tags, defined directly in the subscription's InfluxDB config. These can be:

- **Static** — a fixed string value
- **Node attribute** — a value read from the OPC UA node's own metadata (e.g. `BrowseName`, `DisplayName`, `Description`, `NodeId`)

Node-attribute tags are resolved once per polling cycle from the node's OPC UA attributes and are useful for embedding node metadata directly into the data point without maintaining a separate OPC UA subscription for it.

---

### Choosing the right tag mechanism

| Scenario | Recommended approach |
|---|---|
| Label all data from one server (e.g. plant name) | Server static tag |
| Label a group of subscriptions with a shared fixed value | Central static tag |
| Embed a changing runtime value from the PLC (batch, recipe, operator) | Central dynamic tag |
| Embed OPC UA node metadata (browse name, description) | Per-subscription node-attribute tag |

### Tags for many subscriptions at once

- **Subscriptions page:** filter the list by text (name, measurement, node ID), server, origin (manual or a dynamic folder) and tag state (on / off / not assigned). "Tag for all shown" then switches a tag **on**, **off** (kept but inactive) or **removes** it for every subscription shown, after a confirmation with the count. The filter is kept while you move between pages.
- **Dynamic folders:** the Tags column of a folder watcher switches a tag on or off for all subscriptions of that folder, and new subscriptions the watcher finds later get it as well (in addition to the "Default Active" tags). This overrides individual settings of that folder's subscriptions.
- **Tags page:** "Active on" shows how many subscriptions use a tag; "All on", "All off" and "Remove from all" act on every subscription.

Changes apply from the next written value; values already stored in InfluxDB keep their tags.

---

## Alerts

The Alerts page (**Watchdog & Alarm Rules**) covers the watchdog, alarm rules, the stale value watchdog and periodic reports:

### Watchdog

The watchdog monitors the gap between data writes and triggers an email alert when no new values have been written for a configurable duration. Useful for detecting silent failures (server disconnect, polling stall, network outage). Every loss and recovery is mailed (the watchdog keeps its own state, so a second outage soon after the first is mailed too); a mail that fails because the SMTP server cannot be reached is sent again every 5 minutes until it goes out.

### Alarm Rules

Define threshold conditions on any subscribed signal (e.g. `TotalPower_kW > 100`). When the condition becomes true the alarm activates; when it clears the alarm deactivates. Active alarms are shown on the Dashboard. The threshold is a number (`80.5`; a decimal comma `80,5` is accepted) or `true` / `false`; anything else is refused when the rule is saved.

**Value history:** while the rows after an alarm are collected, the condition keeps being checked (the alarm output on the Outputs page follows it); an occurrence in that time is listed under Events and alerted afterwards like one within the cooldown.

**Once (latch)** fires once when the condition becomes true and again only after it has cleared; without latch (**repeat**) the rule fires again every cooldown while the condition holds.

**Cooldown** (both modes): after an alert the rule stays quiet for this many seconds, so a fault that comes and goes quickly (e.g. during commissioning) sends one alert instead of one per occurrence. Each occurrence within the cooldown is listed under Events without an alert; if the condition still holds when the cooldown is over, the alert follows then. Up to v0.1.16 the cooldown applied to repeat rules only.

**Quiet setup** (on by default): if the condition is already met when a rule is saved, edited or enabled, that counts as already reported, so setting up a rule does not send a mail right away. The cooldown starts as with an alert: a latch rule alerts once the condition has cleared and comes back, a repeat rule while it holds, both after the cooldown. An entry under Events notes it. Without quiet setup the rule alerts at its first check.

Email notifications for both Watchdog and Alarm Rules are sent via the SMTP config in **Settings** (see below).

### Reports

Daily, weekly and monthly e-mails with figures of selected signals from InfluxDB, set up at the bottom of the Alerts page. Each report has its own name, signals, periods and recipients.

| Kind | Figures |
|---|---|
| **Trend value** (e.g. power, temperature, pressure, flow) | time-weighted mean and its change to the period before, minimum and maximum with their time, optionally the **integral** = value × hours with a factor and unit (e.g. power → energy with `0.001` for W → kWh, flow m³/h → volume m³) and its change |
| **Event** (on/off signal, e.g. an error or alarm bit) | number of rising edges (off → on), or optionally falling edges (on → off), and the time the signal was on, each with the period before. Any value other than 0 / `false` counts as on; the value before the period counts too, so an edge right at the start is seen |
| **Counter reading** (e.g. energy, volume or operating-hours meter) | reading at the end of the period, reading at the last report, the difference (e.g. the energy of the day), the difference of the period before and the change between the two |

- **When:** at the send time (default `00:15`) after the end of a period: daily for the day before, weekly on Monday for the week before (Mon–Sun), monthly on the 1st for the month before. If the gateway was off at that time, the report goes out when it runs again; nothing is sent twice. A new report starts with the next period.
- **Time base:** local time of the machine or UTC. In Docker the container runs on UTC unless the `TZ` variable is set, e.g. `TZ=Europe/Berlin`.
- **Values written on change:** a value holds until the next one, so mean and integral weight each value by how long it held, and a value that has not changed for a long time still counts.
- **Preview** shows the report of the last completed period in the browser; **Send now** mails it right away without changing the schedule.
- Sending uses the SMTP settings (see below); what was sent is kept in `reports_state.json` in the data directory.

---

## Settings

The Settings page (⚙ in the navbar) consolidates application-wide configuration:

### Site Identity

- **Site Name** — a short label shown in the browser tab title and email alert subjects (e.g. `Factory A`). Can be overridden via the `SITE_NAME` Docker environment variable (the env value takes precedence over the UI setting).

### Dynamic Folder Auto-Subscribe

Choose which OPC UA scalar data types (Boolean, Int16–UInt64, Float, Double, String, DateTime) Dynamic Folder Watchers are allowed to auto-subscribe to. Deselect types you never want recorded.

- **DateTime is off by default** — the app cannot currently write datetime values to InfluxDB/SQLite, so subscribing to them would only create subscriptions that never record data.
- **String is off by default** — numeric/boolean I/O is the common case for auto-discovery; string signals are usually intentional and best added explicitly rather than picked up automatically.

Structs, arrays, and other non-scalar types are never auto-subscribed regardless of this setting — see [Structured Variables](#structured-variables-plc-structs) above.

### Email (SMTP)

Configure the outgoing mail server used by Watchdog and Alarm Rule notifications:

- **Enable email sending** — master switch. When off, no email is ever sent (Watchdog and Alarm Rules still evaluate normally), but **Send Test Email** still works so you can verify configuration before turning it on.

| Field | Description |
|---|---|
| **SMTP Host** | Mail server hostname or IP |
| **Port** | Usually 587 (STARTTLS) or 465 (SSL) |
| **TLS** | Enable STARTTLS |
| **Username / Password** | SMTP credentials |
| **From Address** | Sender address |
| **To Addresses** | One recipient per line |

Use **Send test email** to verify the configuration immediately.

> **Security note:** SMTP credentials are stored in plaintext in `config/alerts.yaml`. For production deployments inject them via the `SMTP_USERNAME` / `SMTP_PASSWORD` environment variables instead.

### Backup & Restore

- **Export** — downloads a `.zip` containing all YAML config files: servers, subscriptions, InfluxDB/SQLite targets, tags, alert rules, saved chart views, dynamic folder watchers, and app settings
- **Import** — upload a previously exported `.zip` to restore configuration

Use backup to migrate between instances or to keep versioned snapshots of your setup.

---

## Performance & Communication

The app is designed to stay responsive over slow links (e.g. a PLC reached through an IXON VPN) and to keep the load on the OPC UA server low:

- **Batched polling** — subscriptions are grouped per server and polling interval, and each group is read with as few OPC UA Read service calls as possible per cycle. Requests are split into chunks that respect the server's operation limits (`MaxNodesPerRead` / `MaxNodesPerBrowse`, read from the server after connecting, 100 if it reports none, or set per server in its settings) — PLCs reject larger requests; this splitting is transparent and never drops nodes. 100 subscriptions at 1 s therefore cost ~1 request/s instead of 100.
- **Bulk browsing** — expanding a folder in the Browser costs a fixed 3 service calls regardless of the number of children.
- **Batched chart reads** — the live chart serves values from the polling cache where possible and batches any remaining live reads into one call per server.
- **HTTP compression & caching** — all responses are gzip-compressed and static assets (including the ~1 MB chart library) are cached immutably with version-busting, so remote page loads stay small.
- **SQLite tuning** — snapshot targets use a persistent connection with WAL mode and an index on the time column, so Data Viewer queries stay fast as files grow, and the dashboard's row counts are cached instead of re-counting on every refresh.

---

## Docker Deployment

```bash
docker build -t opcua2influx .
```

Copy `.env.example` to `.env`, fill in your values, then:

```bash
docker compose up -d
```

`INFLUXDB_TOKEN` and `INFLUXDB_ADMIN_PASSWORD` are optional, and there are no built-in defaults. With `INFLUXDB_ADMIN_PASSWORD` set (8 characters or more), a new InfluxDB is set up automatically (user `admin`, org `myorg`, bucket `opcua`) with `INFLUXDB_TOKEN` as its admin token. Without it, InfluxDB starts empty: create the user in its own web UI at `http://localhost:8086` and enter the token it shows in this app's UI (InfluxDB target). InfluxDB (port 8086) is published on `127.0.0.1` only; set `INFLUXDB_BIND=0.0.0.0` to reach it from other machines. The app runs as an unprivileged user inside the container (`APP_RUN_AS_ROOT=1` keeps root).

Minimal `.env` example with multiple alert recipients:

```env
INFLUXDB_TOKEN=my-secret-token
INFLUXDB_ADMIN_PASSWORD=a-long-password
SITE_NAME=Plant North
SMTP_HOST=smtp.example.com
SMTP_PORT=587
SMTP_TLS=true
SMTP_USERNAME=alerts@example.com
SMTP_PASSWORD=secret
SMTP_FROM=alerts@example.com
SMTP_TO=operator@example.com,manager@example.com,oncall@example.com
```

All sensitive values are read from `.env` and never baked into the image. Environment variables:

| Variable | Default | Description |
|---|---|---|
| `APP_HOST` | `0.0.0.0` | Bind address |
| `APP_PORT` | `8000` | HTTP port |
| `APP_CONFIG_DIR` | `/config` | Configuration directory |
| `APP_DATA_DIR` | `/data` | Data directory |
| `INFLUXDB_TOKEN` | — | InfluxDB auth token (or any name configured per target) |
| `SITE_NAME` | — | Site label shown in browser tab and email subjects |
| `INFLUX_AUTO_CONVERT` | — | `true` / `false`: convert values on new InfluxDB field type conflicts, for all targets (overrides the target setting, which is on by default) |
| `SMTP_HOST` | — | SMTP server hostname |
| `SMTP_PORT` | — | SMTP port (e.g. `587`) |
| `SMTP_TLS` | — | Enable STARTTLS (`true` / `false`) |
| `SMTP_USERNAME` | — | SMTP login username |
| `SMTP_PASSWORD` | — | SMTP login password |
| `SMTP_FROM` | — | Sender address for alert emails |
| `SMTP_TO` | — | Recipient address(es), comma-separated (e.g. `op@site.com,mgr@site.com`) |

When an SMTP env var is set it takes precedence over the value saved in the UI. The Settings page shows affected fields as read-only with the active env var displayed inline.

---

## IXON SecureEdge Pro Deployment

The app can run on the IXON SecureEdge Pro edge gateway (ARM64). See `IXON_DEPLOYMENT.md` for a detailed step-by-step guide.

### Gateway IP Address

The default gateway IP is `192.168.140.1`. If your gateway uses a different IP, you need to adapt in two places:

1. **Docker Desktop insecure registry** — replace `192.168.140.1:5000` with your gateway IP in the Docker Engine config
2. **Build script** — set the `EDGE_IP` environment variable before running the build script:
   - Linux/macOS: `EDGE_IP=10.0.0.50 ./build_and_push_edge.sh`
   - Windows: edit the `set EDGE_IP=` line in `build_and_push_edge.cmd`

### Quick Start

1. Add `"insecure-registries": ["<gateway-ip>:5000"]` to Docker Desktop settings and restart
2. Run the build script:
   - Linux/macOS: `./build_and_push_edge.sh`
   - Windows: `build_and_push_edge.cmd`
3. Open the gateway web interface, create a container from the pushed image
4. Configure: Bridge networking, port 8000, named volumes for `/config` and `/data`

### Constraints

- No `cap_add` or `privileged` — not supported on the SEP
- No bind mounts — use named volumes only
- OPC UA servers must be reachable from the gateway's network

---

## Demo Server

The included `demo_server.py` simulates an OPC UA server with realistic industrial data structured in a deep hierarchy. All values update every 0.5 s with sine-wave dynamics and noise.

Start it with `start_demo_server.bat` or `python demo_server.py`.

### Node tree

```
Factory/
  Site_A/
    ProductionArea/
      Line_0..2/
        Status, Speed_rpm, ProductCount, Alarm, CycleTime_ms
        RecipeName, ActiveAlarm, OperatorID
        Drives/
          Main/   Running, Speed_rpm, Current_A, Temp_C
          Feed/   Running, Speed_rpm, Current_A, Temp_C
        Conveyor/ Running, Speed_ms, Load_kg
        QualityControl/ InspectionOK, RejectCount, CameraOnline
  Site_B/
    Utilities/
      HeatExchanger_0..1/ InletTemp_C, OutletTemp_C, FlowRate_m3h, Pressure_bar, Efficiency_pct, Pump_Running
      WaterTreatment/
        Tank_0..2/ Level_pct, Temperature_C, Pressure_bar, InletValve_Open, OutletValve_Open

PowerGrid/
  Mains/ TotalPower_kW, Phase1..3_V/A, Frequency_Hz, PowerFactor
  UPS/   BatteryLevel_pct, OnBattery, EstRuntime_min

TestBench/
  Sensors/
    Pressure/     Ch_0..2/    Raw, Filtered, Alarm
    Temperature/  Pt100_0..1/ Value, Offset, Ok
    Flow/         FT_001..2/  Flow_m3h, Velocity_ms, Totalizer
  Array/
    Subarray_0..1/ Struct_0..1/ BoolValue, IntValue, FloatValue, StringValue
```

### Suggested strip prefixes for testing

The deep hierarchy is well-suited for testing the **Name Strip Prefixes** feature (configured per server). Configure one or more prefixes to shorten measurement names in InfluxDB:

| Strip prefix | Example result |
|---|---|
| `Factory.Site_A.ProductionArea` | `Line_0.Drives.Main.Speed_rpm` |
| `Factory.Site_B.Utilities` | `HeatExchanger_0.InletTemp_C` |
| `TestBench.Sensors` | `Pressure.Ch_0.Raw`, `Flow.FT_001.Flow_m3h` |
| `PowerGrid` | `Mains.TotalPower_kW`, `UPS.BatteryLevel_pct` |

### Dynamic tag opportunities

`RecipeName`, `ActiveAlarm`, and `OperatorID` are string nodes that change value during the simulation — ideal for testing dynamic central tags:

| Tag key | Relative path (from a `Line_N` child node) | Effect |
|---|---|---|
| `recipe` | `./RecipeName` | Tag each data point with the current recipe |
| `operator` | `./OperatorID` | Tag each data point with the logged-in operator |
| `alarm` | `./ActiveAlarm` | Tag each data point with any active alarm string |
