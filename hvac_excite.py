"""
hvac_excite -- bounded setpoint-excitation campaign for ARX system-ID.

Purpose: the ARX zone models were validated on PASSIVE data (thermostats barely
moved). Before any load-shift controller drives the setpoints, we need the model
to have SEEN the house's response to deliberate setpoint steps. This app injects
a short, safe, pseudo-random (PRBS-style) sequence of +/- setpoint nudges on the
zone thermostats and records every move so the ARX can be re-fit against real
cause-and-effect.

It is NOT a controller: no optimization, no charge logic. It only pokes and logs.
Runs AWAY-mode only, one/few zones at a time, within hard comfort bounds, with
dew-point + backup guards, and restores every baseline on stop/reload.

Convention-matched to hvac_metrics / blinds_climate (AppDaemon 4.x, per-app yaml
auto-discovered; SQLite move log next to the app; reuses an existing rotating log
target so no container restart is needed).
"""

import os
import time
import random
import sqlite3
import datetime as dt

try:
    from zoneinfo import ZoneInfo
except Exception:  # pragma: no cover
    ZoneInfo = None

import appdaemon.plugins.hass.hassapi as hass


def _round_half(x):
    return round(float(x) * 2.0) / 2.0


def _clamp(x, lo, hi):
    return max(lo, min(hi, x))


class HvacExcite(hass.Hass):

    # ------------------------------------------------------------------ setup
    def initialize(self):
        a = self.args
        self.dry_run = bool(a.get("dry_run", True))

        self.away_entity = a["away_entity"]
        self.away_state = str(a.get("away_state", "on"))
        self.backup_entity = a.get("backup_entity")

        self.amp = float(a.get("amplitude_c", 3.0))
        self.tick_s = int(a.get("tick_interval_s", 300))
        self.min_hold_s = int(float(a.get("min_hold_h", 2.0)) * 3600)
        self.max_hold_s = int(float(a.get("max_hold_h", 4.0)) * 3600)
        self.min_settle_s = int(float(a.get("min_settle_h", 2.0)) * 3600)
        self.max_settle_s = int(float(a.get("max_settle_h", 4.0)) * 3600)
        self.max_concurrent = int(a.get("max_concurrent", 2))
        # Concurrency A/B: alternate SOLO nights (1 zone) with PAIRED nights
        # (paired_concurrent zones) so each zone accumulates matched solo/paired
        # samples. Purpose: the HPs + buffer tank are shared, so paired running
        # is only "free" if there's no hydraulic restriction in the shared
        # buffer->zone-pump piping. Comparing a zone's floor-cooling slope solo
        # vs paired (at matched buffer-supply temp) answers that; HP duty solo
        # vs paired confirms the thermal-headroom side. Night parity picks the
        # mode; when off, max_concurrent is used as a fixed cap.
        self.alt_concurrency = bool(a.get("alternate_concurrency", False))
        self.paired_concurrent = int(a.get("paired_concurrent", 2))
        self.moves_cap = int(a.get("moves_per_zone_per_day", 3))

        self.cool_min = float(a.get("cool_setpoint_min", 17.0))
        self.cool_max = float(a.get("cool_setpoint_max", 25.0))
        self.heat_min = float(a.get("heat_setpoint_min", 10.0))
        self.heat_max = float(a.get("heat_setpoint_max", 22.0))
        self.dew_margin = float(a.get("dewpoint_margin_c", 2.0))
        # A poke must actually flip the compressor state to carry signal. We
        # drive the setpoint this many deg BELOW (cool) / ABOVE (heat) current
        # AIR temp so the unit genuinely runs during the hold.
        self.poke_margin = float(a.get("poke_margin_c", 1.5))
        self.dew_sensors = list(a.get("dew_point_sensors", []))

        self.big = set(a.get("big_zones", []))
        self.zones = [str(z) for z in a["zones"]]

        # Excitation window. Prefer a SUN-relative window (only excite while the
        # sun is below the horizon) so daytime solar never contaminates the
        # setpoint->temp identification and it auto-tracks the season. Fixed
        # local-hour bounds are kept as a fallback if sun.sun is unavailable.
        self.use_sun = bool(a.get("use_sun_window", True))
        self.sun_elev = float(a.get("sun_elevation_threshold", 0.0))
        self.win_start = int(a.get("excite_start_hour", 21))
        self.win_end = int(a.get("excite_end_hour", 8))
        self.tz = None
        if ZoneInfo is not None:
            try:
                self.tz = ZoneInfo(str(a.get("timezone", "America/Vancouver")))
            except Exception:
                self.tz = None

        # Move-log DB next to this app (authoritative record for the re-fit).
        app_dir = os.path.dirname(os.path.abspath(__file__))
        self.db = a.get("db_file", os.path.join(app_dir, "excite_log.db"))
        if not os.path.isabs(self.db):
            self.db = os.path.join(app_dir, self.db)
        self._init_db()

        # Per-zone runtime state. phase in {"rest", "perturb"}.
        # Seed cumulative per-zone start counts from the DB so fair scheduling
        # survives app restarts/redeploys (equalises total excitation per zone
        # across the whole campaign, not just per night).
        seed = {z: 0 for z in self.zones}
        try:
            con = sqlite3.connect(self.db, timeout=10)
            for z, n in con.execute(
                    "SELECT zone, COUNT(*) FROM moves WHERE event='start' "
                    "GROUP BY zone"):
                if z in seed:
                    seed[z] = int(n)
            con.close()
        except Exception:
            pass

        now = time.time()
        self.zst = {}
        for i, z in enumerate(self.zones):
            self.zst[z] = {
                "phase": "rest",
                "baseline": None,
                "target": None,
                "direction": None,
                "end_ts": 0.0,
                # stagger first eligibility so they don't all fire at once
                "next_eligible": now + i * (self.tick_s),
                "moves_today": 0,
                "moves_total": seed[z],   # cumulative starts (fair scheduling)
                "last_start_ts": 0.0,
                "last_dir": None,         # alternate cool/warm per zone
                "day": self._today(),
            }

        self.run_every(self._tick, "now+10", self.tick_s)
        # Immediate restore if we leave away-mode or backup trips.
        self.listen_state(self._on_guard, self.away_entity)
        if self.backup_entity:
            self.listen_state(self._on_guard, self.backup_entity)

        win_desc = ("sun<=%.0fdeg" % self.sun_elev if self.use_sun
                    else "%02d:00-%02d:00" % (self.win_start, self.win_end))
        if self.alt_concurrency:
            conc_desc = ("alternating solo(1)/paired(%d), tonight=%d"
                         % (self.paired_concurrent, self._eff_max_concurrent()))
        else:
            conc_desc = "fixed=%d" % self.max_concurrent
        self.log(
            "hvac_excite initialised: %d zone(s), amp=+/-%.1fC, hold %d-%dh, "
            "settle %d-%dh, max_conc=%s, window %s, dry_run=%s"
            % (len(self.zones), self.amp,
               self.min_hold_s // 3600, self.max_hold_s // 3600,
               self.min_settle_s // 3600, self.max_settle_s // 3600,
               conc_desc, win_desc, self.dry_run),
            level="INFO",
        )

    def terminate(self):
        # Never leave a setpoint stranded on reload/restart.
        self._restore_all("terminate")

    # -------------------------------------------------------------------- db
    def _init_db(self):
        con = sqlite3.connect(self.db, timeout=10)
        try:
            con.execute(
                "CREATE TABLE IF NOT EXISTS moves ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT,"
                "ts TEXT, epoch REAL, zone TEXT, event TEXT,"
                "baseline REAL, target REAL, direction TEXT,"
                "air_temp REAL, hvac_action TEXT, dry_run INTEGER, reason TEXT)"
            )
            con.commit()
        finally:
            con.close()

    def _record(self, zone, event, baseline=None, target=None, direction=None,
                reason=None):
        try:
            con = sqlite3.connect(self.db, timeout=10)
            con.execute(
                "INSERT INTO moves (ts,epoch,zone,event,baseline,target,"
                "direction,air_temp,hvac_action,dry_run,reason) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (dt.datetime.now().isoformat(timespec="seconds"), time.time(),
                 zone, event, baseline, target, direction,
                 self._num(self.get_state(zone, attribute="current_temperature")),
                 self.get_state(zone, attribute="hvac_action"),
                 1 if self.dry_run else 0, reason),
            )
            con.commit()
            con.close()
        except Exception as e:  # logging must never break the tick
            self.log("excite_log write failed: %s" % e, level="WARNING")

    # --------------------------------------------------------------- helpers
    @staticmethod
    def _num(v):
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    def _today(self):
        return dt.date.today().isoformat()

    def _night_id(self):
        # A "night" spans the evening + the following early morning, straddling
        # midnight. Shift local time back 12h so the whole overnight window maps
        # to a single date key (the evening's date).
        try:
            base = dt.datetime.now(self.tz) if self.tz else dt.datetime.now()
        except Exception:
            base = dt.datetime.now()
        return (base - dt.timedelta(hours=12)).date()

    def _eff_max_concurrent(self):
        # Fixed cap unless A/B alternation is enabled.
        if not self.alt_concurrency:
            return self.max_concurrent
        # Even-ordinal nights = SOLO (1); odd-ordinal nights = PAIRED.
        paired = (self._night_id().toordinal() % 2 == 1)
        return self.paired_concurrent if paired else 1

    def _local_hour(self):
        try:
            return dt.datetime.now(self.tz).hour if self.tz else dt.datetime.now().hour
        except Exception:
            return dt.datetime.now().hour

    def _in_window(self):
        if self.use_sun:
            elev = self._num(self.get_state("sun.sun", attribute="elevation"))
            if elev is not None:
                return elev <= self.sun_elev
            # sun entity unavailable -> fall back to fixed hours
        return self._in_window_fixed()

    def _in_window_fixed(self):
        if self.win_start == self.win_end:
            return True  # 24h / disabled
        h = self._local_hour()
        if self.win_start < self.win_end:
            return self.win_start <= h < self.win_end
        return h >= self.win_start or h < self.win_end  # wraps midnight

    def _secs_to_close(self):
        if self.use_sun:
            rt = self.get_state("sun.sun", attribute="next_rising")
            try:
                close = dt.datetime.fromisoformat(str(rt).replace("Z", "+00:00"))
                now = dt.datetime.now(dt.timezone.utc)
                return max(0.0, (close - now).total_seconds())
            except Exception:
                return 10 ** 9  # force-restore at close still bounds lingering
        if self.win_start == self.win_end:
            return 10 ** 9
        now = dt.datetime.now(self.tz) if self.tz else dt.datetime.now()
        close = now.replace(hour=self.win_end, minute=0, second=0, microsecond=0)
        if close <= now:
            close += dt.timedelta(days=1)
        return (close - now).total_seconds()

    def _is_away(self):
        return str(self.get_state(self.away_entity)) == self.away_state

    def _backup_on(self):
        if not self.backup_entity:
            return False
        return str(self.get_state(self.backup_entity)).lower() in ("on", "true")

    def _bounds(self, zone):
        mode = str(self.get_state(zone))
        if mode == "heat":
            return self.heat_min, self.heat_max, "heat"
        return self.cool_min, self.cool_max, "cool"

    def _house_max_dew(self):
        vals = [self._num(self.get_state(s)) for s in self.dew_sensors]
        vals = [v for v in vals if v is not None]
        return max(vals) if vals else None

    def _cold_push_safe(self, zone):
        """A colder setpoint lowers air temp -> guard against condensation."""
        dew = self._house_max_dew()
        air = self._num(self.get_state(zone, attribute="current_temperature"))
        if dew is None or air is None:
            return True
        return air >= dew + self.dew_margin

    # ------------------------------------------------------------- actuation
    def _apply(self, zone, temp):
        if self.dry_run:
            self.log("[dry_run] would set %s -> %.1fC" % (zone, temp),
                     level="INFO")
            return
        self.call_service("climate/set_temperature", entity_id=zone,
                          temperature=temp)

    def _restore(self, zone, reason):
        st = self.zst[zone]
        if st["phase"] != "perturb":
            return
        base = st["baseline"]
        self._apply(zone, base)
        self.log("restore %s -> %.1fC (%s)" % (zone, base, reason), level="INFO")
        self._record(zone, "restore", baseline=base, target=st["target"],
                     direction=st["direction"], reason=reason)
        st["phase"] = "rest"
        st["target"] = None
        st["direction"] = None
        st["next_eligible"] = time.time() + random.randint(
            self.min_settle_s, self.max_settle_s)

    def _restore_all(self, reason):
        for z in self.zones:
            try:
                self._restore(z, reason)
            except Exception as e:
                self.log("restore_all(%s) failed: %s" % (z, e), level="WARNING")

    # --------------------------------------------------------------- guards
    def _on_guard(self, entity, attribute, old, new, kwargs):
        if not self._is_away() or self._backup_on():
            self.log("guard tripped (%s=%s) -> restoring all baselines"
                     % (entity, new), level="INFO")
            self._restore_all("guard:%s" % entity)

    # ----------------------------------------------------------------- tick
    def _tick(self, kwargs):
        now = time.time()

        # Day rollover -> reset per-zone move counters.
        today = self._today()
        for st in self.zst.values():
            if st["day"] != today:
                st["day"] = today
                st["moves_today"] = 0

        # Global safety gate.
        if not self._is_away():
            self._restore_all("not-away")
            return
        if self._backup_on():
            self._restore_all("backup-running")
            return

        # 1) End any perturbations whose hold has elapsed.
        for z in self.zones:
            st = self.zst[z]
            if st["phase"] == "perturb" and now >= st["end_ts"]:
                self._restore(z, "hold-complete")

        # Outside the window: force every zone back to baseline so no nudge
        # lingers into the solar-affected day, then stop (no new starts).
        if not self._in_window():
            for z in self.zones:
                if self.zst[z]["phase"] == "perturb":
                    self._restore(z, "window-closed")
            return

        # 2) Concurrency accounting.
        active = [z for z in self.zones if self.zst[z]["phase"] == "perturb"]
        active_big = any(z in self.big for z in active)
        eff_max = self._eff_max_concurrent()   # solo(1) vs paired night

        # 3) Try to start new moves on eligible resting zones.
        candidates = [z for z in self.zones
                      if self.zst[z]["phase"] == "rest"
                      and now >= self.zst[z]["next_eligible"]
                      and self.zst[z]["moves_today"] < self.moves_cap]
        # Fair scheduling: least-excited zone first (then longest since its last
        # move), so every zone -- esp. the priority main_floor -- gets even
        # coverage instead of losing a random draw.
        random.shuffle(candidates)  # break ties randomly
        candidates.sort(key=lambda z: (self.zst[z]["moves_total"],
                                       self.zst[z]["last_start_ts"]))

        for z in candidates:
            if len(active) >= eff_max:
                break
            is_big = z in self.big
            if is_big and active_big:
                continue  # never two big zones at once

            lo, hi, mode = self._bounds(z)
            cur = self._num(self.get_state(z, attribute="temperature"))
            air = self._num(self.get_state(z, attribute="current_temperature"))
            if cur is None or air is None:
                continue
            baseline = _round_half(cur)

            # Every poke must change HVAC state, else it teaches the model
            # nothing (e.g. a cool-mode setpoint RAISE on an already-idle room
            # = no-op). So target relative to AIR temp, not just the baseline
            # setpoint: drive the setpoint past air temp by poke_margin so the
            # unit actually runs during the hold. The RESTORE to baseline then
            # yields the free-response decay -- so a single cool poke gives us
            # both the "charge" and the "leak" curve; no warm push needed in
            # cool season.
            if mode == "heat":
                # Winter: force the heat call ON (target above air temp).
                target = _round_half(_clamp(
                    max(baseline + self.amp, air + self.poke_margin), lo, hi))
                direction = "warm"
                if target < air + 0.8 or target <= baseline + 0.4:
                    continue  # wouldn't turn heat on / clamped no-op
            else:
                # Cool season: force the compressor ON (target below air temp).
                if not self._cold_push_safe(z):
                    continue  # dew-point unsafe -> skip this zone this cycle
                target = _round_half(_clamp(
                    min(baseline - self.amp, air - self.poke_margin), lo, hi))
                direction = "cool"
                if target > air - 0.8 or target >= baseline - 0.4:
                    continue  # wouldn't turn cooling on / clamped no-op

            hold = random.randint(self.min_hold_s, self.max_hold_s)
            secs_close = self._secs_to_close()
            if secs_close < self.min_hold_s:
                continue  # too near window close to run a useful hold
            hold = min(hold, int(secs_close))  # guarantee restore by close
            st = self.zst[z]
            st["phase"] = "perturb"
            st["baseline"] = baseline
            st["target"] = target
            st["direction"] = direction
            st["end_ts"] = now + hold
            st["moves_today"] += 1
            st["moves_total"] += 1
            st["last_start_ts"] = now
            st["last_dir"] = direction

            self._apply(z, target)
            self.log("start %s: %.1f -> %.1fC (%s, air %.1f, hold %.1fh) [%s mode]"
                     % (z, baseline, target, direction, air, hold / 3600.0,
                        mode), level="INFO")
            self._record(z, "start", baseline=baseline, target=target,
                         direction=direction,
                         reason=("%s;eff_conc=%d;n_active=%d"
                                 % ("poke_below_air" if mode != "heat"
                                    else "poke_above_air",
                                    eff_max, len(active) + 1)))

            active.append(z)
            if is_big:
                active_big = True
