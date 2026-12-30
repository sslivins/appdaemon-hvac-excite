# appdaemon-hvac-excite

Bounded setpoint-excitation campaign for ARX system identification at Black
Diamond Lodge (Sun Peaks). The ARX zone models were fitted on passive data, so
this app injects short, safe, pseudo-random +/- setpoint nudges on the zone
thermostats and records every move, so the models can be re-fitted against real
cause and effect.

It is not a controller: it only nudges and logs. It runs only while the house is
away, one or a few zones at a time, within hard comfort bounds, with dew-point
and electric-backup guards, and it restores every baseline on stop or reload.
`dry_run: true` logs the moves it would make without touching any thermostat.

- Config: `hvac_excite.yaml`
- Runtime state: `excite_log.db` (SQLite move log next to the app; gitignored)
- Logging: `log: arctic_logger_log`, reusing the rotating log target that
  `appdaemon-arctic-logger` installs into `appdaemon.yaml`. That app must stay
  installed (even if disabled) or this app loses its log target.

Installed on appdaemon.bdl under `~/docker/appdaemon/conf/apps/hvac_excite/`
