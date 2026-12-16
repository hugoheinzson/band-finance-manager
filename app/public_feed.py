"""Termine für Musiker: eine geteilte, nicht verlinkte Seite + Kalender-Abos (ICS).

Der Band Manager bleibt die einzige Datenquelle. Dieses Modul erzeugt daraus einen kleinen, statischen
Spiegel unter `<Datenverzeichnis>/public/site/`:

    site/robots.txt, site/index.html, site/.htaccess   ← Wurzel der Subdomain: leer, nicht indexieren
    site/<token>/index.html                            ← die Seite für Musiker
    site/<token>/fix.ics | anfragen.ics | alle.ics     ← drei Abos, je nach gewünschter Unschärfe
    site/<token>/termine.json                          ← dieselben Daten maschinenlesbar

Hochgeladen wird der Ordner vom Host aus (deploy/publish-public.sh, rsync über SSH) – der Container
braucht dafür weder Schlüssel noch Netzzugang nach außen. Der Generator schreibt nur, wenn sich der
veröffentlichte Inhalt wirklich geändert hat; dann zeigt `.stamp` dem Host, dass es etwas zu tun gibt.

Veröffentlicht werden NUR diese Felder: Datum (bzw. unscharfer Termin), Status, `public_title`, Ort,
Location, Adresse. Titel, Gage, Kontakte, Veranstalter, Notizen bleiben intern.
"""

from __future__ import annotations

import hashlib
import html
import json
import logging
import os
import re
import secrets
import shutil
import sqlite3
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote, urlparse
from zoneinfo import ZoneInfo

from . import config, db

logger = logging.getLogger("band-manager.public")

PUBLIC_URL = os.getenv("BANDMANAGER_PUBLIC_URL", "").rstrip("/")   # z. B. https://termine.example.org
FEED_PREFIX = os.getenv("BANDMANAGER_FEED_PREFIX", "") or config.BAND_NAME  # Präfix im Kalender-Betreff
TZ = ZoneInfo(os.getenv("TZ", "Europe/Berlin"))
# Vergangene Gigs vor diesem Datum nicht veröffentlichen (Altbestand ohne Angaben für Musiker). Leer = alle.
PUBLIC_SINCE = os.getenv("BANDMANAGER_PUBLIC_SINCE", "")
GENERATOR_VERSION = 2  # hochzählen, wenn sich Seite/Feeds/Assets ändern
ASSETS = Path(__file__).resolve().parent / "public_assets"  # App-Icons (generisch, ohne Bandnamen)


def public_dir() -> Path:
    return Path(os.getenv("BANDMANAGER_PUBLIC_DIR", db.DB_PATH.parent / "public"))


def push_status_file() -> Path:
    # Liegt bewusst NICHT im (vom Container beschriebenen) public/-Ordner, damit der Host ihn schreiben darf.
    return db.DB_PATH.parent / "public-push-status.json"


def enabled() -> bool:
    return bool(PUBLIC_URL)


# --------------------------------------------------------------------------- #
# Geheimer Pfad
# --------------------------------------------------------------------------- #


def _token_file() -> Path:
    return public_dir() / "token"


def token() -> str:
    f = _token_file()
    if f.exists():
        t = f.read_text().strip()
        if re.fullmatch(r"[a-z0-9]{16,64}", t):
            return t
    return rotate_token()


def rotate_token() -> str:
    """Neuen geheimen Pfad erzeugen. Der alte Ordner verschwindet beim nächsten Upload (rsync --delete)."""
    f = _token_file()
    f.parent.mkdir(parents=True, exist_ok=True)
    t = secrets.token_hex(12)  # 96 Bit, nur [0-9a-f] – lässt sich auch vorlesen
    f.write_text(t + "\n")
    _state_file().unlink(missing_ok=True)  # erzwingt Neuaufbau
    return t


# --------------------------------------------------------------------------- #
# Status → was Musiker sehen
# --------------------------------------------------------------------------- #

# Stufe 1 = fix, 2 = Anfrage, 3 = Bewerbung. Ein Abo zeigt alles bis zu seiner Stufe.
LEVEL = {"bestaetigt": 1, "abgerechnet": 1, "angebot": 2, "anfrage": 2, "bewerbung": 3}
LABEL = {1: "Fix", 2: "Anfrage", 3: "Bewerbung"}
FEEDS = (
    ("fix", 1, "nur fixe Termine"),
    ("anfragen", 2, "fix + Anfragen"),
    ("alle", 3, "alles inkl. Bewerbungen"),
)


def _level_before_cancel(conn: sqlite3.Connection, gig_id: int) -> int:
    """Wie weit war ein abgesagter Gig? Steht im Status-Protokoll; ohne Protokoll (Import) = Bewerbung."""
    r = conn.execute("SELECT text FROM events WHERE gig_id = ? AND kind = 'status' AND text LIKE '%→ abgesagt' "
                     "ORDER BY id DESC LIMIT 1", (gig_id,)).fetchone()
    if r:
        m = re.match(r"Status (\w+) →", r["text"])
        if m and m.group(1) in LEVEL:
            return LEVEL[m.group(1)]
    return 3


def collect(conn: sqlite3.Connection, today: str | None = None) -> list[dict]:
    """Alle veröffentlichten Gigs als schlanke Einträge – nur Felder, die Musiker sehen dürfen."""
    today = today or date.today().isoformat()
    rows = conn.execute("SELECT * FROM gigs WHERE status != 'vorlage' AND published = 1 "
                        "ORDER BY COALESCE(date, '9999'), id").fetchall()
    out = []
    for g in rows:
        g = dict(g)
        if PUBLIC_SINCE and g["date"] and g["date"] < PUBLIC_SINCE and g["date"] < today:
            continue
        if g["status"] == "abgerechnet" and not g["date"]:
            continue  # Altbestand ohne Datum – für Musiker ohne Nutzen
        cancelled = g["status"] == "abgesagt"
        if cancelled:
            # Abgesagte nur, wenn sie ein Datum haben (sonst nie im Kalender gewesen) – dann dauerhaft als „abgesagt“
            if not g["date"]:
                continue
            level = _level_before_cancel(conn, g["id"])
        else:
            level = LEVEL.get(g["status"], 3)
        out.append({
            "id": g["id"],
            "date": g["date"],
            "date_note": g["date_note"] if not g["date"] else "",
            "status": "abgesagt" if cancelled else ("fix" if level == 1 else "anfrage" if level == 2 else "bewerbung"),
            "status_label": "Abgesagt" if cancelled else LABEL[level],
            "level": level,
            "cancelled": cancelled,
            "past": bool(g["date"] and g["date"] < today),
            "title": g["public_title"] or "Auftritt",
            "city": g["city"],
            "location": g["location"],
            "address": g["address"],
            "updated_at": g["updated_at"],
        })
    return out


def warnings(entries: list[dict], conn: sqlite3.Connection) -> list[dict]:
    """Anstehende veröffentlichte Gigs, denen Angaben für Musiker fehlen (für die Admin-Ansicht)."""
    out = []
    for e in entries:
        if e["past"] or e["cancelled"]:
            continue
        missing = [lbl for k, lbl in (("title", "Beschreibung"), ("city", "Ort")) if
                   (e[k] == "Auftritt" if k == "title" else not e[k])]
        if missing:
            t = conn.execute("SELECT title FROM gigs WHERE id = ?", (e["id"],)).fetchone()["title"]
            out.append({"id": e["id"], "title": t, "missing": missing})
    return out


# --------------------------------------------------------------------------- #
# ICS (RFC 5545)
# --------------------------------------------------------------------------- #


def _ics_text(s: str) -> str:
    return s.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\r", "").replace("\n", "\\n")


def _fold(line: str) -> str:
    """Zeilen > 75 Oktette umbrechen (Folgezeile beginnt mit Leerzeichen), ohne UTF-8-Zeichen zu zerschneiden."""
    out, cur = [], b""
    for ch in line:
        b = ch.encode()
        if len(cur) + len(b) > (75 if not out else 74):
            out.append(cur.decode())
            cur = b""
        cur += b
    out.append(cur.decode())
    return "\r\n ".join(out)


def _utc(ts: str) -> str:
    """'yyyy-mm-dd hh:mm:ss' (lokal) → '20261216T201400Z'."""
    try:
        dt = datetime.strptime(ts[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=TZ)
    except ValueError:
        dt = datetime.now(TZ)
    return dt.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _sequence(ts: str) -> int:
    """Monoton steigende Versionsnummer je Änderung (Minuten seit 2020) – Kalender übernehmen dann sicher das Update."""
    try:
        dt = datetime.strptime(ts[:19], "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return 0
    return max(0, int((dt - datetime(2020, 1, 1)).total_seconds() // 60))


def summary_of(e: dict) -> str:
    where = e["city"] or e["location"]
    text = e["title"] + (f" · {where}" if where else "")
    tag = {"anfrage": "[Anfrage] ", "bewerbung": "[Bewerbung] ", "abgesagt": "[ABGESAGT] "}.get(e["status"], "")
    return f"{FEED_PREFIX}: {tag}{text}" if FEED_PREFIX else tag + text


def _location_of(e: dict) -> str:
    parts = [e["location"], e["address"]]
    if e["city"] and e["city"] not in (e["address"] or ""):
        parts.append(e["city"])
    return ", ".join(p for p in parts if p)


def ics(entries: list[dict], feed: str, max_level: int, page_url: str) -> str:
    host = urlparse(PUBLIC_URL).hostname or "band-manager.local"
    feed_label = dict((f, lbl) for f, _, lbl in FEEDS)[feed]
    name = f"{config.BAND_NAME} – Termine ({feed_label})"
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Band Manager//Termine//DE", "CALSCALE:GREGORIAN",
             "METHOD:PUBLISH", f"X-WR-CALNAME:{_ics_text(name)}", "X-WR-TIMEZONE:Europe/Berlin",
             "REFRESH-INTERVAL;VALUE=DURATION:PT1H", "X-PUBLISHED-TTL:PT1H"]
    for e in entries:
        if not e["date"] or e["level"] > max_level:
            continue
        d = date.fromisoformat(e["date"])
        desc = [f"Status: {e['status_label']}", f"Was: {e['title']}"]
        if e["city"]:
            desc.append(f"Ort: {e['city']}")
        if e["location"]:
            desc.append(f"Location: {e['location']}")
        if e["address"]:
            desc.append(f"Adresse: {e['address']}")
        desc.append(f"Alle Termine: {page_url}")
        lines += [
            "BEGIN:VEVENT",
            f"UID:gig-{e['id']}@{host}",
            f"DTSTAMP:{_utc(e['updated_at'])}",
            f"LAST-MODIFIED:{_utc(e['updated_at'])}",
            f"SEQUENCE:{_sequence(e['updated_at'])}",
            f"DTSTART;VALUE=DATE:{d:%Y%m%d}",
            f"DTEND;VALUE=DATE:{d + timedelta(days=1):%Y%m%d}",
            f"SUMMARY:{_ics_text(summary_of(e))}",
            f"DESCRIPTION:{_ics_text(chr(10).join(desc))}",
            f"URL:{page_url}",
            "STATUS:" + ("CANCELLED" if e["cancelled"] else "CONFIRMED" if e["level"] == 1 else "TENTATIVE"),
            # Bewerbungen und Absagen blockieren nichts – sie stehen nur als Hinweis im Kalender.
            "TRANSP:" + ("TRANSPARENT" if e["cancelled"] or e["level"] == 3 else "OPAQUE"),
        ]
        loc = _location_of(e)
        if loc:
            lines.append(f"LOCATION:{_ics_text(loc)}")
        lines.append("END:VEVENT")
    lines.append("END:VCALENDAR")
    return "\r\n".join(_fold(x) for x in lines) + "\r\n"


# --------------------------------------------------------------------------- #
# HTML
# --------------------------------------------------------------------------- #

_WD = ("Mo", "Di", "Mi", "Do", "Fr", "Sa", "So")
_MON = ("Januar", "Februar", "März", "April", "Mai", "Juni", "Juli", "August", "September", "Oktober",
        "November", "Dezember")


def _esc(s: str) -> str:
    return html.escape(s or "", quote=True)


def _card(e: dict) -> str:
    if e["date"]:
        d = date.fromisoformat(e["date"])
        when = f'<div class="d"><b>{d.day}</b><span>{_MON[d.month - 1][:3]}</span><small>{_WD[d.weekday()]}</small></div>'
    else:
        when = '<div class="d open"><b>?</b><span>offen</span></div>'
    where = []
    if e["location"]:
        where.append(f"<span>{_esc(e['location'])}</span>")
    addr = e["address"] or ""
    if addr or e["city"]:
        q = quote(", ".join(x for x in (e["location"], addr, e["city"] if e["city"] not in addr else "") if x))
        label = _esc(addr) if addr else _esc(e["city"])
        where.append(f'<a href="https://www.google.com/maps/search/?api=1&amp;query={q}" target="_blank" '
                     f'rel="noopener noreferrer">{label} ↗</a>')
    note = f'<div class="note">{_esc(e["date_note"])}</div>' if e["date_note"] else ""
    loc = f'<div class="loc">{" · ".join(where)}</div>' if where else ""
    return (f'<li class="g {e["status"]}" data-level="{e["level"]}">{when}<div class="b">'
            f'<div class="t"><span class="badge {e["status"]}">{_esc(e["status_label"])}</span>'
            f'<h3>{_esc(e["title"])}</h3></div>'
            f'<div class="w">{_esc(e["city"]) or "Ort offen"}</div>{loc}{note}</div></li>')


def _group_by_month(entries: list[dict]) -> str:
    out, cur = [], None
    for e in entries:
        d = date.fromisoformat(e["date"])
        key = (d.year, d.month)
        if key != cur:
            if cur is not None:
                out.append("</ul>")
            out.append(f'<h2 class="m">{_MON[d.month - 1]} {d.year}</h2><ul class="list">')
            cur = key
        out.append(_card(e))
    if cur is not None:
        out.append("</ul>")
    return "".join(out)


_CSS = """
:root{--bg:#f6f5f2;--card:#fff;--ink:#1d1d1f;--mut:#6b6b70;--line:#e4e2dc;--acc:#8a5a00;
--fix:#1f7a3a;--fixbg:#e5f4e9;--anf:#8a5a00;--anfbg:#fbf0d9;--bew:#55557a;--bewbg:#ececf4;--ab:#a12a2a;--abbg:#f8e3e3}
@media (prefers-color-scheme:dark){:root{--bg:#141416;--card:#1e1e21;--ink:#ececee;--mut:#9a9aa2;--line:#2e2e33;
--fixbg:#17301f;--fix:#7fd39a;--anfbg:#33280f;--anf:#f0c36a;--bewbg:#26263a;--bew:#b5b5e0;--abbg:#3a1a1a;--ab:#f09a9a}}
*{box-sizing:border-box}body{margin:0;font:16px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;
background:var(--bg);color:var(--ink)}main{max-width:720px;margin:0 auto;padding:20px 16px 60px}
header h1{font-size:24px;margin:8px 0 2px}header p{margin:0;color:var(--mut);font-size:14px}
.subs{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:14px 16px;margin:18px 0}
.subs h2{font-size:15px;margin:0 0 4px}.subs p{margin:0 0 10px;color:var(--mut);font-size:13px}
.feeds{display:grid;gap:8px}.feed{display:flex;flex-wrap:wrap;align-items:center;gap:6px 10px;padding:8px 0;border-top:1px solid var(--line)}
.feed b{flex:1 1 180px;font-weight:600;font-size:14px}.feed a,.feed button{font:inherit;font-size:13px;padding:6px 10px;border-radius:8px;
border:1px solid var(--line);background:var(--bg);color:var(--ink);text-decoration:none;cursor:pointer}
.feed a.p{background:var(--ink);color:var(--bg);border-color:var(--ink)}
.filters{display:flex;gap:6px;flex-wrap:wrap;margin:6px 0 4px}.filters button{font:inherit;font-size:13px;padding:6px 12px;border-radius:20px;
border:1px solid var(--line);background:var(--card);color:var(--ink);cursor:pointer}.filters button[aria-pressed=true]{background:var(--ink);color:var(--bg)}
h2.m{font-size:13px;text-transform:uppercase;letter-spacing:.06em;color:var(--mut);margin:22px 0 8px}
ul.list{list-style:none;margin:0;padding:0;display:grid;gap:8px}
li.g{display:flex;gap:14px;background:var(--card);border:1px solid var(--line);border-radius:14px;padding:12px 14px}
li.g.abgesagt{opacity:.65}li.g.abgesagt h3{text-decoration:line-through}
.d{flex:0 0 46px;text-align:center;line-height:1.1}.d b{display:block;font-size:22px}.d span{display:block;font-size:12px;text-transform:uppercase;color:var(--mut)}
.d small{font-size:11px;color:var(--mut)}.d.open b{color:var(--mut)}
.b{min-width:0;flex:1}.t{display:flex;align-items:center;gap:8px;flex-wrap:wrap}.t h3{font-size:16px;margin:0}
.w{font-weight:500;margin-top:2px}.loc{color:var(--mut);font-size:14px;margin-top:2px}.loc a{color:inherit}
.note{font-size:13px;color:var(--mut);margin-top:4px}
.badge{font-size:11px;font-weight:700;text-transform:uppercase;letter-spacing:.04em;padding:2px 7px;border-radius:6px}
.badge.fix{background:var(--fixbg);color:var(--fix)}.badge.anfrage{background:var(--anfbg);color:var(--anf)}
.badge.bewerbung{background:var(--bewbg);color:var(--bew)}.badge.abgesagt{background:var(--abbg);color:var(--ab)}
details{margin-top:26px}summary{cursor:pointer;color:var(--mut);font-size:14px}
.legend{font-size:13px;color:var(--mut);margin-top:30px;border-top:1px solid var(--line);padding-top:12px}
.hide{display:none!important}
.install{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:12px 16px;margin:0 0 18px}
.install summary{color:var(--ink);font-weight:600;font-size:15px}
.install ol{margin:8px 0 4px;padding-left:22px;font-size:14px}.install li{margin:3px 0}
.install h3{font-size:14px;margin:12px 0 0}.install p{font-size:13px;color:var(--mut);margin:8px 0 0}
.install .btn{font:inherit;font-size:14px;padding:8px 14px;border-radius:8px;border:0;background:var(--ink);color:var(--bg);cursor:pointer;margin-top:8px}
@media (display-mode:standalone){.install{display:none}}
"""

_JS = """
const btns=[...document.querySelectorAll('.filters button')];
function apply(max){btns.forEach(b=>b.setAttribute('aria-pressed',+b.dataset.max===max));
document.querySelectorAll('li.g').forEach(li=>li.classList.toggle('hide',+li.dataset.level>max));
document.querySelectorAll('h2.m').forEach(h=>{const ul=h.nextElementSibling;h.classList.toggle('hide',![...ul.children].some(li=>!li.classList.contains('hide')));});
try{localStorage.setItem('termine-filter',max)}catch(e){}}
btns.forEach(b=>b.addEventListener('click',()=>apply(+b.dataset.max)));
let m=3;try{m=+(localStorage.getItem('termine-filter')||3)}catch(e){}apply(m);
document.querySelectorAll('[data-copy]').forEach(b=>b.addEventListener('click',async()=>{
try{await navigator.clipboard.writeText(b.dataset.copy);b.textContent='Kopiert ✓'}catch(e){prompt('Adresse kopieren:',b.dataset.copy)}}));
const ua=navigator.userAgent,ios=/iPhone|iPad|iPod/.test(ua)||(/Macintosh/.test(ua)&&navigator.maxTouchPoints>1),andr=/Android/.test(ua);
const inst=document.querySelector('.install');
if(inst){const sec=inst.querySelector(ios?'[data-os=ios]':andr?'[data-os=android]':null);
if(sec){inst.querySelectorAll('[data-os]').forEach(x=>x.classList.toggle('hide',x!==sec));}
if(ios&&!/Safari/.test(ua)||/CriOS|FxiOS|EdgiOS/.test(ua)){inst.querySelector('[data-hint=safari]')?.classList.remove('hide')}}
let deferred;window.addEventListener('beforeinstallprompt',e=>{e.preventDefault();deferred=e;
const b=document.querySelector('#installBtn');if(b){b.classList.remove('hide');b.onclick=async()=>{deferred.prompt();await deferred.userChoice;b.classList.add('hide')}}});
if('serviceWorker' in navigator)navigator.serviceWorker.register('sw.js',{scope:'./'}).catch(()=>{});
"""


def page(entries: list[dict], base_url: str, stand: str) -> str:
    upcoming = [e for e in entries if e["date"] and not e["past"]]
    undated = [e for e in entries if not e["date"]]
    past = sorted((e for e in entries if e["past"]), key=lambda e: e["date"], reverse=True)
    feeds = []
    for f, _, lbl in FEEDS:
        https = f"{base_url}/{f}.ics"
        webcal = "webcal://" + https.split("://", 1)[1]
        google = "https://calendar.google.com/calendar/r?cid=" + quote(webcal, safe="")
        feeds.append(f'<div class="feed"><b>{_esc(lbl[0].upper() + lbl[1:])}</b>'
                     f'<a class="p" href="{_esc(webcal)}">Abonnieren</a>'
                     f'<a href="{_esc(google)}" target="_blank" rel="noopener noreferrer">Google Kalender</a>'
                     f'<button type="button" data-copy="{_esc(https)}">Adresse kopieren</button></div>')
    band = _esc(config.BAND_NAME)
    body = [f'<header><h1>{band} – Termine</h1><p>Stand: {_esc(stand)} · nur für die Band, bitte nicht weitergeben</p></header>',
            '<section class="subs"><h2>In den eigenen Kalender holen</h2>'
            '<p>Einmal abonnieren – Änderungen, neue Termine und Absagen kommen dann von selbst. '
            'Apple aktualisiert etwa stündlich, Google teils erst nach einigen Stunden.</p>'
            f'<div class="feeds">{"".join(feeds)}</div></section>',
            '<div class="filters" role="group" aria-label="Anzeigen">'
            '<button type="button" data-max="1">Nur fix</button>'
            '<button type="button" data-max="2">+ Anfragen</button>'
            '<button type="button" data-max="3">+ Bewerbungen</button></div>']
    body.insert(1, _INSTALL)
    body.append(_group_by_month(upcoming) if upcoming else '<p class="note">Gerade keine anstehenden Termine.</p>')
    if undated:
        body.append('<h2 class="m">Noch ohne festes Datum</h2><ul class="list">' + "".join(map(_card, undated)) + "</ul>")
    if past:
        body.append(f"<details><summary>Vergangene Termine ({len(past)})</summary>{_group_by_month(past)}</details>")
    body.append('<p class="legend"><b>Fix</b> = gebucht · <b>Anfrage</b> = Veranstalter ist dran, noch nicht sicher · '
                '<b>Bewerbung</b> = wir haben uns beworben, eher unwahrscheinlich – gern vormerken, nicht blocken · '
                '<b>Abgesagt</b> = findet ohne uns statt.</p>')
    return ("<!doctype html><html lang=\"de\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
            "<meta name=\"robots\" content=\"noindex,nofollow\"><meta name=\"referrer\" content=\"no-referrer\">"
            "<link rel=\"manifest\" href=\"manifest.webmanifest\">"
            "<link rel=\"icon\" href=\"icon-192.png\"><link rel=\"apple-touch-icon\" href=\"apple-touch-icon.png\">"
            "<meta name=\"theme-color\" content=\"#B8862E\"><meta name=\"apple-mobile-web-app-capable\" content=\"yes\">"
            "<meta name=\"mobile-web-app-capable\" content=\"yes\">"
            f"<meta name=\"apple-mobile-web-app-title\" content=\"{_esc(_short_name())}\">"
            f"<title>{band} – Termine</title><style>{_CSS}</style></head><body><main>"
            + "".join(body) + f"</main><script>{_JS}</script></body></html>\n")


_INSTALL = """<details class="install"><summary>📱 Als App aufs Handy legen</summary>
<p>Dann liegt die Seite wie eine App auf dem Startbildschirm und zeigt den letzten Stand auch ohne Netz.
Für Termine im eigenen Kalender trotzdem oben einmal <b>abonnieren</b> – am besten vorher, direkt im Browser.</p>
<div data-os="ios"><h3>iPhone / iPad</h3><ol>
<li>Diese Seite in <b>Safari</b> öffnen.</li>
<li>Unten (iPad: oben rechts) auf <b>Teilen</b> tippen – das Quadrat mit dem Pfeil nach oben.</li>
<li>Nach unten scrollen, <b>„Zum Home-Bildschirm“</b> wählen, dann <b>„Hinzufügen“</b>.</li></ol>
<p class="hide" data-hint="safari">Du bist gerade nicht in Safari: Link kopieren und in Safari öffnen. In Chrome auf dem iPhone geht es seit iOS 16.4 auch über Teilen → „Zum Home-Bildschirm“.</p></div>
<div data-os="android"><h3>Android</h3><ol>
<li>Diese Seite in <b>Chrome</b> öffnen.</li>
<li>Oben rechts auf <b>⋮</b> tippen.</li>
<li><b>„App installieren“</b> oder <b>„Zum Startbildschirm hinzufügen“</b> wählen und bestätigen.</li></ol>
<button type="button" class="btn hide" id="installBtn">Jetzt installieren</button></div>
</details>"""


def _short_name() -> str:
    return f"{FEED_PREFIX} Termine" if FEED_PREFIX and len(FEED_PREFIX) <= 6 else "Termine"


def _manifest() -> str:
    return json.dumps({
        "name": f"{config.BAND_NAME} – Termine", "short_name": _short_name(), "lang": "de",
        "start_url": "./", "scope": "./", "display": "standalone",
        "background_color": "#f6f5f2", "theme_color": "#B8862E",
        "icons": [{"src": "icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
                  {"src": "icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"}],
    }, ensure_ascii=False, indent=1) + "\n"


def _service_worker(stamp: str) -> str:
    # Netz zuerst (immer aktueller Stand), Cache nur als Rückfall ohne Empfang. ICS-Abos gehen nie über den Cache.
    return f"""/* Termine – Service Worker ({stamp}) */
const C='termine-v{GENERATOR_VERSION}';
const SHELL=['./','manifest.webmanifest','icon-192.png','icon-512.png','apple-touch-icon.png'];
self.addEventListener('install',e=>{{e.waitUntil(caches.open(C).then(c=>c.addAll(SHELL)).then(()=>self.skipWaiting()))}});
self.addEventListener('activate',e=>{{e.waitUntil(caches.keys().then(k=>Promise.all(k.filter(x=>x!==C).map(x=>caches.delete(x)))).then(()=>self.clients.claim()))}});
self.addEventListener('fetch',e=>{{const u=new URL(e.request.url);
if(e.request.method!=='GET'||u.origin!==location.origin||u.pathname.endsWith('.ics'))return;
e.respondWith(fetch(e.request).then(r=>{{if(r.ok){{const cp=r.clone();caches.open(C).then(c=>c.put(e.request,cp))}}return r}})
.catch(()=>caches.match(e.request,{{ignoreSearch:true}}).then(r=>r||caches.match('./'))))}});
"""


_ROOT_HTACCESS = """# Band Manager – Termin-Spiegel (generiert, nicht von Hand ändern)
Options -Indexes
<IfModule mod_headers.c>
  Header always set X-Robots-Tag "noindex, nofollow"
  Header always set Referrer-Policy "no-referrer"
  <FilesMatch "\\.(ics|json|html|js|webmanifest)$">
    Header set Cache-Control "no-cache, must-revalidate"
  </FilesMatch>
</IfModule>
AddType "text/calendar; charset=utf-8" .ics
AddType "application/json; charset=utf-8" .json
AddType "application/manifest+json; charset=utf-8" .webmanifest
AddDefaultCharset utf-8
"""

_ROOT_INDEX = ("<!doctype html><html lang=\"de\"><head><meta charset=\"utf-8\"><meta name=\"robots\" "
               "content=\"noindex,nofollow\"><title>–</title></head><body></body></html>\n")


# --------------------------------------------------------------------------- #
# Erzeugen + schreiben
# --------------------------------------------------------------------------- #


def _state_file() -> Path:
    return public_dir() / "state.json"


def build(conn: sqlite3.Connection, stand: str) -> tuple[dict[str, str | bytes], list[dict]]:
    tok = token()
    base = f"{PUBLIC_URL}/{tok}"
    entries = collect(conn)
    files = {
        "robots.txt": "User-agent: *\nDisallow: /\n",
        # Marker: publish-public.sh löscht auf dem Webspace nur in Ordnern, die ihn tragen (oder leer sind)
        ".band-manager-mirror": "Von Band Manager erzeugt – Inhalt wird bei jedem Upload ersetzt.\n",
        "index.html": _ROOT_INDEX,
        ".htaccess": _ROOT_HTACCESS,
        f"{tok}/index.html": page(entries, base, stand),
        f"{tok}/termine.json": json.dumps({"band": config.BAND_NAME, "stand": stand, "termine": [
            {k: e[k] for k in ("date", "date_note", "status", "title", "city", "location", "address")} for e in entries]},
            ensure_ascii=False, indent=1) + "\n",
    }
    for f, lvl, _ in FEEDS:
        files[f"{tok}/{f}.ics"] = ics(entries, f, lvl, f"{base}/")
    files[f"{tok}/manifest.webmanifest"] = _manifest()
    files[f"{tok}/sw.js"] = _service_worker(stand)
    for icon in ("icon-192.png", "icon-512.png", "apple-touch-icon.png"):
        files[f"{tok}/{icon}"] = (ASSETS / icon).read_bytes()
    return files, entries


def _content_hash(conn: sqlite3.Connection) -> str:
    entries = collect(conn)
    # „past“ mitnehmen: am Tag nach einem Gig wandert er auf der Seite nach „vergangen“ → neu erzeugen
    payload = json.dumps([GENERATOR_VERSION, token(), PUBLIC_URL, FEED_PREFIX, config.BAND_NAME, entries],
                         sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(payload.encode()).hexdigest()


def regenerate(force: bool = False) -> bool:
    """Spiegel neu schreiben, falls sich der veröffentlichte Inhalt geändert hat. True = es wurde geschrieben."""
    if not enabled():
        return False
    with db.tx() as conn:
        h = _content_hash(conn)
        sf = _state_file()
        try:
            old = json.loads(sf.read_text())
        except (OSError, ValueError):
            old = {}
        if not force and old.get("hash") == h and (public_dir() / "site" / ".stamp").exists():
            return False
        stand = datetime.now(TZ).strftime("%d.%m.%Y, %H:%M Uhr")
        files, entries = build(conn, stand)
    site = public_dir() / "site"
    site.mkdir(parents=True, exist_ok=True)
    for rel, content in files.items():
        p = site / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + ".tmp")
        if isinstance(content, bytes):
            tmp.write_bytes(content)
        else:
            tmp.write_text(content, encoding="utf-8")
        os.chmod(tmp, 0o644)
        tmp.replace(p)
    # Ordner alter Tokens entfernen (rsync --delete räumt sie dann auch auf dem Webspace weg)
    keep = {rel.split("/", 1)[0] for rel in files}
    for child in site.iterdir():
        if child.is_dir() and child.name not in keep:
            shutil.rmtree(child)
    for d in [site, *[c for c in site.iterdir() if c.is_dir()]]:
        os.chmod(d, 0o755)
    sf.write_text(json.dumps({"hash": h, "stand": stand, "count": len(entries)}))
    # zuletzt: Signal an den Host (systemd .path-Unit) – direkt schreiben, kein rename
    (site / ".stamp").write_text(datetime.now(timezone.utc).isoformat() + "\n")
    logger.info("Termin-Spiegel neu erzeugt (%d Einträge)", len(entries))
    return True


def status() -> dict:
    """Für die Admin-Ansicht: Links, Stand des Spiegels, letzter Upload, fehlende Angaben."""
    if not enabled():
        return {"enabled": False}
    tok = token()
    base = f"{PUBLIC_URL}/{tok}"
    try:
        st = json.loads(_state_file().read_text())
    except (OSError, ValueError):
        st = {}
    try:
        push = json.loads(push_status_file().read_text())
    except (OSError, ValueError):
        push = None
    with db.tx() as conn:
        entries = collect(conn)
        warn = warnings(entries, conn)
        hidden = conn.execute("SELECT COUNT(*) FROM gigs WHERE published = 0 AND status != 'vorlage'").fetchone()[0]
    return {
        "enabled": True,
        "page_url": base + "/",
        "feeds": [{"key": f, "label": lbl, "url": f"{base}/{f}.ics",
                   "webcal": "webcal://" + f"{base}/{f}.ics".split("://", 1)[1]} for f, _, lbl in FEEDS],
        "stand": st.get("stand"),
        "count": len(entries),
        "upcoming": sum(1 for e in entries if not e["past"]),
        "hidden": hidden,
        "push": push,
        "warnings": warn,
    }


def preview_html() -> str:
    regenerate()
    p = public_dir() / "site" / token() / "index.html"
    return p.read_text(encoding="utf-8")
