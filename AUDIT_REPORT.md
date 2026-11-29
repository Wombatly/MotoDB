# MotoDB Audit-Report

Datum: 2026-09-13, Nachträge 2026-09-17, 2026-10-22 und 2026-11-29 (siehe unten)
Umfang: Security, Korrektheit, Konsistenz (Code ↔ Doku ↔ Betrieb) und
Veröffentlichungsreife.
Vorheriger Report: 2026-06-07 (dieser Report ersetzt ihn).

## Kurzfazit

Die Punkte des Juni-Audits zu Dependencies, Upload-Härtung und Pfad-Traversal
sind weiterhin sauber. Dieses Audit hat den kompletten Code (Backend,
Templates, JS, Service Worker, Deploy-Dateien, Git-Historie) durchgesehen und
verdächtige Stellen mit einem Probe-Skript gegen den Test-Client verifiziert.

Ergebnis: **elf Befunde wurden in diesem Audit behoben** (Abschnitt „Behoben“),
darunter zwei Betriebsrisiken (Login-Sperre für alle Nutzer; Vollbackup pro
Sekunde durch jeden Nutzer auslösbar) und mehrere 500er durch ungeprüfte
Eingaben. Verbleibend sind Doku-Inkonsistenzen, interne Daten im Repo und
Punkte, die für eine Veröffentlichung noch fehlen (Lizenz, CI, non-root
Container).

## Verifikation

- `python -m unittest tests.test_security tests.test_input_validation`
  im Laufzeit-Image: **32 Tests OK** (17 bestehende + 15 neue).
- Smoke-Test über 33 GET-Routen nach den Änderungen: alle 200.
- Sync-Logik (`sync.js`) mit gemockter IndexedDB/fetch in Node geprüft.
- Git-Historie: keine `.env`, keine SQLite-Datei, keine Secrets committet.
- Laufender Container (`motorrad-service-http`) am 2026-09-13:
  `MOTODB_PUBLIC_HOSTING=false`, `MOTODB_TRUST_PROXY_HEADERS=false`,
  `MOTODB_ALLOW_REGISTRATION=true`, `MOTODB_MAX_STORAGE_MB=200`.

## In diesem Audit behoben

### Hoch

1. **Login-Sperre traf alle Nutzer gleichzeitig.** Hinter Nginx ohne
   `MOTODB_TRUST_PROXY_HEADERS` ist `remote_addr` für alle `127.0.0.1`; fünf
   Fehlversuche von irgendjemandem sperrten den Login für alle 15 Minuten.
   Fix: IP-Key wird nur genutzt, wenn Proxy-Header vertraut werden oder die
   Adresse keine Loopback-Adresse ist; sonst nur das Limit pro E-Mail. Beim
   Start erscheint eine Warnung im Log (`app/auth.py`, `app/__init__.py`).
   **Betrieb:** zusätzlich `MOTODB_TRUST_PROXY_HEADERS=true` in `.env.http`
   setzen (siehe „Offene Punkte → Betrieb“).
2. **Jeder Nutzer konnte per `POST /api/sync` ein Vollbackup (DB + alle
   Uploads) pro Sekunde auslösen** – Disk-Fill-DoS, dazu inkonsistente Kopie
   der Live-SQLite per `shutil.copy2`. Fix: Sync erstellt kein Backup mehr;
   Admins haben „Backup jetzt erstellen“ (`POST /settings/backup`) mit
   SQLite-Backup-API (`create_server_backup`, `app/routes.py`).
3. **500er durch ungeprüfte Eingaben.** `parse_date` warf `ValueError`
   (Formulare und JSON-API), `get_json(force=True)` akzeptierte Nicht-Dicts,
   fehlende `motorrad_id` crashte. Fix: `InvalidDateError` + Blueprint-
   Errorhandler (Formular: Flash + Redirect zurück, API: JSON 400),
   `get_json(silent=True)` mit Typprüfung, `parse_int` für IDs; `/api/sync`
   überspringt ungültige Einzel-Einträge und meldet sie (`rejected`).

### Mittel

4. **Datenblatt-Autosave hängte die Einheit bei jedem Speichern erneut an**
   („583 ccm ccm“). Fix: Eingabefeld enthält nur den Wert, Einheit steht als
   Text daneben; `strip_unit_suffix` bereinigt Alt-Eingaben; einmalige
   Bereinigung vorhandener Daten in `ensure_schema_updates`.
5. **Checklisten-Intervall wurde als Kilometerstand übernommen** (Motorrad mit
   500 km → „10.000 km Service“ ohne km-Angabe → 10.000 km). Fix: nur echte
   km-Angaben zählen; `latest_service_mileage` per SQL (`LIMIT 1`) statt
   Python-Maximum; kein `commit()` mehr im GET; Abgleich aller Kilometerstände
   einmal beim Start (`reconcile_all_motorcycle_mileages`); Nachziehen auch
   beim Ausfüllen über `/checklisten/<id>` und beim Löschen von Datensätzen.
6. **Offline-Einträge gingen bei Nutzerwechsel im selben Browser verloren.**
   Fix: Einträge tragen die Nutzer-ID, Sync sendet nur eigene Einträge; Server
   bestätigt pro Eintrag (`accepted`/`rejected` als Indizes), Client löscht nur
   Bestätigtes; Abgelehntes bleibt markiert, Auto-Sync überspringt es, manueller
   Sync fragt vor dem Verwerfen (`sync.js`, `indexeddb.js`, `api_sync`).
7. **Google Fonts wurden von der eigenen CSP blockiert** (Logbuch-Theme fiel
   still auf Systemschrift zurück; bei Freigabe DSGVO-relevanter externer
   Request). Fix: IBM Plex Sans/Mono als Latin1-WOFF2 selbst gehostet
   (`app/static/fonts/`, OFL-Lizenz beiliegend, 156 KB), `@font-face` in
   `app.css`, MIME-Typen registriert, Service-Worker-Precache ergänzt.
8. **Speicherlimit-Meldung hardcoded „500 MB“**, Betrieb hat 200 MB. Fix:
   `storage_limit_message` leitet den Wert aus `MAX_USER_STORAGE_BYTES` ab.
9. **Registrierung ohne E-Mail-Validierung und ohne Einwilligung.** Fix:
   Formatprüfung + Normalisierung (Kleinschreibung, Längen wie DB-Spalten),
   Pflicht-Checkbox für die Datenschutzhinweise, `consent_accepted_at` wird
   gesetzt; Login und Duplikatprüfung sind jetzt case-insensitiv.
10. **`safe_next_url` ließ `/\evil.example` durch** (Browser normalisieren zu
    `//evil.example`). Fix: `startswith(("//", "/\\"))`.
11. **Schema-Migration lief in jedem Gunicorn-Worker parallel** (Race bei
    `ALTER TABLE`). Fix: `fcntl.flock`-Sperre (`startup_lock`) um
    `create_all` + Migrationen + Abgleich.

Doku/Hilfe wurden für die geänderten Verhalten (Sync, Backup, API-Antwort)
angepasst; Service-Worker-Cache auf `motodb-v48`.

## Offene Punkte

### Betrieb (sofort, außerhalb des Repos)

- **`MOTODB_TRUST_PROXY_HEADERS=true` in `/srv/motorrad-service/.env.http`
  setzen** und den Container per `apply-config.sh` neu starten. Ohne diesen
  Wert gilt nur das E-Mail-basierte Login-Limit (Nginx limitiert `/login`
  zusätzlich mit 10 r/min).
- `MOTODB_ALLOW_REGISTRATION=true` im Heimnetz-Betrieb: jeder im Netz
  kann sich registrieren und 200 MB belegen. Bewusst entscheiden.
- `compose.yaml`/`deploy/update-on-pi.sh` beschreiben einen Compose-Betrieb,
  real läuft `docker run` + `.env.http` (Audit-Punkt aus dem Juni, weiterhin
  offen). Eine der beiden Varianten als verbindlich festlegen.

### Security (niedrig)

- Rate-Limit ist In-Memory und pro Worker (Juni-Punkt, unverändert).
- Kein Sitzungs-Timeout (bewusst verschoben, unverändert).
- Dokument-Kategorie wird nicht gegen `DOCUMENT_CATEGORIES` validiert;
  String-Längen werden von SQLite nicht erzwungen. Unkritisch.
- Der Sicherungsort ist ein frei wählbarer Serverpfad (nur Admin). Seit dem
  Nicht-Root-Container kann er ohnehin nur innerhalb beschreibbarer Pfade
  (praktisch `/data`) liegen; für Public Hosting zusätzlich im Code auf
  `/data` einschränken.

### Inkonsistenzen und toter Code

- ~~Toter Code~~ (behoben 2026-09-13): `Motorcycle.aktiv` (inkl. DB-Spalte
  per Migration), `q`/`sort` in `index()`, `import_text`/`parse_technical_import`,
  `AuditLog` (Tabelle wird gelöscht), `split_lines`, Legacy-Route
  `/motorrad/<id>/bild-loeschen`, doppeltes `disk_usage` (jetzt nur in
  `admin_users`), tote Anonym-Zweige in `find_motorcycle_for_checklist_row`,
  unbenutzte `datetime`-Imports. Hilfetext „Motorrad anlegen“ korrigiert.
- `parse_int` streicht alle Nicht-Ziffern: `1.500,50` → `150050`. Die UI
  normalisiert sichtbar beim Verlassen des Felds, die API nicht. Beträge sind
  bewusst ganze Euro – in der Hilfe erwähnen.
- ~~Service-Worker-Fallback / Manifest ohne Icons~~ (2026-09-13: vorgecachte
  Seite `/offline` als Navigations-Fallback, Icons 192/512 + maskable + SVG +
  Apple-Touch-Icon, App installierbar).

### Veröffentlichung

- ~~Interne Daten im Repo~~ (behoben 2026-09-13: `run.py`, `README.md` und
  `deploy/README_RASPI.md` nutzen Platzhalter statt privater IPs/Benutzer).
- ~~README veraltet~~ (behoben 2026-09-13: requirements-Block, Farbschema,
  FAB, Einstellungen, Dokumente, Datenblatt-CSV, Konfig-Tabelle,
  Projektstruktur, Routen-Tabelle). Nicht vorhandene UI (`aktiv`, Suche,
  Freitext-Import) ist jetzt als solche gekennzeichnet statt beworben.
- ~~`LICENSE`~~ (MIT, ergänzt 2026-09-13).
- ~~CI, `HEALTHCHECK`, non-root `USER`~~ (2026-09-13: GitHub-Actions-Workflow
  mit pyflakes/Tests/Docker-Build, mehrstufiges Dockerfile mit Test-Stage,
  `USER motodb` (UID 1000), `HEALTHCHECK` auf `/health`).
- ~~`run.py` mit festem `debug=True`~~ (2026-09-13: Debug nur mit `FLASK_DEBUG=1`).
- `AUDIT_REPORT.md` für ein öffentliches Repo ggf. nach `docs/` verschieben
  oder kürzen.

## Empfohlene Reihenfolge

1. ~~`.env.http` anpassen und Container neu bauen/starten~~ (erledigt 2026-09-13).
2. ~~`LICENSE` ergänzen; README und interne IPs/Namen bereinigen~~ (erledigt).
3. ~~Toten Code entfernen~~ (erledigt).
4. ~~Dockerfile: non-root User, `HEALTHCHECK`, Tests im Build ausführbar; CI~~ (erledigt).
5. ~~PWA-Manifest-Icons und Service-Worker-Fallback; `run.py` ohne festes
   `debug=True`~~ (erledigt).

Alle Punkte der Liste vom 2026-09-13 sind damit abgearbeitet. Verbleibend
sind nur die bewusst zurückgestellten Themen (Sitzungs-Timeout, Rate-Limit
pro Worker, Sicherungsort auf `/data` einschränken, Alembic-Migrationen).

## Nachtrag 2026-09-17: Risiko für einen Raspberry Pi im Netz

Fokus: Angriffsvektoren, die den ganzen Pi treffen (nicht nur die App). Der
Betriebszustand wurde live geprüft: Container nur auf `127.0.0.1:5001`, nginx
auf `:80` (HTTP, LAN), Tailscale `serve` tailnet-only (kein Funnel; proxyt an
nginx vorbei direkt auf 5001), `MOTODB_TRUST_PROXY_HEADERS=true`,
Registrierung offen. Auth-, CSRF-, Pfad- und Upload-Checks: keine neuen
Befunde.

### Behoben (Code)

1. **Bild-Decompression-Bomb.** `Image.MAX_IMAGE_PIXELS` warnte bis zum
   Doppelten nur; ein einfarbiges 48-MP-PNG (wenige KB) belegte dekodiert
   ~400 MB pro Request, acht parallel überfordern einen 4-GB-Pi. Fix: Limit
   12 MP, Prüfung von `width*height` vor dem Dekodieren, Pillow-Warnung wird
   zum Fehler (`app/utils.py`).
2. **CSV-Importe ohne Zeilenlimit.** 32-MB-CSV → Millionen ORM-Objekte und
   DB-Zeilen; das Speicherlimit zählt nur Uploads, nicht die DB. Fix: 1 MB /
   500 Zeilen für Datenblatt- und Checklisten-CSV, 200 Punkte je Checkliste
   (Datei und Formular), Datenblatt auf 500 Einträge (`app/utils.py`,
   `app/routes.py`).
3. **`/user/export` baute das ZIP komplett im RAM** (bis Speicherlimit +
   PDFs, parallel aufrufbar). Fix: `SpooledTemporaryFile`, ab 4 MB auf Platte
   (`app/auth.py`).
4. **`AUTH_ATTEMPTS` wuchs unbegrenzt** (ein Key je probierter E-Mail, nie
   aufgeräumt). Fix: abgelaufene Keys werden bei jedem Auth-Request entfernt.
5. **Default-Admin-Passwort im Heimnetz-Modus stillschweigend erlaubt.** Fix:
   Log-Warnung beim Start und Banner für den betroffenen Admin auf jeder
   Seite, bis das Passwort geändert ist (Hash-Vergleich, wirkt in allen
   Gunicorn-Workern ohne Abstimmung).
6. **Container ohne Ressourcenlimits.** Fix: `compose.yaml` mit
   `mem_limit`/`memswap_limit` 768 MB, `pids_limit` 256, `cap_drop: ALL`,
   `no-new-privileges`; `docker run`-Variante in `deploy/README_RASPI.md`.

Verifikation: `docker build --target test .` → pyflakes sauber, **41 Tests
OK** (36 bestehende + 5 neue).

### Betrieb (außerhalb des Repos, vom Betreiber zu erledigen)

- **Portainer auf `0.0.0.0:9443` mit `/var/run/docker.sock`** – wer
  Portainer übernimmt, hat root auf dem Pi; Docker-Ports umgehen ufw. An die
  Tailscale-IP oder `127.0.0.1` binden, Image regelmäßig aktualisieren.
- **SSH-Passwort-Login** prüfen (`sudo sshd -T | grep -i passwordauth`),
  Key-only bevorzugen.
- **Default-Admin-Passwort** prüfen bzw. nach dem Deploy auf das Banner
  achten.
- `apply-config.sh` (docker run) um die Limits aus `compose.yaml` ergänzen.

### Weiterhin bewusst offen

Sitzungs-Timeout, Passwortwechsel loggt andere Sitzungen nicht aus (erledigt 2026-11-29),
Rate-Limit pro Worker, HTTP-Klartext im LAN (über Tailscale HTTPS),
Alembic-Migrationen.

## Nachtrag 2026-10-22: Abhängigkeits- und Host-Updates

Anlass: Update-Prüfung aller Bausteine. `pip-audit` meldete gegen die
September-Pins 36 Advisories (Pillow, pypdf, Werkzeug).

### App (PR #34 und #35, gemergt und deployt)

| Paket | vorher | jetzt | Anmerkung |
|---|---|---|---|
| Pillow | 12.2.0 | 13.0.0 | 9 CVEs; GIF/MSP/PDF-Parser waren durch `formats=` nicht erreichbar |
| pypdf | 6.13.2 | 6.21.2 | präparierte PDFs (Endlosschleifen, Speicherspitzen) in `extract_pdf_text` |
| Werkzeug | 3.1.8 | 3.1.9 | `safe_join` mit Windows-Gerätenamen |
| fpdf2 / gunicorn | 2.8.7 / 26.0.0 | 2.8.9 / 26.2.0 | Bugfixes |
| Python (Image, CI) | 3.12 | 3.14 | 3.12 bekommt nur noch Sicherheitsfixes |

Transitiv: SQLAlchemy 2.0.52 → 2.1.6. CI-Actions auf Node-24-Versionen
(checkout v7, setup-python v7, setup-buildx v4, build-push v7).

Verifikation: Test-Stage mit Python 3.14.9 → pyflakes sauber, **43 Tests OK**,
keine DeprecationWarnings; CI grün; nach dem Deploy Container `healthy`,
`/health` und `/login` über nginx 200, SQLite-Integrität `ok`. Sicherung vor
dem Deploy: `data/backups/pre-updates-deploy_20261022_101524`.

### Host (vom Betreiber bzw. mit Freigabe erledigt)

- `apt full-upgrade` + Neustart: Kernel 6.18.50, nginx `1.26.3-3+deb13u10`,
  OpenSSH `10.0p1-7+deb13u4`, OpenSSL 3.5.7, sudo `deb13u2`, Docker 29.9.2.
  Danach keine ausstehenden Updates.
- Portainer 2.39.2 → 2.45.3 (Volume-Sicherung vorher, `InstanceID`
  unverändert). Bindung weiterhin nur an die Tailscale-IP; der Punkt
  „Portainer auf `0.0.0.0:9443`“ aus dem Nachtrag 2026-09-17 ist damit
  erledigt, ebenso Key-only-SSH.
- Ablauf für künftige Updates inkl. Sicherung und Rollback:
  `deploy/UPDATE_RASPI.md`.

### Weiterhin offen

Unverändert die Punkte aus „Weiterhin bewusst offen“ oben sowie die
Compose-↔-`docker run`-Doppelung im Betrieb.

## Nachtrag 2026-11-29: Sicherheits- und Update-Prüfung

Anlass: Update- und Schwachstellen-Prüfung. `pip-audit` (PyPI- und
OSV-Datenbank) meldet für die installierten Pakete keine bekannten Lücken.
Die Code-Durchsicht ergab sechs Befunde; alle wurden mit einem Probe-Skript
gegen eine Wegwerf-Instanz nachgestellt und nach dem Fix erneut geprüft.

### Behoben (Code)

1. **Mittel – Fremde Uploads über `..` im Pfad.** `/uploads/<eigene_id>/../<fremde_id>/…`
   prüfte den Besitz am ersten URL-Segment, ausgeliefert wurde aber der
   aufgelöste Pfad. Fix: Besitzprüfung am aufgelösten Pfad, erst danach
   Existenzprüfung (kein Existenz-Orakel für fremde Dateien).
2. **Mittel – Sitzungen überlebten Kontolöschung und Passwortwechsel.** Die
   Sitzung enthielt nur die Nutzer-ID; SQLite vergibt die ID eines gelöschten
   letzten Kontos neu, ein noch angemeldetes Gerät sah dann das neue Konto.
   Fix: Sitzungs-ID = ID + HMAC über den Passwort-Hash (`User.get_id`).
   Erledigt damit auch den bisher offenen Punkt „Passwortwechsel loggt andere
   Sitzungen nicht aus“. Einmalig müssen sich alle Nutzer neu anmelden.
3. **Niedrig – Letzter Admin konnte sich selbst löschen.** Beim nächsten Start
   wurde dann ein registriertes Konto `admin` still zum Admin bzw. der
   Default-Admin mit bekanntem Passwort angelegt. Fix: Selbstlöschung des
   letzten Admins gesperrt; ein bestehendes Konto `admin`/`admin@localhost`
   wird nicht mehr befördert (Log-Warnung statt dessen).
4. **Niedrig – Open Redirect über `next`.** Browser entfernen Tab/Zeilenumbruch
   aus URLs, `/\t/evil.example` wurde zu `//evil.example`; ein Zeilenumbruch
   führte zu einem 500er. Fix: Steuerzeichen und Backslash werden abgelehnt.
5. **Niedrig – 500er durch API-Eingaben.** Objekte/Listen in Textfeldern,
   Zahlen über dem SQLite-Integer-Bereich, Hochzahlen wie „²“ (`str.isdigit`)
   und eine Liste statt Objekt bei der Datenblatt-Reihenfolge. Fix:
   `clean_text`, `parse_int` nur mit ASCII-Ziffern und Obergrenze,
   Typprüfung für `order`.
6. **Niedrig – `/api/sync` ohne Mengenlimit.** Fix: höchstens 100 Einträge je
   Liste und Request; der Rest bleibt beim Client und geht beim nächsten Sync mit.

### Abhängigkeiten

| Paket | vorher | jetzt | Anmerkung |
|---|---|---|---|
| pypdf | 7.0.1 | 7.2.0 | Härtungen gegen präparierte PDFs (7.1.1, 7.2.0) |
| gunicorn | 27.0.0 | 27.0.1 | Bugfixes (ASGI, hier nicht genutzt) |
| SQLAlchemy / fonttools (transitiv) | 2.1.8 / 4.68.0 | 2.1.9 / 4.69.1 | |
| Debian-Pakete im Image | glibc, OpenSSL u. a. veraltet | aktuell | `apt-get upgrade` im Dockerfile, da das Basis-Image Fixes erst verzögert enthält |

Verifikation: Test-Stage → pyflakes sauber, **50 Tests OK** (43 bestehende +
7 neue), keine DeprecationWarnings; im neuen Image keine offenen apt-Updates.

### Betrieb (außerhalb des Repos, erledigt 2026-11-29)

- **Deploy** von PR #38 auf dem Pi mit vorheriger Sicherung (DB per
  SQLite-Backup-API, `.env.http`, Rollback-Tag des alten Images).
- **Tailscale** neu angemeldet (Node-Key war seit 2026-11-22 abgelaufen).
  Stolperstein: Der erste Login lief mit einem anderen Konto und legte den Pi
  in ein neues, leeres Tailnet mit neuer IP. Korrektur per `tailscale logout`
  und erneutem Login im richtigen Tailnet; der Pi erhielt dort seine alte IP
  zurück. `tailscale logout` löscht die `serve`-Konfiguration, sie musste mit
  `tailscale serve --bg --https=443 http://127.0.0.1:5001` neu gesetzt werden.
- **Portainer** 2.45.3 → 2.45.4 (Volume vorher gesichert, Rollback-Tag des
  alten Images, Datenbank-Migration laut Log sauber). Bindung weiterhin nur an
  die Tailscale-IP.
- **Host-Updates** mit Reboot: Kernel 6.18.60, Docker 29.10.1, nginx
  `deb13u11`, OpenSSL 3.5.9, glibc, sudo. Ein erster Durchlauf ohne
  `apt update` brachte nur einen Teil der Updates.
- **`unattended-upgrades`** installiert: täglich nur Debian und
  Debian-Security, kein automatischer Reboot
  (`/etc/apt/apt.conf.d/20auto-upgrades`, `52motodb-unattended`). Kernel,
  Docker und Tailscale bleiben manuell.
- **`/srv/motorrad-service/app/.env`** gelöscht: ungenutzter Rest aus dem Juni
  und world-readable; der Container liest nur `/srv/motorrad-service/.env.http`
  (Rechte `600`).
- Alte Worktrees und gemergte Branches aufgeräumt.

### Repo-Einstellungen (GitHub, erledigt 2026-11-29)

- **Dependabot:** Alerts und automatische Sicherheits-PRs aktiviert,
  wöchentliche Versions-Updates über `.github/dependabot.yml` (PR #39).
- **Secret Scanning** mit Push Protection aktiviert.
- **Automatisches Löschen** der Head-Branches nach dem Merge aktiviert.

### Weiterhin bewusst offen

Sitzungs-Timeout, Rate-Limit pro Worker, HTTP-Klartext im LAN,
Alembic-Migrationen, Sicherungsort auf `/data` einschränken.
