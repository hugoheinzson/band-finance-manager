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
GENERATOR_VERSION = 9  # hochzählen, wenn sich Seite/Feeds/Assets ändern
ASSETS = Path(__file__).resolve().parent / "public_assets"  # App-Icons (generisch, ohne Bandnamen)
# Überschrift der Seite (Default: Bandname), z. B. in der Schreibweise des Logos
PUBLIC_TITLE = os.getenv("BANDMANAGER_PUBLIC_TITLE", "") or config.BAND_NAME
# Optionales Theme außerhalb des Repos: logo.(svg|png|webp), theme.css, Schriften – wird nach <token>/theme/ kopiert
_THEME_EXT = {".png", ".svg", ".webp", ".jpg", ".css", ".woff2", ".woff"}


def theme_dir() -> Path:
    return Path(os.getenv("BANDMANAGER_PUBLIC_THEME", db.DB_PATH.parent / "public-theme"))


def theme_files() -> dict[str, bytes]:
    d = theme_dir()
    if not d.is_dir():
        return {}
    return {f.name: f.read_bytes() for f in sorted(d.iterdir())
            if f.is_file() and f.suffix.lower() in _THEME_EXT and re.fullmatch(r"[A-Za-z0-9._-]+", f.name)}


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
    ("fix", 1, "Fix"),
    ("anfragen", 2, "Fix + laufende Anfragen"),
    ("alle", 3, "Alles (inkl. unklare Bewerbungen)"),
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


AV_LABEL = {"yes": "zugesagt", "maybe": "mit Vorbehalt", "pending": "offen", "no": "kann nicht"}


def lineup_of(conn: sqlite3.Connection, g: dict) -> list[dict]:
    """Besetzung der aktiven Variante + Zusagen, NUR Rolle, Rufname (Spitzname) und Antwort – keine Gagen, keine Kontakte.

    Dazu Personen, die zusätzlich angefragt sind (Vertretungen, Technik) – außer sie haben abgesagt.
    """
    av = {r["musician_id"]: r["status"] for r in
          conn.execute("SELECT musician_id, status FROM availability WHERE gig_id = ?", (g["id"],))}
    rows, seen = [], set()
    if g["active_variant_id"]:
        for r in conn.execute(
                "SELECT li.role, li.musician_id, m.name, m.first_name FROM line_items li "
                "LEFT JOIN musicians m ON m.id = li.musician_id "
                "WHERE li.variant_id = ? AND li.kind = 'musician' ORDER BY li.sort_order, li.id",
                (g["active_variant_id"],)):
            if r["musician_id"] is None:
                rows.append({"role": r["role"], "name": "", "status": "unbesetzt", "extra": False})
                continue
            seen.add(r["musician_id"])
            rows.append({"role": r["role"], "name": r["name"], "status": av.get(r["musician_id"], ""), "extra": False})
    for r in conn.execute(
            "SELECT a.musician_id, a.status, m.name, m.first_name, m.role FROM availability a "
            "JOIN musicians m ON m.id = a.musician_id WHERE a.gig_id = ? AND a.status != 'no' ORDER BY m.name",
            (g["id"],)):
        if r["musician_id"] not in seen:
            rows.append({"role": r["role"], "name": r["name"], "status": r["status"], "extra": True})
    return rows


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
            "tech_company": g["tech_company"],
            "lineup": [] if cancelled else lineup_of(conn, g),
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
        if e["tech_company"]:
            desc.append(f"Technik: {e['tech_company']}")
        if e["lineup"]:
            desc.append("")
            desc.append("Besetzung (" + _crew_count(e["lineup"]) + "):")
            desc += [f"{x['role'] or '–'}: {x['name'] or 'offen'}{_av_suffix(x)}" for x in e["lineup"]]
        desc.append("")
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


def _card(e: dict, lang: str = "de") -> str:
    en = lang == "en"
    if e["date"]:
        d = date.fromisoformat(e["date"])
        mon = (_MON_EN if en else _MON)[d.month - 1][:3]
        wd = (_WD_EN if en else _WD)[d.weekday()]
        when = f'<div class="d"><b>{d.day}</b><span>{mon}</span><small>{wd}</small></div>'
    else:
        when = f'<div class="d open"><b>?</b><span>{_t(lang, "offen", "tbd")}</span></div>'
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
    if e["tech_company"]:
        note = f'<div class="tech">{_t(lang, "Technik", "Tech")}: {_esc(e["tech_company"])}</div>' + note
    if e["lineup"]:
        items = "".join(
            f'<li class="{_esc(x["status"] or "none")}"><span class="r">{_esc(_role(x["role"], lang) or "–")}</span>'
            f'<span class="n">{_esc(x["name"]) or "<i>" + _t(lang, "offen", "open") + "</i>"}'
            f'{" <small>" + _t(lang, "angefragt", "asked") + "</small>" if x["extra"] else ""}</span>'
            f'<span class="s" title="{_esc((AV_LABEL_EN if en else AV_LABEL).get(x["status"], ""))}">'
            f'{_AV_ICON.get(x["status"], "")}</span></li>'
            for x in e["lineup"])
        note += (f'<details class="crew"><summary>{_t(lang, "Besetzung", "Line-up")} · '
                 f'{_esc(_crew_count(e["lineup"], lang))}</summary><ul>{items}</ul></details>')
    return (f'<li class="g {e["status"]}" data-level="{e["level"]}">{when}<div class="b">'
            f'<div class="t"><span class="badge {e["status"]}">'
            f'{_esc(STATUS_EN[e["status"]] if en else e["status_label"])}</span>'
            f'<h3>{_esc(e["title"] if not (en and e["title"] == "Auftritt") else "Gig")}</h3></div>'
            f'<div class="w">{_esc(e["city"]) or _t(lang, "Ort offen", "Place tbd")}</div>{loc}{note}</div></li>')


_AV_ICON = {"yes": "✓", "maybe": "!", "pending": "?", "no": "✕", "unbesetzt": "", "": ""}

# Englische Fassung der Seite (en.html) – Kalender-Feeds bleiben deutsch.
_MON_EN = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
           "November", "December")
_WD_EN = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
STATUS_EN = {"fix": "Confirmed", "anfrage": "Request", "bewerbung": "Applied", "abgesagt": "Cancelled"}
AV_LABEL_EN = {"yes": "confirmed", "maybe": "tentative", "pending": "no answer yet", "no": "can't make it"}
FEEDS_EN = {"fix": "Confirmed", "anfragen": "Confirmed + open requests", "alle": "Everything (incl. long-shot applications)"}
ROLE_EN = {"gesang": "Vocals", "sänger": "Vocals", "sängerin": "Vocals", "gitarre": "Guitar", "trompete": "Trumpet",
           "posaune": "Trombone", "saxophon": "Sax", "schlagzeug": "Drums", "technik": "Tech", "licht": "Lights",
           "ton": "Sound", "tontechnik": "Sound", "keyboard": "Keys", "klavier": "Piano"}


def _t(lang: str, de: str, en: str) -> str:
    return en if lang == "en" else de


def _role(role: str, lang: str) -> str:
    return ROLE_EN.get(role.strip().lower(), role) if lang == "en" else role


def _stand(stand: str, lang: str) -> str:
    if lang != "en":
        return stand.replace(" Uhr", "")
    try:
        dt = datetime.strptime(stand, "%d.%m.%Y, %H:%M Uhr")
    except ValueError:
        return stand
    return f"{dt.day} {_MON_EN[dt.month - 1][:3]} {dt.year}, {dt:%H:%M}"


def _crew_count(lineup: list[dict], lang: str = "de") -> str:
    planned = [x for x in lineup if not x["extra"]]
    yes = sum(1 for x in planned if x["status"] == "yes")
    if not any(x["status"] for x in planned):
        return _t(lang, f"{len(planned)} Personen geplant", f"{len(planned)} planned")
    return _t(lang, f"{yes} von {len(planned)} zugesagt", f"{yes} of {len(planned)} confirmed")


def _av_suffix(x: dict) -> str:
    lbl = AV_LABEL.get(x["status"], "")
    return (f" ({lbl})" if lbl else "") + (" – zusätzlich angefragt" if x["extra"] else "")


def _group_by_month(entries: list[dict], lang: str = "de") -> str:
    out, cur = [], None
    for e in entries:
        d = date.fromisoformat(e["date"])
        key = (d.year, d.month)
        if key != cur:
            if cur is not None:
                out.append("</ul>")
            out.append(f'<h2 class="m">{(_MON_EN if lang == "en" else _MON)[d.month - 1]} {d.year}</h2><ul class="list">')
            cur = key
        out.append(_card(e, lang))
    if cur is not None:
        out.append("</ul>")
    return "".join(out)


_CSS = """
:root{--bg:#0b0b0b;--panel:#151515;--card:#fff;--ink:#1a1a1a;--mut:#6d6d6d;--line:#e6e3dc;
--acc:#b8933f;--acc-ink:#0b0b0b;--on-dark:#e9e6df;--on-dark-mut:#9b978e;--ab:#a33b3b}
*{box-sizing:border-box}
body{margin:0;font:300 16px/1.5 "Raleway",-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;
background:var(--bg);color:var(--on-dark)}
b,strong{font-weight:800}
main{max-width:720px;margin:0 auto;padding:0 16px 60px}
.top{display:flex;align-items:center;gap:12px;padding:12px 0 10px;margin-bottom:12px;border-bottom:1px solid rgba(184,147,63,.55)}
.top .logo{flex:0 0 auto;width:52px;height:52px;object-fit:contain}
.top .tt{min-width:0;flex:1}
.lang{flex:0 0 auto;align-self:flex-start;display:flex;border:1px solid rgba(184,147,63,.6);border-radius:20px;overflow:hidden}
.lang a{font-size:11px;font-weight:800;letter-spacing:.06em;padding:5px 9px;color:var(--acc);text-decoration:none}
.lang a[aria-current=true]{background:var(--acc);color:var(--acc-ink)}
.top h1{margin:0;font-size:19px;line-height:1.2;font-weight:800;letter-spacing:.1em;text-transform:uppercase;color:var(--acc)}
.top .sub{margin:2px 0 0;font-size:11px;letter-spacing:.06em;text-transform:uppercase;color:var(--on-dark-mut)}
details.fold{background:var(--panel);border:1px solid rgba(184,147,63,.35);border-radius:6px;margin:0 0 10px}
details.fold>summary{list-style:none;cursor:pointer;padding:12px 16px;font-weight:800;font-size:13px;letter-spacing:.08em;
text-transform:uppercase;color:var(--acc);display:flex;align-items:center;gap:10px}
details.fold>summary::-webkit-details-marker{display:none}
details.fold>summary::after{content:"";margin-left:auto;width:7px;height:7px;border-right:2px solid;border-bottom:2px solid;
transform:rotate(45deg) translateY(-2px);transition:transform .15s}
details.fold[open]>summary::after{transform:rotate(-135deg) translateY(-2px)}
.fold-body{padding:0 16px 14px;font-size:14px}
.fold-body p{margin:0 0 10px;color:var(--on-dark-mut);font-size:13px}
.fold-body h3{font-size:13px;letter-spacing:.06em;text-transform:uppercase;margin:12px 0 0;color:var(--on-dark)}
.fold-body ol{margin:6px 0 4px;padding-left:22px}.fold-body li{margin:3px 0}
.feed{display:flex;flex-wrap:wrap;align-items:center;gap:6px 8px;padding:10px 0;border-top:1px solid rgba(255,255,255,.08)}
.feed b{flex:1 1 180px;font-size:14px}
.btn,.feed a,.feed button{font:inherit;font-weight:800;font-size:12px;letter-spacing:.06em;text-transform:uppercase;
padding:8px 12px;border-radius:3px;border:1px solid var(--acc);background:transparent;color:var(--acc);text-decoration:none;cursor:pointer}
.btn.p,.feed a.p{background:var(--acc);color:var(--acc-ink)}
.filters{display:flex;gap:6px;flex-wrap:wrap;margin:18px 0 4px}
.filters button{font:inherit;font-weight:800;font-size:11px;letter-spacing:.04em;text-transform:uppercase;padding:7px 11px;text-align:left;
border-radius:20px;border:1px solid rgba(184,147,63,.6);background:transparent;color:var(--acc);cursor:pointer}
.filters button[aria-pressed=true]{background:var(--acc);color:var(--acc-ink)}
h2.m{display:flex;align-items:center;gap:12px;font-size:14px;font-weight:800;letter-spacing:.1em;text-transform:uppercase;
color:var(--acc);margin:26px 0 10px}
h2.m::after{content:"";flex:1;height:1px;background:var(--acc);opacity:.5}
ul.list{list-style:none;margin:0;padding:0;display:grid;gap:8px}
li.g{display:flex;gap:14px;background:var(--card);color:var(--ink);border-radius:4px;padding:12px 14px;border-left:4px solid transparent}
li.g.fix{border-left-color:var(--acc)}
li.g.abgesagt{opacity:.6}li.g.abgesagt h3{text-decoration:line-through}
.d{flex:0 0 46px;text-align:center;line-height:1.1}.d b{display:block;font-size:24px;color:var(--acc)}
.d span{display:block;font-size:11px;font-weight:800;letter-spacing:.06em;text-transform:uppercase;color:var(--ink)}
.d small{font-size:11px;color:var(--mut)}.d.open b{color:var(--mut)}
.b{min-width:0;flex:1}.t{display:flex;align-items:center;gap:8px;flex-wrap:wrap}
.t h3{font-size:16px;font-weight:800;margin:0}
.w{margin-top:2px}.loc{color:var(--mut);font-size:14px;margin-top:2px}.loc a{color:inherit}
.note{font-size:13px;color:var(--mut);margin-top:4px}
.tech{font-size:13px;color:var(--mut);margin-top:2px}
details.crew{margin-top:8px;border-top:1px solid var(--line);padding-top:6px}
details.crew>summary{cursor:pointer;font-size:12px;font-weight:800;letter-spacing:.05em;text-transform:uppercase;color:#8a6d27}
details.crew ul{list-style:none;margin:6px 0 0;padding:0;display:grid;gap:2px;font-size:14px}
details.crew li{display:flex;gap:8px;align-items:baseline}
details.crew .r{flex:0 0 92px;color:var(--mut);font-size:13px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
details.crew .n{flex:1}details.crew .n small{color:var(--mut);font-size:11px}
details.crew .s{flex:0 0 18px;text-align:center;font-weight:800}
details.crew li.yes .s{color:#2f7d44}details.crew li.maybe .s{color:#b07a12}details.crew li.pending .s{color:var(--mut)}
details.crew li.no{opacity:.6}details.crew li.no .s{color:var(--ab)}
.badge{font-size:10px;font-weight:800;text-transform:uppercase;letter-spacing:.08em;padding:3px 7px;border-radius:3px;border:1px solid}
.badge.fix{background:var(--acc);border-color:var(--acc);color:#fff}
.badge.anfrage{border-color:var(--acc);color:#8a6d27}
.badge.bewerbung{border-color:#b9b6ae;color:#77746c}
.badge.abgesagt{border-color:var(--ab);color:var(--ab)}
details.past{margin-top:28px}details.past>summary{cursor:pointer;color:var(--acc);font-weight:800;font-size:13px;
letter-spacing:.08em;text-transform:uppercase}
main>p.note{color:var(--on-dark-mut)}
.legend{font-size:13px;color:var(--on-dark-mut);margin-top:30px;border-top:1px solid rgba(184,147,63,.4);padding-top:12px}
.secret{margin:22px 0 0;text-align:center;font-weight:800;font-size:15px;line-height:1.4;color:#e05252}
.hide{display:none!important}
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
const L=document.body.dataset.lang||'de';
document.querySelectorAll('.lang a').forEach(a=>a.addEventListener('click',()=>{try{localStorage.setItem('termine-lang',a.dataset.lang)}catch(e){}}));
try{if(L==='de'&&localStorage.getItem('termine-lang')==='en')location.replace('en.html')}catch(e){}
document.querySelectorAll('[data-copy]').forEach(b=>b.addEventListener('click',async()=>{
try{await navigator.clipboard.writeText(b.dataset.copy);b.textContent=L==='en'?'Copied ✓':'Kopiert ✓'}catch(e){prompt(L==='en'?'Copy link:':'Adresse kopieren:',b.dataset.copy)}}));
const ua=navigator.userAgent,ios=/iPhone|iPad|iPod/.test(ua)||(/Macintosh/.test(ua)&&navigator.maxTouchPoints>1),andr=/Android/.test(ua);
const inst=document.querySelector('.install');
if(inst){const sec=inst.querySelector(ios?'[data-os=ios]':andr?'[data-os=android]':null);
if(sec){inst.querySelectorAll('[data-os]').forEach(x=>x.classList.toggle('hide',x!==sec));}
if(ios&&!/Safari/.test(ua)||/CriOS|FxiOS|EdgiOS/.test(ua)){inst.querySelector('[data-hint=safari]')?.classList.remove('hide')}}
let deferred;window.addEventListener('beforeinstallprompt',e=>{e.preventDefault();deferred=e;
const b=document.querySelector('#installBtn');if(b){b.classList.remove('hide');b.onclick=async()=>{deferred.prompt();await deferred.userChoice;b.classList.add('hide')}}});
if('serviceWorker' in navigator)navigator.serviceWorker.register('sw.js',{scope:'./'}).catch(()=>{});
"""


def page(entries: list[dict], base_url: str, stand: str, theme: dict[str, bytes] | None = None,
         lang: str = "de") -> str:
    theme = theme or {}
    en = lang == "en"
    upcoming = [e for e in entries if e["date"] and not e["past"]]
    undated = [e for e in entries if not e["date"]]
    past = sorted((e for e in entries if e["past"]), key=lambda e: e["date"], reverse=True)
    label = {f: (FEEDS_EN[f] if en else lbl) for f, _, lbl in FEEDS}
    feeds = []
    for f, _, _ in FEEDS:
        https = f"{base_url}/{f}.ics"
        webcal = "webcal://" + https.split("://", 1)[1]
        google = "https://calendar.google.com/calendar/r?cid=" + quote(webcal, safe="")
        feeds.append(f'<div class="feed"><b>{_esc(label[f])}</b>'
                     f'<a class="p" href="{_esc(webcal)}">{_t(lang, "Abonnieren", "Subscribe")}</a>'
                     f'<a href="{_esc(google)}" target="_blank" rel="noopener noreferrer">Google</a>'
                     f'<button type="button" data-copy="{_esc(https)}">{_t(lang, "Adresse kopieren", "Copy link")}</button></div>')
    title = _esc(PUBLIC_TITLE)
    logo = next((n for n in ("logo.svg", "logo.png", "logo.webp") if n in theme), None)
    logo_html = f'<img class="logo" src="theme/{logo}" alt="{title}">' if logo else ""
    switch = ('<nav class="lang" aria-label="Sprache / Language">'
              f'<a href="./" data-lang="de" {"" if en else "aria-current=true"}>DE</a>'
              f'<a href="en.html" data-lang="en" {"aria-current=true" if en else ""}>EN</a></nav>')
    body = [f'<header class="top">{logo_html}'
            f'<div class="tt"><h1>{title}</h1><p class="sub">{_t(lang, "Termine · Stand", "Gigs · updated")} '
            f'{_esc(_stand(stand, lang))}</p></div>{switch}</header>',
            f'<details class="fold"><summary>📅 {_t(lang, "In den eigenen Kalender", "Add to your calendar")}</summary>'
            '<div class="fold-body"><p>'
            + _t(lang, 'Einmal abonnieren – Änderungen, neue Termine und Absagen kommen dann von selbst. '
                       'Apple aktualisiert etwa stündlich, Google teils erst nach einigen Stunden. '
                       '„Fix + laufende Anfragen“ ist für die meisten die richtige Wahl.',
                 'Subscribe once – changes, new gigs and cancellations then show up by themselves. '
                 'Apple refreshes about hourly, Google sometimes only after a few hours. '
                 '“Confirmed + open requests” is the right choice for most of us. '
                 'Calendar entries are in German.')
            + f'</p>{"".join(feeds)}</div></details>',
            _install(lang),
            f'<div class="filters" role="group" aria-label="{_t(lang, "Anzeigen", "Show")}">'
            + "".join(f'<button type="button" data-max="{lvl}">{_esc(label[f])}</button>' for f, lvl, _ in FEEDS)
            + '</div>']
    body.append(_group_by_month(upcoming, lang) if upcoming else
                f'<p class="note">{_t(lang, "Gerade keine anstehenden Termine.", "No upcoming gigs right now.")}</p>')
    if undated:
        body.append(f'<h2 class="m">{_t(lang, "Noch ohne festes Datum", "No fixed date yet")}</h2><ul class="list">'
                    + "".join(_card(e, lang) for e in undated) + "</ul>")
    if past:
        body.append(f'<details class="past"><summary>{_t(lang, "Vergangene Termine", "Past gigs")} ({len(past)})</summary>'
                    f'{_group_by_month(past, lang)}</details>')
    body.append('<p class="legend">' + _t(
        lang,
        '<b>Fix</b> = gebucht · <b>Anfrage</b> = Veranstalter ist dran, noch nicht sicher · '
        '<b>Bewerbung</b> = wir haben uns beworben, eher unwahrscheinlich – gern vormerken, nicht blocken · '
        '<b>Abgesagt</b> = findet ohne uns statt.<br>Besetzung: ✓ zugesagt · ! mit Vorbehalt · ? noch offen · ✕ kann nicht.',
        '<b>Confirmed</b> = booked · <b>Request</b> = organiser is interested, not certain yet · '
        '<b>Applied</b> = we applied, rather unlikely – note it, but don’t block the date · '
        '<b>Cancelled</b> = happening without us.<br>Line-up: ✓ confirmed · ! tentative · ? no answer yet · ✕ can’t make it.')
        + '</p><p class="secret">' + _t(lang, 'Nur für die Band –<br>Link bitte nicht weitergeben.',
                                        'Band only –<br>please don’t share this link.') + '</p>')
    css_link = '<link rel="stylesheet" href="theme/theme.css">' if "theme.css" in theme else ""
    return (f"<!doctype html><html lang=\"{lang}\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
            "<meta name=\"robots\" content=\"noindex,nofollow\"><meta name=\"referrer\" content=\"no-referrer\">"
            "<link rel=\"manifest\" href=\"manifest.webmanifest\">"
            + ("<link rel=\"icon\" href=\"theme/favicon.png\">" if "favicon.png" in theme
               else f"<link rel=\"icon\" href=\"theme/{logo}\">" if logo else "<link rel=\"icon\" href=\"icon-192.png\">")
            + "<link rel=\"apple-touch-icon\" href=\"apple-touch-icon.png\">"
            "<meta name=\"theme-color\" content=\"#0b0b0b\"><meta name=\"apple-mobile-web-app-capable\" content=\"yes\">"
            "<meta name=\"apple-mobile-web-app-status-bar-style\" content=\"black\">"
            "<meta name=\"mobile-web-app-capable\" content=\"yes\">"
            f"<meta name=\"apple-mobile-web-app-title\" content=\"{_esc(_short_name())}\">"
            f"<title>{title} – {_t(lang, 'Termine', 'Gigs')}</title><style>{_CSS}</style>{css_link}</head>"
            f"<body data-lang=\"{lang}\"><main>"
            + "".join(body) + f"</main><script>{_JS}</script></body></html>\n")


def _install(lang: str) -> str:
    if lang != "en":
        return _INSTALL_DE
    return """<details class="fold install"><summary>📱 Install as an app</summary><div class="fold-body">
<p>The page then sits on your home screen like an app and shows the latest state even offline.
For gigs in your own calendar, still <b>subscribe</b> once above – ideally before, right in the browser.</p>
<div data-os="ios"><h3>iPhone / iPad</h3><ol>
<li>Open this page in <b>Safari</b>.</li>
<li>Tap <b>Share</b> at the bottom (iPad: top right) – the square with the arrow pointing up.</li>
<li>Scroll down, choose <b>“Add to Home Screen”</b>, then <b>“Add”</b>.</li></ol>
<p class="hide" data-hint="safari">You’re not in Safari right now: copy the link and open it in Safari. In Chrome on iPhone it also works via Share → “Add to Home Screen” (iOS 16.4+).</p></div>
<div data-os="android"><h3>Android</h3><ol>
<li>Open this page in <b>Chrome</b>.</li>
<li>Tap <b>⋮</b> at the top right.</li>
<li>Choose <b>“Install app”</b> or <b>“Add to Home screen”</b> and confirm.</li></ol>
<button type="button" class="btn p hide" id="installBtn">Install now</button></div>
</div></details>"""


_INSTALL_DE = """<details class="fold install"><summary>📱 Als App aufs Handy</summary><div class="fold-body">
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
<button type="button" class="btn p hide" id="installBtn">Jetzt installieren</button></div>
</div></details>"""


def _short_name() -> str:
    return f"{FEED_PREFIX} Termine" if FEED_PREFIX and len(FEED_PREFIX) <= 6 else "Termine"


def _manifest() -> str:
    return json.dumps({
        "name": f"{PUBLIC_TITLE} – Termine", "short_name": _short_name(), "lang": "de",
        "start_url": "./", "scope": "./", "display": "standalone",
        "background_color": "#0b0b0b", "theme_color": "#0b0b0b",
        "icons": [{"src": "icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
                  {"src": "icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"}],
    }, ensure_ascii=False, indent=1) + "\n"


def _service_worker(stamp: str) -> str:
    # Netz zuerst (immer aktueller Stand), Cache nur als Rückfall ohne Empfang. ICS-Abos gehen nie über den Cache.
    return f"""/* Termine – Service Worker ({stamp}) */
const C='termine-v{GENERATOR_VERSION}';
const SHELL=['./','en.html','manifest.webmanifest','icon-192.png','icon-512.png','apple-touch-icon.png'];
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
    theme = theme_files()
    files = {
        "robots.txt": "User-agent: *\nDisallow: /\n",
        # Marker: publish-public.sh löscht auf dem Webspace nur in Ordnern, die ihn tragen (oder leer sind)
        ".band-manager-mirror": "Von Band Manager erzeugt – Inhalt wird bei jedem Upload ersetzt.\n",
        "index.html": _ROOT_INDEX,
        ".htaccess": _ROOT_HTACCESS,
        f"{tok}/index.html": page(entries, base, stand, theme),
        f"{tok}/en.html": page(entries, base, stand, theme, lang="en"),
        f"{tok}/termine.json": json.dumps({"band": config.BAND_NAME, "stand": stand, "termine": [
            {k: e[k] for k in ("date", "date_note", "status", "title", "city", "location", "address", "tech_company",
                               "lineup")} for e in entries]},
            ensure_ascii=False, indent=1) + "\n",
    }
    for f, lvl, _ in FEEDS:
        files[f"{tok}/{f}.ics"] = ics(entries, f, lvl, f"{base}/")
    for name, data in theme.items():
        files[f"{tok}/theme/{name}"] = data
    files[f"{tok}/manifest.webmanifest"] = _manifest()
    files[f"{tok}/sw.js"] = _service_worker(stand)
    for icon in ("icon-192.png", "icon-512.png", "apple-touch-icon.png"):
        files[f"{tok}/{icon}"] = theme.get(icon) or (ASSETS / icon).read_bytes()  # Theme-Icons haben Vorrang
    return files, entries


def _content_hash(conn: sqlite3.Connection) -> str:
    entries = collect(conn)
    # „past“ mitnehmen: am Tag nach einem Gig wandert er auf der Seite nach „vergangen“ → neu erzeugen
    theme = {n: hashlib.sha256(b).hexdigest() for n, b in theme_files().items()}
    payload = json.dumps([GENERATOR_VERSION, token(), PUBLIC_URL, FEED_PREFIX, config.BAND_NAME, PUBLIC_TITLE, theme, entries],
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
    # Theme-Dateien, die es nicht mehr gibt, lokal entfernen (rsync --delete zieht nach)
    for f in site.glob("*/theme/*"):
        if f"{f.parent.parent.name}/theme/{f.name}" not in files:
            f.unlink()
    # Ordner alter Tokens entfernen (rsync --delete räumt sie dann auch auf dem Webspace weg)
    keep = {rel.split("/", 1)[0] for rel in files}
    for child in site.iterdir():
        if child.is_dir() and child.name not in keep:
            shutil.rmtree(child)
    for d in [site, *[c for c in site.rglob("*") if c.is_dir()]]:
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
