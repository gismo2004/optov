# Changelog

What changed for someone using OptoV, release by release. Internal work -- refactoring,
formatting, tooling -- is not listed; the commit history has it. Versions follow semantic
versioning and stay at 0.x while the integration is in beta.

The **Unreleased** section is written as the changes are made, one line per change, so that a
release is a matter of giving the section a number rather than of reconstructing weeks of
commits.

## [Unreleased]

## [0.11.1] - 2026-12-20

### Fixed
- Setup on Home Assistant 2026.12 no longer stalls for several seconds, and the log no longer
  fills with `DeviceInfo` deprecation warnings: device information is no longer read or
  changed like a dictionary. On the development controller setup went from 12 to 6 seconds,
  and Home Assistant stays responsive during it.

## [0.11.0] - 2026-12-08

### Added
- A reading can be made writable: *Custom entities → Make a reading writable*, or the
  `writable:` section of the custom entities file. For values the catalog lists as a status
  only but the controller acts on when written, such as party and economy mode on older
  controllers. A reading with named values becomes a select or a switch, a binary sensor a
  switch, next to the reading, which stays as it is.
- The controller's own reset and restart commands: *Controller settings → Reset and restart*.
  All settings to the delivered state, the operating settings of a heating circuit, a restart,
  counters set back, whichever the controller has. Each is sent only after a question that also
  says when the settings were last saved, or that they never were. Needs a catalog rebuilt
  with the current VExtractor (structure 5); with an older one everything else works as
  before and a repair says a rebuild is due.

### Changed
- A save of the controller's settings also holds the settings that are hidden because of what
  is fitted or switched on. The controller keeps a value for them all the same, and they are
  shown again once that changes, after a reset for one. They are listed when comparing and
  left unticked.

### Fixed
- A sensor you switched on yourself is no longer switched off when the controller reports it
  as not fitted; it shows as unavailable until the sensor is there. That happened for one
  after a reset, while the controller was set to its delivered state.
- A sensor that was switched off as not fitted comes back once it is there: the ones that
  would be on are asked again once after every start.

## [0.10.4] - 2026-11-15

### Changed
- On a KW controller an answer of all bits set is always published as the value it is. It was
  withheld while an address had never given anything else, to keep datapoints a unit does not
  have from reading -0.1; that made a real sensor starting at -0.1 unavailable, and no other
  implementation does it. An entity enabled for something the unit does not have can now show
  -0.1 or 6553.5.
- Which equipment a controller has is asked again once after every start, no longer every day
  as well.

## [0.10.3] - 2026-11-15

### Fixed
- On a KW controller a reading froze when its value passed -0.1 degrees, the outside
  temperature in frost above all: -0.1 is sent as all bits set, which is also what such a
  controller answers for an address it does not have, so the reading was taken for missing and
  after five minutes no longer asked for until the next reload. An address that has given a
  real value is now known to exist, across restarts, and all bits set from it is a reading.
  One that has never given anything else is asked more rarely but never given up on, so a
  sensor that happens to start at -0.1 comes back by itself (#16).
- A sensor the controller reported as not fitted was switched off for good after a single
  reading. It now takes twenty readings in a row, so a plug pulled for a moment or a sensor
  being replaced no longer costs the entity.
- What equipment a controller has was asked once, at the first setup, and kept. Hardware fitted
  later stayed hidden. It is now asked again once a day and shortly after every start, and the
  entities appear by themselves when it changed.

## [0.10.2] - 2026-11-13

### Fixed
- Units were recognised by the word the catalog language has for them. With an English catalog
  seconds, minutes and hours were plain text ("Seconds") and not durations, and in every
  language kW, W, Wh, MJ, V, A, Hz, kg and m³ had no device class, so power and energy
  readings could not be used as such. Units now go by the catalog's own key. Long-term
  statistics recorded under an old unit word are relabelled by themselves.

## [0.10.1] - 2026-11-12

### Changed
- Values on a menu page the integration did not know by name are no longer left out. On older
  controller families the coding lists now belong to the Coding 2 tier, the diagnosis and
  information pages to Diagnostics, and the readings of the operating page are enabled out of
  the box. A setting on a diagnosis page, and anything on a page that fits none of these, is
  offered like the values no menu lists: disabled, on the Uncategorized device, to be switched
  on one by one. Relay and actuator tests, function checks and resets stay out.

## [0.10.0] - 2026-11-12

### Added
- Controller settings in the options: save everything writable on the controller and its weekly
  programmes to the file next to the catalog, compare the controller with it later, and set back
  the values you tick -- after a reset or a replaced board. A save says what it replaces and
  keeps the one before it. Also as the actions
  `optov.save_settings`, `optov.compare_settings` and `optov.restore_settings` (options,
  controller settings).

### Changed
- Uploading the custom entities file reloads the integration only when its custom entities
  differ from the ones set up. With saved controller values in the file, the dialog says
  whether they changed and asks whether to compare them with the controller.

### Fixed
- On controllers whose menu pages carry names of their own, most boilers among them, only the
  trend readings were enabled out of the box. The controls of the operating page (operating
  mode, room, boiler and hot water setpoints) and the readings of the overview page are now
  enabled as well, as the documentation says. Entities you switched on or off yourself keep
  their state (#15).

## [0.9.6] - 2026-11-10

### Added
- Settings show the default the catalog states for them as a `catalog_default` attribute. It is
  the value for the whole controller family, not necessarily your product's delivered state
  (how it works, defaults).

### Fixed
- Home Assistant 2026.11 logged a deprecation warning for the custom thermostat and water heater
  at every start. They now use the current names for their temperatures; earlier Home Assistant
  versions keep working.
- The check at startup for which equipment a controller has read its register names in German,
  whatever language was chosen, so with another catalog language a rule could go unevaluated
  and entities for equipment that is not installed stayed visible. It now uses the chosen
  language. No change with a German or English catalog; some controllers read their startup
  registers once more after the update.

## [0.9.5] - 2026-11-06

### Fixed
- Readings went unavailable because of an unrelated flag in the same data block, for example the
  heating circuit readings on a Vitotronic 200 KW2 while frost protection was active (#12). A
  reading's sensor status is now only the status field right after its value.
- Read-only flags that share a data block with other readings were hidden. They are now
  entities, for example the frost risk of each heating circuit.

## [0.9.4] - 2026-11-03

### Added
- A blueprint for a message when the controller logs a fault: pick the fault event and what should
  happen, for example a push to your phone. Import link in the documentation (how it works, fault
  history).

### Fixed
- When several faults were logged between two reads, only the newest fired the fault event. Each
  one now fires, oldest first.

## [0.9.3] - 2026-11-02

### Fixed
- OptoV did not start on Home Assistant 2026.11 when connected through an ESPHome serial proxy.

## [0.9.2] - 2026-11-01

### Fixed
- Settings kept in tenths can be set in tenths. A heating curve slope offered only whole numbers, so
  0.5 showed as 1 and any change wrote 0 or 1.
- Rebuilding your catalog is recommended once VExtractor's next release is out: on some controllers
  a few value lists showed the wrong text. A repair notice says so; an older catalog keeps working.

## [0.9.1] - 2026-10-15

### Changed
- A thermostat's presets can be any switch, a template switch included, also in the dialog.

### Fixed
- A custom water heater showed its setpoint with a decimal (51.0) although it is set in whole
  degrees.

## [0.9.0] - 2026-10-15

### Added
- **Custom entities** (*OptoV options → Custom entities*): build entities of your own from the
  controller's values. They sit together on a device of their own.
  - **On/off entity:** turns a value with two states (Aus/Ein, Nein/Ja, OFF/ON, ...) into a
    binary sensor, or a writable setting into a switch. You choose which state means "on".
  - **Thermostat and water heater:** a standard thermostat or water heater, built from a
    setpoint, the operating mode (you choose what each controller mode means in Home Assistant)
    and optionally a room temperature. A thermostat can also use switches such as party or
    economy mode as its presets.
  - **Backup and restore:** download the file they are kept in, edit it if you like, and upload
    it again. It is deleted together with the integration, like the catalog, so keep a copy.

### Fixed
- With a catalog in a language other than German or English, a healthy sensor could show as
  unavailable between two of its reads.
- An action called while OptoV is still connecting now says so, instead of saying that no
  controller is set up.

## [0.8.0] - 2026-10-09

Plan a holiday, get told about faults, and keep an eye on how often Home Assistant writes to
your controller.

### Added
- **Holiday from Home Assistant.** Holiday dates, and the other dates a controller lets you change,
  can now be set with a date picker; before they could only be read. A date that was never set
  shows as unknown instead of 1 January 1970.
- **Holiday in the schedule card.** A heating circuit's holiday is a line above the week. Tap it to
  pick the first and last day or to clear it; the card's own Save writes it, together with any
  change to the programme.
- **Fault event.** A *Fault* event entity on the controller fires whenever a new fault is logged,
  with its code, text and time, so an automation can send you a message. Boilers with a burner
  automat also get *Burner fault*. Faults already in the history when the entity first appears
  do not fire.
- **Writes today.** A diagnostic sensor on the gateway counts what is written to the controller.
  If one setting is written more than 24 times in a day, a repair notice names it: some
  controllers keep settings in memory that wears out, so an automation writing on every change or
  on a short timer is worth a look.

### Changed
- The date settings are now date entities (`date.…`). The old read-only sensors are removed by
  themselves; an automation or dashboard that used one needs the new entity.
- After an update, an open dashboard switches to the new cards by itself: it reloads once as soon
  as an OptoV card is on screen, instead of running the old card until the app is restarted. If
  you are in the middle of an edit, the card waits and offers a **Reload** button instead.
- The schedule card's *Apply to* choice sits in its own panel above the save button, as one row
  that fits a phone, and the days a save will go to are marked in the day row.

## [0.7.1] - 2026-09-29

### Fixed
- Values the controller has but lists in none of its menus were left out entirely, so some could
  not be reached at all -- for example the party room setpoint on some Vitodens controls. They now
  appear, disabled, on a device "Uncategorized" below the controller: readings under Sensors,
  settings under Configuration. Each name ends in its address (for example "... · 0x2308"), so a
  known address finds it in the entity list. Switch on only what you need; a disabled one is never
  read from the controller.
- Heat pumps whose controller has separate programming pages (unit, plant, heating circuits,
  cooling) were missing those settings; they now come with the Commissioning option. The device
  data page (versions, serial numbers) comes with the Diagnostics option.

## [0.7.0] - 2026-09-29

To get everything in this release, rebuild your catalog with
[VExtractor 0.2.0](https://github.com/gismo2004/VExtractor/releases/tag/v0.2.0) and upload it with
Reconfigure. With your current catalog OptoV keeps working as before and shows a repair notice.

### Fixed
- Values your equipment has but that were missing in Home Assistant appear now -- for example the
  solar pump's switching counter on a heat pump with its own solar control. Needs the rebuilt
  catalog.
- Settings kept in steps (x2, x5, x10, x100), with an offset, or in seconds show their real value
  and accept it -- for example a delay in steps of 5 or a burner output in steps of 100. They used
  to show the internal number, so a value entered could set something several times too large or
  too small. Common on boilers; heat pumps such as the Vitocal with WO1A are not affected.
- Serial numbers, network and LON identifiers show as text instead of a meaningless number, and
  can no longer be changed by mistake. Addresses and similar values that cannot be set correctly
  are shown as read-only.
- The party timer on solid-fuel and pellet boiler controls (Vitoligno, Ecotronic) is set to the
  time entered; it used to receive a different one.
- Some controllers were recognised as a neighbouring model variant and got a slightly wrong set of
  entities; they are now recognised correctly.
- Values that depend on a sensor being connected (for example solar collector and tank
  temperature) are shown or hidden correctly when the sensor reads just below 0 C.
- A reading that arrives incomplete is skipped instead of showing a wrong value for one cycle.

### Changed
- New faults appear in the fault history within about a minute instead of up to fifteen, while the
  controller is asked less often. `optov.refresh_all` reads the fault history again too.

## [0.6.0] - 2026-09-29

### Changed
- Weekly programmes are read once at startup instead of every half hour, and read and written
  one record per telegram, the one request every controller recognises.
- Before writing a programme, it is read from the controller again. If it was changed there,
  nothing is written: the card shows the controller's version and offers to overwrite it, and
  `set_schedule_day` / `set_schedule_window` fail unless called with `force: true`.
- The schedule card shows when the programme was read and can read it again.

### Fixed
- Datapoints with a read or write code this integration does not implement are left out, instead
  of being read and written with a substitute code that reaches a different memory.
- Remote procedures (such as clearing the fault history) are no longer polled or offered as
  settings; readings that need a parameter are sent with it.
- Arrays, and values longer than one telegram, no longer appear as entities that fail on every
  poll.
- A setting whose write code is missing from the catalog is shown as a reading.
- The time since the last burner service (hours and months) shows its value instead of failing.
- Datapoints with a conversion that cannot be decoded are left out instead of failing on every
  poll.
- Weekly programmes of a controller that answers a whole week one byte short are read.
- The boiler error history is read at the addresses its catalog entry gives, instead of failing
  where the controller refuses an address inside the buffer.
- Over P300, datapoints only KW can reach are no longer asked for, which ends the "response does
  not match request" warnings at setup.

## [0.5.0] - 2026-09-28

### Changed
- A write the controller refuses because the value is outside the setting's range now says so
  (error 0x21) instead of leaving the code unexplained.
- `read_datapoint`, `read_schedule` and `write_datapoint` no longer post a notification; their answer
  appears under the call in developer tools and can be used in scripts. `write_datapoint` now answers
  with what the controller holds after the write, so a write it did not apply is visible.

## [0.4.1] - 2026-09-24

### Changed
- The bridge no longer has to be an ESP32: any device running ESPHome's
  [serial proxy](https://esphome.io/components/serial_proxy/) works.
- The bridge device is now called "Optolink Bridge", with no protocol or board it may not have.

### Fixed
- A setting changed while a poll is running no longer jumps back to its old value for one cycle.
- Two settings sharing one register, changed at the same moment, no longer undo each other.
- A programme edit made while that programme is being re-read in the background is no longer
  undone.

## [0.4.0] - 2026-09-23

### Changed
- Entities that share a name can now be told apart. The catalog often names a relay's state, its
  switching counter and its running hours identically -- "Sekundärpumpe 1" three times. The live
  reading keeps the plain name; the others get the controller's own menu page appended, such as
  "Sekundärpumpe 1 · Schaltzyklen WP". On/off readings now show a toggle icon and switching
  counters a counter icon instead of the same default eye. Entity ids do not change, and names
  you have set yourself are kept.

## [0.3.0] - 2026-09-22

### Added
- Settings now explain themselves. Every entity carries the controller's own description of
  its datapoint as an attribute, so opening a coding parameter in Home Assistant tells you
  what changing it will do, not just what it is called. The text was already in the catalog
  and is kept out of the recorder database.

## [0.2.1] - 2026-09-22

### Fixed
- Weekly programmes stayed empty on some controllers. Where it happened, every programme
  card was blank, there was nothing to switch or edit, and the log repeated `Could not
  refresh programme ...` for all of them on every poll -- fifteen warnings a cycle, for as
  long as the integration ran. Reported on a Vitocal 333-G (#3); a Vitocal 200 with the same
  catalog entry was never affected, which is what took a while to explain.

  The cause was how a programme is asked for. A programme is an array of records, too large
  for one telegram, and controllers disagree about how many records may be fetched at once:
  some serve any number up to the telegram limit, some accept exactly one. OptoV assumed the
  first kind, read the refusal as a fault of its own and gave up on the programme, then tried
  again on the next poll, forever. It now falls back to fetching one record at a time the
  moment a controller objects, remembers that for the rest of the session, and only treats a
  programme as genuinely absent when even a single record is refused.

  After updating, the programmes appear by themselves within a poll cycle; nothing needs to
  be re-added or reconfigured. Controllers that were already working keep the fast path and
  gain a little: three telegrams fewer per programme at startup.

## [0.2.0] - 2026-09-21

### Added
- The setup flow can ask the controller which controller it is. When no usable catalog is
  present -- the position every new user starts from -- it offers to read DeviceIdent over the
  chosen port and reports the system id, which is what a catalog is built for, before asking for
  the catalog. The read also consults register 0x00F0 where the identification extension calls
  for it, so a catalog is not built for the wrong variant. Skippable throughout; nothing about
  an existing setup changes. A controller speaking a protocol OptoV does not drive is named
  as such instead of being offered a catalog. Closes #2.
- The catalog step of the setup and reconfigure flows now names the catalog structure version
  the integration wants, and the oldest it still reads. The version of each catalog was already
  shown beside its name, but there was nothing to compare it against without leaving the form.
- A second fault-history sensor on boilers with a burner automat: the automat's own fault
  records, with the texts of the automat that is fitted. The texts need a catalog of structure
  version 2, built with VExtractor 0.1.3 or newer; an older catalog shows the bare codes.
  Untested on hardware so far.
- A repair that says when the catalog an entry runs on is older than the structure this
  version is written for. Such a catalog keeps working, minus what was added since; the
  repair names the version and goes away once the entry starts on a rebuilt one. A catalog
  the integration cannot read at all still fails setup with the message it always had.
- A repair that offers to delete the long-term statistics of entities a tier switch turned
  off, which Home Assistant otherwise lists one by one on its statistics page, or to keep
  them and hide the repair. The same
  operation is the service `optov.clear_orphaned_statistics`, which can also take entities
  disabled by hand.

### Fixed
- Read-only single-bit readings are entities again: relay states (the electric heater's
  stages, the heating/hot-water valve), the device status flags (heating period, party, eco,
  holiday, frost protection) and the digital inputs of the diagnosis page. They were dropped
  by the rule that folds a value's sensor-health nibble into the value, which now only applies
  to a bit-field that shares its address with a full-width value. On a Vitotronic 200 WO1A this
  adds 52 sensors, 13 of them on by default because they sit on the controller's overview page.

### Changed
- KW is no longer marked experimental: a user confirmed it on a Vitotronic 200 KW2 (0x2098) with
  the full entity set (#1). The code is unchanged; the README and `docs/protocols.md` say so.
- The controller-clock sensor now reports the clock's drift from Home Assistant in seconds, on
  a five-second grid, instead of the time it shows. The time was a new state every poll and
  the single largest source of recorder rows; the drift is what matters and rarely changes.
- The bus diagnostics (duty cycle, sweep duration, round trip, datapoint rate) publish on a
  coarse grid and without per-sweep counters in their attributes, so they only write a
  recorder row when something changed. The exact figures are in the diagnostics download.

## [0.1.0] - 2026-09-17

The first tagged release. Verified end to end on one controller, a Vitocal heat pump with a
Vitotronic 200 WO1A, over P300.

### Added
- Experimental support for controllers that speak only the older KW protocol, chosen
  automatically. Untested on hardware; see `docs/protocols.md`.
- Controllers this integration cannot drive over Optolink -- the GWG families, the two-wire bus
  family and the OpenTherm entries -- are refused with a message saying what they speak instead.
- A diagnostics download on the integration entry.
- Documentation pages under `docs/`; the README is the short version.

### Changed
- A setting the catalog states no limits for takes its range and step from the datapoint's
  own type and scaling, instead of a made-up 0-100.
- A controller that never answers is reported as unreachable, not as a missing catalog entry.
- A controller whose hardware index the catalog never saw is still placed by its software
  index when every variant of its System ID shares one hardware index.

[Unreleased]: https://github.com/gismo2004/optov/compare/v0.11.1...HEAD
[0.11.1]: https://github.com/gismo2004/optov/compare/v0.11.0...v0.11.1
[0.11.0]: https://github.com/gismo2004/optov/compare/v0.10.4...v0.11.0
[0.10.4]: https://github.com/gismo2004/optov/compare/v0.10.3...v0.10.4
[0.10.3]: https://github.com/gismo2004/optov/compare/v0.10.2...v0.10.3
[0.10.2]: https://github.com/gismo2004/optov/compare/v0.10.1...v0.10.2
[0.10.1]: https://github.com/gismo2004/optov/compare/v0.10.0...v0.10.1
[0.10.0]: https://github.com/gismo2004/optov/compare/v0.9.6...v0.10.0
[0.9.6]: https://github.com/gismo2004/optov/compare/v0.9.5...v0.9.6
[0.9.5]: https://github.com/gismo2004/optov/compare/v0.9.4...v0.9.5
[0.9.4]: https://github.com/gismo2004/optov/compare/v0.9.3...v0.9.4
[0.9.3]: https://github.com/gismo2004/optov/compare/v0.9.2...v0.9.3
[0.9.2]: https://github.com/gismo2004/optov/compare/v0.9.1...v0.9.2
[0.9.1]: https://github.com/gismo2004/optov/compare/v0.9.0...v0.9.1
[0.9.0]: https://github.com/gismo2004/optov/compare/v0.8.0...v0.9.0
[0.8.0]: https://github.com/gismo2004/optov/compare/v0.7.1...v0.8.0
[0.7.1]: https://github.com/gismo2004/optov/compare/v0.7.0...v0.7.1
[0.7.0]: https://github.com/gismo2004/optov/compare/v0.6.0...v0.7.0
[0.6.0]: https://github.com/gismo2004/optov/compare/v0.5.0...v0.6.0
[0.5.0]: https://github.com/gismo2004/optov/compare/v0.4.1...v0.5.0
[0.4.1]: https://github.com/gismo2004/optov/compare/v0.4.0...v0.4.1
[0.4.0]: https://github.com/gismo2004/optov/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/gismo2004/optov/compare/v0.2.1...v0.3.0
[0.2.1]: https://github.com/gismo2004/optov/compare/v0.2.0...v0.2.1
[0.2.0]: https://github.com/gismo2004/optov/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/gismo2004/optov/releases/tag/v0.1.0
