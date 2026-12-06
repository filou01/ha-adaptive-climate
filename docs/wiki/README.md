# Wiki update / Wiki-Aktualisierung

## English

`PWM-Preview-19.md` documents the window-close option, journal repair, shutdown persistence and independent heating fallback.

`PWM-Preview-12.md` documents elapsed ordinary-start spacing, idle accrual corrections and their regression/acceptance plan for fork preview 12.

`PWM-Real-Serialization.md` prepares the bilingual follow-up objective fix and its acceptance plan. It accompanies fork test release `v0.67.1-pwm.11`.

`PWM-Preview-10.md` is a prepared bilingual page for the fork's experimental
preview. Keep it separate from the upstream-main wiki until that work is adopted.

`pwm-coordination.patch` appends an English section to the existing upstream
`Multi-Zone-Coordination` wiki page. It does not replace the page. The separate
upstream wiki repository is not writable with this contributor account (HTTP 403).
A maintainer can apply `git apply --check pwm-coordination.patch` and then
`git apply pwm-coordination.patch` in a current wiki checkout after reviewing the
patch context. Publish alongside the feature merge; links target upstream main.

## Deutsch

`PWM-Preview-19.md` dokumentiert die Option nach Fensterschließung, Journal-Recovery, Shutdown-Speicherung und unabhängige Heizungsregelung.

`PWM-Preview-12.md` beschreibt Startabstände, korrigierte Kleinstlast-Sammlung und den Test-/Abnahmeplan der eigenen Version 12.

`PWM-Real-Serialization.md` ergänzt die zweisprachige Zielkorrektur samt Abnahmeplan. Die Seite begleitet die eigene Testversion `v0.67.1-pwm.11`.

`PWM-Preview-10.md` ist eine vorbereitete zweisprachige Seite für die eigene
Testversion. Sie bleibt bis zur Übernahme vom Hauptprojekt-Wiki getrennt.

Der Patch ergänzt die originale Wiki-Seite auf Englisch. Er ersetzt sie nicht.
Das separate Hauptprojekt-Wiki ist für das Beitragskonto nicht schreibbar (HTTP
403). Ein Maintainer kann den Patch im aktuellen Wiki-Checkout mit `git apply
--check` prüfen, anwenden und zusammen mit dem Feature veröffentlichen.
