# PWM Preview 19

## Release notes

- Corrected electrical pulse reservations stay between zero and one PWM period after valve and hydraulic corrections. A genuine 100% output retains continuous heating.
- The journal writer and reader validate the same bounds, fields and time balances. Preview 19 repairs recognizable legacy corrected-pulse overflow and records how much undelivered credit it cancelled. The journal format stays at version 1.
- Coordination freezes at Home Assistant STOP. Its final acknowledged checkpoint runs during FINAL_WRITE. During operation, a failed or timed-out checkpoint releases the group to the usual independent thermostat control.
- `contact_resume_delay` is an optional per-zone heating pause after closing the last configured contact. The ordinary runtime planner receives fresh demand through the existing control path.

## Heating availability and journal recovery

On recognized legacy overflow, the journal retains the requested and observed run time. The overflow uses at most the available positive credit. Pending commands, uncertainty and recovery guards retain their existing restart semantics. An invalid journal or a failed repair enables ordinary independent heating. Learning storage and migration markers retain their existing contents and lifecycle.

`pwm_coordination` reports `control_owner`, `coordination_active`, `independent_control_active`, `fallback_count`, `fallback_age_seconds`, and `recovery_status`. Check the first coordinator error in the Home Assistant log for the group, zone and journal field. A fallback can remain in place across restarts when Home Assistant restores evidence of independent heating. Resume coordination only with a fresh consistent baseline for the group. Old journal credits cannot account for heat delivered independently.

## Window contacts

| Zone option | Example | Meaning |
| --- | --- | --- |
| `contact_delay` | `120` | Seconds an open contact waits before the configured action. |
| `contact_resume_delay` | `"00:10:00"` | Heating settling time after confirmed closure of all zone contacts. The default is `0`. |

The settling time applies to heating with `contact_action: pause`. It extends a contact pause or follows at least 60 seconds of ventilation in an idle zone. A brief opening below the opening delay can leave an already-running pulse intact. The timer starts only after confirmed closure. Reopening cancels the current timer and keeps the existing contact pause in effect. Home Assistant can restore the remaining time from a previously confirmed closure. A confirmed opening cancels that deadline.

The expiry recalculates PID demand with a new timing and measurement baseline and preserves the accumulated integral. The current temperature follows the existing sensor-stall rules. HVAC Off, the frost threshold and other heating pauses retain precedence. Genuine changes to setpoint, boosts and continuous demand keep their existing interpretation. `contact_resume_settling`, `contact_resume_delay_seconds`, `contact_resume_remaining_seconds` and `heating_pause_reason` show the active hold. The feature has the same behavior when the scheduler is unavailable.

## Replay comparison

Run the same trace against two checkouts with `python tools/compare_pwm_preview.py --checkout PATH --output FILE`. Each run writes the electrical output transitions, signed ledgers, pump starts, overlap and priority diagnostics. The trace inputs are synthetic.

## Hinweise zur Testversion

- `contact_resume_delay: "00:10:00"` aktiviert die Beruhigungszeit pro Heizungszone mit `contact_action: pause`. Ohne Angabe oder mit `0` gilt die bisherige sofortige Neubewertung.
- Ein Raum, der bei Beginn der Beruhigungszeit aus war, bleibt bis zur Neubewertung aus. Das gilt auch bei unabhängiger Regelung. Eine Lüftung ab 60 Sekunden kann die Funktion bei einem inaktiven Raum auslösen, selbst wenn `contact_delay` länger konfiguriert ist.
- Der PID-Regler verwendet beim Resume einen frischen Mess- und Zeitbezug. Gelernte Werte und das bis dahin vorhandene Integral bleiben erhalten.
- Das Journal bleibt im bisherigen Format. Der bekannte Überlauf wird korrigiert, soweit die vorhandenen Felder eindeutig sind. Ein beschädigtes Journal lässt die unabhängige Standardregelung verfügbar.
