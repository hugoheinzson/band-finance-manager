#!/usr/bin/env bash
# Termine für Musiker: den vom Band Manager erzeugten Spiegel (public/site/) per rsync über SSH auf den Webspace laden.
#
# Läuft auf dem Host, nicht im Container – der Container braucht so weder SSH-Schlüssel noch Netz nach außen.
# Ausgelöst von band-manager-publish.path (sobald der Generator public/site/.stamp schreibt) und stündlich vom
# Timer als Nachzügler, falls ein Upload gescheitert ist (Webspace/Netz weg).
#
# Konfiguration über die .env des Projekts:
#   BANDMANAGER_DATA               Datenverzeichnis (enthält public/site/)
#   BANDMANAGER_PUBLIC_SSH         SSH-Ziel, z. B. user@host.example.org (Schlüssel muss hinterlegt sein)
#   BANDMANAGER_PUBLIC_REMOTE_DIR  Zielordner auf dem Webspace = Document Root der Subdomain
#   BANDMANAGER_PUBLIC_URL         öffentliche Basis-URL (nur für den Erreichbarkeits-Check danach)
#   BANDMANAGER_MAIL_CONFIG        SMTP-Config für Fehler-Mails (leer = nur Log)
#
# Sicherheitsnetz: rsync --delete läuft nur, wenn der Zielordner leer ist oder schon den Marker
# .band-manager-mirror trägt – ein falsch gesetzter Pfad kann so keine fremde Website löschen.
#
#   deploy/publish-public.sh          nur hochladen, wenn sich seit dem letzten Erfolg etwas geändert hat
#   deploy/publish-public.sh --force  immer hochladen

set -euo pipefail

PROJECT_DIR="${BANDMANAGER_PROJECT_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
cd "$PROJECT_DIR"
set -a; [ -f .env ] && . ./.env; set +a
export PATH="$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin:$PATH"

DATA_DIR="${BANDMANAGER_DATA:-$HOME/band-manager-data}"; DATA_DIR="${DATA_DIR/#\~/$HOME}"
SITE="$DATA_DIR/public/site"
STATUS="$DATA_DIR/public-push-status.json"
LOG="$DATA_DIR/public-push.log"
SSH_TARGET="${BANDMANAGER_PUBLIC_SSH:-}"
REMOTE_DIR="${BANDMANAGER_PUBLIC_REMOTE_DIR:-}"
FORCE=0; [ "${1:-}" = "--force" ] && FORCE=1

log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*" | tee -a "$LOG"; }

write_status() {  # ok(true|false) message
    python3 - "$STATUS" "$1" "$2" <<'PY'
import json, sys, datetime, pathlib
p = pathlib.Path(sys.argv[1])
try:
    old = json.loads(p.read_text())
except Exception:
    old = {}
ok = sys.argv[2] == "true"
now = datetime.datetime.now().strftime("%d.%m.%Y, %H:%M Uhr")
new = {"ok": ok, "at": now, "message": sys.argv[3],
       "last_ok": now if ok else old.get("last_ok"),
       "mailed": False if ok else old.get("mailed", False)}
p.write_text(json.dumps(new, ensure_ascii=False))
PY
}

fail() {
    log "FEHLER: $*"
    local mailed
    mailed=$(python3 -c "import json,sys;print(json.load(open(sys.argv[1])).get('mailed',False))" "$STATUS" 2>/dev/null || echo False)
    write_status false "$*"
    # Nur beim ersten Fehler in Folge mailen – der Timer versucht es stündlich erneut.
    if [ "$mailed" != "True" ] && [ -n "${BANDMANAGER_MAIL_CONFIG:-}" ]; then
        uv run --no-sync python scripts/backup.py notify "Band Manager: Termin-Upload fehlgeschlagen" \
"$* (Host: $(hostname), $(date '+%d.%m.%Y %H:%M'))

Der Timer versucht es stündlich erneut. Letzte Zeilen aus $LOG:
$(tail -n 15 "$LOG")" >/dev/null 2>&1 && python3 - "$STATUS" <<'PY' || log "(Fehler-Mail konnte nicht gesendet werden)"
import json, sys, pathlib
p = pathlib.Path(sys.argv[1]); d = json.loads(p.read_text()); d["mailed"] = True; p.write_text(json.dumps(d, ensure_ascii=False))
PY
    fi
    exit 1
}

[ -n "$SSH_TARGET" ] && [ -n "$REMOTE_DIR" ] || { log "BANDMANAGER_PUBLIC_SSH / _REMOTE_DIR nicht gesetzt – nichts zu tun"; exit 0; }
[ -f "$SITE/.stamp" ] || { log "Noch kein Spiegel erzeugt ($SITE/.stamp fehlt) – läuft der Container mit BANDMANAGER_PUBLIC_URL?"; exit 0; }
case "$REMOTE_DIR" in
    /*/*[!/]*) ;;
    *) fail "BANDMANAGER_PUBLIC_REMOTE_DIR sieht falsch aus: '$REMOTE_DIR'" ;;
esac

# Nichts geändert seit dem letzten erfolgreichen Upload?
MARK="$DATA_DIR/public-push.done"
# Dann gar keinen Kontakt zum Webspace aufnehmen – auch nicht, wenn der letzte Versuch gescheitert ist: Die Marke
# entsteht nur nach erfolgreichem Upload, der Webspace ist also auf dem aktuellen Stand.
if [ "$FORCE" = 0 ] && [ -f "$MARK" ] && [ ! "$SITE/.stamp" -nt "$MARK" ]; then
    python3 - "$STATUS" <<'PY' || true
import json, sys, pathlib
p = pathlib.Path(sys.argv[1])
d = json.loads(p.read_text()) if p.exists() else {}
if d.get("ok") is False:  # alte Störung ohne ausstehenden Upload nicht weiter als Fehler anzeigen
    d.update(ok=True, at=d.get("last_ok") or d.get("at"), message="aktuell, kein Upload ausstehend", mailed=False)
    p.write_text(json.dumps(d, ensure_ascii=False))
PY
    exit 0
fi

SSH_OPTS=(-o BatchMode=yes -o ConnectTimeout=20)
# Zielordner prüfen/anlegen: leer oder mit Marker, sonst Abbruch
check=$(ssh "${SSH_OPTS[@]}" "$SSH_TARGET" "d='$REMOTE_DIR'; mkdir -p \"\$d\" && if [ -e \"\$d/.band-manager-mirror\" ] || [ -z \"\$(ls -A \"\$d\")\" ]; then echo OK; else echo FREMD; fi" 2>&1) \
    || fail "SSH zu $SSH_TARGET fehlgeschlagen: $check"
[ "$check" = "OK" ] || fail "Zielordner $REMOTE_DIR ist nicht leer und kein Band-Manager-Spiegel – Upload abgebrochen"

STAMP_BEFORE=$(cat "$SITE/.stamp")
# Zeitstempel VOR dem Upload festhalten (touch -r = volle Genauigkeit; ganze Sekunden ließen den Spiegel immer neuer
# wirken). Ändert er sich währenddessen, bleibt .stamp neuer als die Marke und der nächste Lauf lädt erneut hoch.
touch -r "$SITE/.stamp" "$MARK.neu"
out=$(rsync -rlt --delete --delay-updates --chmod=D755,F644 --exclude=.stamp -e "ssh ${SSH_OPTS[*]}" \
      "$SITE/" "$SSH_TARGET:$REMOTE_DIR/" 2>&1) || fail "rsync fehlgeschlagen: $out"
mv -f "$MARK.neu" "$MARK"
[ "$(cat "$SITE/.stamp")" = "$STAMP_BEFORE" ] || log "Spiegel hat sich während des Uploads geändert – nächster Lauf folgt über die .path-Unit"

# Erreichbarkeit (rein informativ – solange die Subdomain fehlt, ist das kein Fehler)
msg="hochgeladen"
if [ -n "${BANDMANAGER_PUBLIC_URL:-}" ]; then
    tok=$(cat "$DATA_DIR/public/token" 2>/dev/null || true)
    code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 15 "${BANDMANAGER_PUBLIC_URL%/}/$tok/" || true)
    code=${code:-000}
    if [ "$code" = "200" ]; then msg="hochgeladen, Seite erreichbar"; else msg="hochgeladen, Seite noch nicht erreichbar (HTTP $code) – Subdomain angelegt?"; fi
fi
write_status true "$msg"
log "OK: $msg"
