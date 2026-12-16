"""MCP-Server des Band Managers – wird unter `/mcp` in dieselbe FastAPI-App gehängt.
Direkt nutzbar (Bearer-Token) oder in einem Aggregator mit `namespace="gig"`
gemountet → Tools heißen dann nach außen `gig_*`.

Arbeitsteilung: der Server verwaltet Zahlen und Status. Erinnerungen an
Musiker verschickt das **Chat-Modell** über andere Konnektoren (Mail, WhatsApp …);
`reminder_targets` liefert dafür Empfänger + Textvorschlag, `log_reminder`
protokolliert, dass es passiert ist.
"""

from __future__ import annotations

import logging
from datetime import date

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_http_headers
from fastmcp.server.middleware import Middleware

from . import public_feed, service
from .config import API_TOKEN, BAND_NAME, SENDER_NAME
from .db import tx

logger = logging.getLogger("band-manager.mcp")


class BearerAuth(Middleware):
    """`Authorization: Bearer <BANDMANAGER_API_TOKEN>` – zweite Schranke vor dem
    Aggregator (der Port lauscht ohnehin nur auf 127.0.0.1)."""

    async def on_request(self, context, call_next):
        if API_TOKEN:
            header = get_http_headers(include={"authorization"}).get("authorization", "")
            if header.removeprefix("Bearer ").strip() != API_TOKEN:
                logger.warning("MCP-Request ohne gültigen BANDMANAGER_API_TOKEN abgewiesen")
                raise ToolError("Nicht autorisiert")
        return await call_next(context)


mcp = FastMCP(
    "Band Manager",
    instructions=(
        f"Gig-Budgets und Gagen-Auszahlung der Band {BAND_NAME}. Beträge sind immer NETTO in ganzen Euro. "
        "Jeder Posten hat drei Häkchen: info (Musiker über Gage informiert), invoice (Rechnung liegt vor), "
        "paid (überwiesen) – jeweils open/done/na. Gigs lassen sich per id oder Titel (+ Jahr) ansprechen. "
        "Musiker mit Flag „Hauptbesetzung“ sind die Standardbesetzung: create_gig(lineup='core') plant sie "
        "automatisch mit Rolle und Standardgage ein; list_musicians zeigt, wer dazugehört. "
        "Jeder Gig durchläuft drei Phasen: PLANUNG (Status bewerbung → anfrage → angebot; mit Kontakt, nächstem "
        "Schritt und Wiedervorlage – Überblick mit pipeline), DURCHFÜHRUNG (bestaetigt; Checkliste mit checklist, "
        "nach dem Gig Abrechnung) und ARCHIV (abgerechnet | abgesagt). Zu- und Absagen der Musiker pro Gig: "
        "set_availability / record_poll schreiben, availability zeigt, wer noch fehlt."
    ),
    middleware=[BearerAuth()],
)


def _svc(fn, *args, **kwargs):
    try:
        with tx() as conn:
            return fn(conn, *args, **kwargs)
    except (service.NotFound, service.Invalid) as exc:
        raise ToolError(str(exc)) from exc


def _eur(n: int) -> str:
    return f"{n:,} €".replace(",", ".")


def _flag(v: str) -> str:
    return {"done": "✓", "open": "·", "na": "–"}[v]


STATUS_LABEL = {"vorlage": "Vorlage", "bewerbung": "Bewerbung raus", "anfrage": "Anfrage – wir sind dran",
                "angebot": "Angebot raus", "bestaetigt": "bestätigt", "abgerechnet": "abgerechnet", "abgesagt": "abgesagt"}
PHASE_LABEL = {"planung": "Planung", "durchfuehrung": "Durchführung", "archiv": "Archiv", "vorlage": "Vorlage"}
AV_ICON = {"yes": "✅", "maybe": "⚠️", "pending": "⏳", "no": "❌"}
AV_LABEL = {"yes": "zugesagt", "maybe": "mit Vorbehalt", "pending": "schwebend", "no": "kann nicht"}
_AV_WORDS = {
    "yes": ("yes", "ja", "zugesagt", "zusage", "kann", "dabei", "✅", "ok"),
    "maybe": ("maybe", "vorbehalt", "mit vorbehalt", "vielleicht", "unsicher", "⚠️", "⚠"),
    "pending": ("pending", "schwebend", "offen", "keine antwort", "angefragt", "⏳", "?"),
    "no": ("no", "nein", "kann nicht", "kann_nicht", "abgesagt", "absage", "❌"),
}


def _av_status(v: str) -> str:
    q = v.strip().lower()
    for k, words in _AV_WORDS.items():
        if q in words:
            return k
    raise ToolError(f"Status {v!r} unbekannt – zugesagt | vorbehalt | schwebend | kann_nicht")


def _d(iso: str | None) -> str:
    return date.fromisoformat(iso).strftime("%d.%m.%Y") if iso else ""


def _when(g: dict) -> str:
    return _d(g["date"]) or (g.get("date_note") or "Termin offen")


def _av_short(s: dict) -> str:
    if not s["planned"] and not s["extra"]:
        return "Besetzung noch nicht angefragt"
    out = f"Besetzung {s['yes']}/{s['planned']} ✅"
    out += "".join(f" · {s[k]} {AV_ICON[k]}" for k in ("maybe", "pending", "no") if s[k])
    out += f" · {s['open_slots']} Platz unbesetzt" if s.get("open_slots") else ""
    return out + (f" · +{s['extra']} angefragt" if s["extra"] else "")


def _gig_line(g: dict) -> str:
    t = g["totals"]
    st = STATUS_LABEL.get(g["status"], g["status"])
    base = f"[{g['id']}] {_when(g)} {g['title']} ({st})"
    if g["phase"] == "planung":
        parts = [f"Gage {_eur(t['fee'])}" if t["fee"] else "", _av_short(g["availability_summary"])]
        if g["next_step"]:
            parts.append(f"Nächster Schritt: {g['next_step']}")
        if g["follow_up"]:
            due = g["follow_up"] <= date.today().isoformat()
            parts.append(("⏰ FÄLLIG " if due else "Wiedervorlage ") + _d(g["follow_up"]))
        return base + "".join(f" · {p}" for p in parts if p)
    if g["phase"] == "durchfuehrung":
        ts = g["tasks_summary"]
        if g["stage"] == "vorbereitung":
            extra = f"{_av_short(g['availability_summary'])} · Checkliste {ts['vorbereitung']['done']}/{ts['vorbereitung']['total']}"
        else:
            extra = (f"ABRECHNUNG · bezahlt {t['paid_done']}/{t['items']} · Checkliste Abrechnung "
                     f"{ts['abrechnung']['done']}/{ts['abrechnung']['total']}")
        return f"{base} · Gage {_eur(t['fee'])} · Rest {_eur(t['rest'])} · {extra}"
    if g["status"] == "abgesagt":
        reason = f" · Grund: {g['cancel_reason']}" if g["cancel_reason"] else ""
        wv = f" · Wiedervorlage {_d(g['follow_up'])}" if g["follow_up"] else ""
        return f"{base}{reason}{wv}"
    prog = "" if g["status"] == "vorlage" else f" · bezahlt {t['paid_done']}/{t['items']}"
    return f"{base} · Gage {_eur(t['fee'])} · Rest {_eur(t['rest'])}{prog}"


_FIELD_LABELS = (("date_note", "Termin"), ("organizer", "Veranstalter"), ("contact_name", "Kontakt"),
                 ("contact_email", "Mail"), ("contact_phone", "Telefon"), ("source", "Herkunft"),
                 ("set_time", "Spielzeit"), ("load_in", "Aufbau"), ("tech", "Technik"),
                 ("next_step", "Nächster Schritt"), ("follow_up", "Wiedervorlage"),
                 ("cancel_reason", "Absagegrund"), ("doc_url", "Dossier"))


def _availability_block(g: dict) -> list[str]:
    rows = g["availability"]
    if not rows:
        return ["Zu-/Absagen: noch niemand eingeplant oder angefragt."]
    out = [f"**Zu-/Absagen** – {_av_short(g['availability_summary'])}"]
    for r in rows:
        extra = "" if r["planned"] else " (angefragt, nicht eingeplant)"
        when = f" · {r['updated_at'][:10]}" if r["updated_at"] else ""
        note = f" – {r['note']}" if r["note"] else ""
        out.append(f"- {AV_ICON[r['status']]} {r['name']} ({r['role'] or '?'}){extra}: {AV_LABEL[r['status']]}{when}{note}")
    return out


def _tasks_block(g: dict) -> list[str]:
    if not g["tasks"]:
        return []
    out = ["**Checkliste**"]
    for ph, label in (("vorbereitung", "Vorbereitung"), ("abrechnung", "Abrechnung")):
        ts = [t for t in g["tasks"] if t["phase"] == ph]
        if ts:
            out.append(f"{label}: " + " · ".join(f"{'☑' if t['done'] else '☐'} {t['label']}" for t in ts))
    return out


def _gig_detail(g: dict) -> str:
    active = next(v for v in g["variants"] if v["id"] == g["active_variant_id"])
    t = active["totals"]
    head = f"**{g['title']}** (id {g['id']}) — {PHASE_LABEL[g['phase']]} · {STATUS_LABEL.get(g['status'], g['status'])}"
    head += f" · {_d(g['date']) or 'ohne Datum'}" + (f" · {g['venue']}" if g["venue"] else "")
    lines = [head]
    for k, label in _FIELD_LABELS:
        if g.get(k):
            lines.append(f"{label}: {_d(g[k]) if k == 'follow_up' else g[k]}")
    pub = [x for x in (g.get("public_title"), g.get("city"), g.get("location"), g.get("address"),
                       f"Technik: {g['tech_company']}" if g.get("tech_company") else "") if x]
    if g["status"] != "vorlage":
        lines.append("Für Musiker: " + ("NICHT veröffentlicht" if not g.get("published", 1) else
                                         (" · ".join(pub) if pub else "veröffentlicht, aber ohne Beschreibung/Ort")))
    lines += ["", *_availability_block(g)]
    if g["tasks"]:
        lines += ["", *_tasks_block(g)]
    lines += [
        "",
        f"Variante „{active['name']}“: Gage {_eur(t['fee'])} · Musiker {_eur(t['musicians'])} · Kosten {_eur(t['costs'])} · **Rest {_eur(t['rest'])}**",
        f"Status: informiert {t['info_done']}/{t['items']} · Rechnung {t['invoice_done']}/{t['items']} · bezahlt {t['paid_done']}/{t['items']}",
        "",
        "| # | Rolle | Wer | Betrag | Info | Rechn. | Bezahlt | Notiz |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for it in active["items"]:
        who = it["musician_name"] or it["label"] or ("—" if it["kind"] == "musician" else "")
        lines.append(f"| {it['id']} | {it['role']} | {who} | {_eur(it['amount'])} | {_flag(it['info'])} | {_flag(it['invoice'])} | {_flag(it['paid'])} | {it['note']} |")
    if len(g["variants"]) > 1:
        others = ", ".join(f"„{v['name']}“ {_eur(v['fee'])} (id {v['id']})" for v in g["variants"] if v["id"] != active["id"])
        lines += ["", f"Weitere Varianten: {others}"]
    if g["notes"]:
        lines += ["", f"Notizen: {g['notes']}"]
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# Lesen
# --------------------------------------------------------------------------- #


@mcp.tool
def list_gigs(year: int | None = None, status: str = "", phase: str = "") -> str:
    """Alle Gigs im Überblick (neueste zuerst) mit Gage, Rest und Auszahlungsstand bzw. Planungsstand.

    Args:
        year: Nur dieses Jahr.
        status: Nur dieser Status – bewerbung | anfrage | angebot | bestaetigt | abgerechnet | abgesagt | vorlage. Leer = alle.
        phase: Nur diese Phase – planung | durchfuehrung | archiv | vorlage. Leer = alle.
    """
    rows = _svc(service.list_gigs, year=year, status=status or None, phase=phase or None)
    if not rows:
        return "Keine Gigs gefunden."
    return "\n".join(_gig_line(g) for g in rows)


@mcp.tool
def get_gig(gig: str) -> str:
    """Ein Gig im Detail: Budget, jede Zeile mit Betrag und den drei Häkchen (Info / Rechnung / Bezahlt).

    Args:
        gig: Gig-id oder Titel, optional mit Jahr – z. B. "12", "Hochzeit Miller", "Sommerfest 2025".
    """
    return _gig_detail(_svc(service.find_gig, gig))


@mcp.tool
def open_payments(gig: str = "") -> str:
    """Wem muss noch Geld überwiesen werden? Alle offenen Auszahlungen (paid=open) über bestätigte/abgerechnete Gigs.

    Args:
        gig: Optional auf einen Gig einschränken (id oder Titel).
    """
    gig_id = _svc(service.find_gig, gig)["id"] if gig.strip() else None
    rows = _svc(service.open_payments, gig_id=gig_id)
    if not rows:
        return "Alles ausgezahlt – keine offenen Überweisungen."
    total = sum(r["amount"] for r in rows)
    lines = [f"**{len(rows)} offene Auszahlungen, zusammen {_eur(total)}**", ""]
    for r in rows:
        state = "Rechnung liegt vor" if r["invoice"] == "done" else ("Rechnung fehlt noch" if r["invoice"] == "open" else "ohne Rechnung")
        lines.append(f"- {r['who']} ({r['role']}) · {_eur(r['amount'])} · {r['gig_title']} {r['gig_date'] or ''} · {state} · Posten-id {r['item_id']}")
    return "\n".join(lines)


@mcp.tool
def list_musicians(include_inactive: bool = False) -> str:
    """Musiker & Crew mit Rolle, Standardgage, Kontaktdaten und Anzahl gespielter Gigs.

    Args:
        include_inactive: Auch deaktivierte Personen zeigen.
    """
    rows = _svc(service.list_musicians, include_inactive=include_inactive)
    if not rows:
        return "Noch keine Musiker angelegt."
    out = []
    for m in rows:
        contact = " · ".join(x for x in (m["email"], m["phone"]) if x)
        full = " ".join(x for x in (m["first_name"], m["last_name"]) if x)
        out.append(f"[{m['id']}] {m['name']}" + (f" ({full})" if full else "")
                   + f" — {m['role'] or '?'} · Standard {_eur(m['default_fee'])} · {m['gig_count']} Gigs"
                   + (" · ★ Hauptbesetzung" if m["is_core"] else "")
                   + (" · DAS BIN ICH (Bandleitung, keine Häkchen)" if m["is_self"] else "")
                   + (f" · {contact}" if contact else "") + ("" if m["active"] else " · INAKTIV"))
    core = [m for m in rows if m["is_core"] and m["active"]]
    if core:
        out += ["", f"Hauptbesetzung: {len(core)} Personen, Standardgagen zusammen {_eur(sum(m['default_fee'] for m in core))} "
                    f"– create_gig(..., lineup='core') plant genau diese ein."]
    return "\n".join(out)


@mcp.tool
def stats() -> str:
    """Auswertung: Gesamtgage, Gigs, Bandkassen-Rest und offene Posten pro Jahr."""
    s = _svc(service.stats)
    if not s["years"]:
        return "Noch keine gespielten Gigs."
    lines = ["| Jahr | Gigs | Gage gesamt | Mein Anteil | Rest (Bandkasse) | offene Posten |", "|---|---|---|---|---|---|"]
    for y in s["years"]:
        lines.append(f"| {y['year']} | {y['gigs']} | {_eur(y['fee_total'])} | {_eur(y['self_total'])} | {_eur(y['rest_total'])} | {y['open_items']} |")
    if s["self_musician_id"] is None:
        lines.append("(„Mein Anteil“ ist leer, weil noch niemand als „das bin ich“ markiert ist – upsert_musician(name, is_self=true).)")
    lines.append("")
    lines.append(f"Offene Auszahlungen insgesamt: {len(s['open_payments'])} (Details: open_payments).")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# Schreiben
# --------------------------------------------------------------------------- #


@mcp.tool
def create_gig(title: str, fee: int = 0, date_iso: str = "", venue: str = "", status: str = "anfrage",
               template: str = "", lineup: str = "core", notes: str = "", date_note: str = "",
               contact_name: str = "", contact_email: str = "", contact_phone: str = "", organizer: str = "",
               source: str = "", next_step: str = "", follow_up_iso: str = "", doc_url: str = "",
               public_title: str = "", city: str = "", location: str = "", address: str = "",
               published: bool = True) -> str:
    """Neuen Gig anlegen – auch schon eine Bewerbung oder Anfrage (Planungsphase). Ohne weitere Angabe wird die
    **Hauptbesetzung** eingeplant (alle Musiker mit Flag „Hauptbesetzung", je mit Rolle und Standardgage) – ihre
    Zusagen stehen dann auf „schwebend". Alternativ aus einer Vorlage / einem früheren Gig.

    Args:
        title: Name des Gigs, z. B. "Weinfest Hillside".
        fee: Gage netto in Euro (was der Veranstalter zahlt bzw. was wir anbieten). 0 = noch offen.
        date_iso: Datum yyyy-mm-dd, leer wenn noch unbekannt.
        venue: Ort/Art, z. B. "Stadtfest", "Hochzeit".
        status: bewerbung (wir haben uns beworben) | anfrage (Default: Veranstalter fragt, wir sind dran) |
            angebot (Angebot raus) | bestaetigt (fest gebucht → Durchführung mit Checkliste) | vorlage.
        template: Vorlage per id oder Titel, z. B. "Kleine Besetzung" – oder ein früherer Gig ("Sommerfest 2025"),
            dessen Besetzung übernommen werden soll. Hat Vorrang vor lineup.
        lineup: "core" (Default) = Hauptbesetzung einplanen · "" = ohne Posten (z. B. Bewerbung ohne Termin).
        notes: Freitext.
        date_note: Unscharfer Termin, z. B. "Fest 26.–30.05., Tag offen".
        contact_name: Ansprechpartner beim Veranstalter.
        contact_email: Dessen Mail.
        contact_phone: Dessen Telefon.
        organizer: Veranstalter / Vertragspartner mit Adresse.
        source: Woher kommt der Gig – "Bewerbung", "Anfrage per Mail", "Empfehlung über Ben" …
        next_step: Was als Nächstes zu tun ist, z. B. "Angebot schicken".
        follow_up_iso: Wiedervorlage yyyy-mm-dd (dann taucht der Gig in pipeline als fällig auf).
        doc_url: Link zum ausführlichen Dossier (z. B. Notizbuch-Seite).
        public_title: Für Musiker sichtbar – Art/Beschreibung ("Stadtfest", "Hochzeit") – nie Kundennamen.
        city: Für Musiker sichtbar – Ort.
        location: Für Musiker sichtbar – Location.
        address: Für Musiker sichtbar – Adresse.
        published: false = nicht auf der Termin-Seite der Musiker zeigen.
    """
    template_id = _svc(service.find_gig, template)["id"] if template.strip() else None
    hint = ""
    if not template_id and lineup == "core" and not _svc(service.core_lineup):
        lineup, hint = "", "\n\nHinweis: Noch niemand als Hauptbesetzung markiert – Gig ohne Posten angelegt. " \
                           "Mit upsert_musician(name, is_core=true) markieren, dann plant create_gig automatisch."
    g = _svc(service.create_gig, {"title": title, "fee": fee, "date": date_iso or None, "venue": venue,
                                  "status": status, "notes": notes, "template_gig_id": template_id,
                                  "lineup": "" if template_id else lineup, "date_note": date_note,
                                  "contact_name": contact_name, "contact_email": contact_email,
                                  "contact_phone": contact_phone, "organizer": organizer, "source": source,
                                  "next_step": next_step, "follow_up": follow_up_iso or None, "doc_url": doc_url,
                                  "public_title": public_title, "city": city, "location": location,
                                  "address": address, "published": published})
    return "Gig angelegt.\n\n" + _gig_detail(g) + hint


@mcp.tool
def update_gig(gig: str, title: str = "", date_iso: str = "", venue: str = "", status: str = "",
               fee: int | None = None, notes: str = "", date_note: str = "", contact_name: str = "",
               contact_email: str = "", contact_phone: str = "", organizer: str = "", source: str = "",
               next_step: str = "", follow_up_iso: str = "", doc_url: str = "", cancel_reason: str = "",
               set_time: str = "", load_in: str = "", tech: str = "", public_title: str = "", city: str = "",
               location: str = "", address: str = "", tech_company: str = "", published: bool | None = None) -> str:
    """Gig-Daten ändern: Kopf (Titel, Datum, Ort, Status, Gage der aktiven Variante), Planungsstand (Kontakt,
    nächster Schritt, Wiedervorlage) und Rahmen vor Ort (Spielzeit, Aufbau, Technik).
    Leere Felder bleiben unverändert; "-" löscht ein Textfeld bzw. das Datum.

    Status-Wechsel = Phasen-Wechsel: bestaetigt legt die Standard-Checkliste an; abgesagt → Archiv
    (cancel_reason angeben, ggf. follow_up_iso für einen neuen Anlauf im nächsten Jahr).

    Args:
        gig: Gig-id oder Titel (+ Jahr).
        title: Neuer Titel.
        date_iso: Neues Datum yyyy-mm-dd.
        venue: Neuer Ort.
        status: bewerbung | anfrage | angebot | bestaetigt | abgerechnet | abgesagt | vorlage.
        fee: Neue Gage netto (aktive Variante).
        notes: Notizen (ersetzt den bisherigen Text).
        date_note: Unscharfer Termin, z. B. "Fest 26.–30.05., Tag offen".
        contact_name: Ansprechpartner.
        contact_email: Mail des Ansprechpartners.
        contact_phone: Telefon des Ansprechpartners.
        organizer: Veranstalter / Vertragspartner mit Adresse.
        source: Woher kommt der Gig.
        next_step: Was als Nächstes zu tun ist.
        follow_up_iso: Wiedervorlage yyyy-mm-dd.
        doc_url: Link zum Dossier.
        cancel_reason: Warum abgesagt (bei status=abgesagt).
        set_time: Spielzeit, z. B. "19:00–23:00".
        load_in: Aufbau/Soundcheck, z. B. "Aufbau ab 17:00, Soundcheck 15 min".
        tech: Wer stellt PA/Licht/Bühne/FOH.
        public_title: Für Musiker sichtbar – Art/Beschreibung, z. B. "Pfingstweinfest", "Hochzeit", "Firmenfeier".
            Nie Kundennamen; der interne Titel wird nie veröffentlicht.
        city: Für Musiker sichtbar – Ort, z. B. "Bamberg".
        location: Für Musiker sichtbar – Location, z. B. "Weingut am Berg".
        address: Für Musiker sichtbar – Adresse der Location (Straße, PLZ Ort).
        tech_company: Für Musiker sichtbar – Technik-Firma/Verleih, z. B. "Showtechnik Example". Ohne Preise.
        published: false = Gig nicht auf der Termin-Seite/im Kalender-Abo der Musiker zeigen (Default: true).
    """
    g = _svc(service.find_gig, gig)
    fields = {"title": title, "date": date_iso, "venue": venue, "status": status, "notes": notes,
              "date_note": date_note, "contact_name": contact_name, "contact_email": contact_email,
              "contact_phone": contact_phone, "organizer": organizer, "source": source, "next_step": next_step,
              "follow_up": follow_up_iso, "doc_url": doc_url, "cancel_reason": cancel_reason,
              "set_time": set_time, "load_in": load_in, "tech": tech, "public_title": public_title, "city": city,
              "location": location, "address": address, "tech_company": tech_company}
    patch = {k: (None if k in ("date", "follow_up") else "") if v.strip() == "-" else v
             for k, v in fields.items() if v and not (k in ("title", "status") and v.strip() == "-")}
    if published is not None:
        patch["published"] = bool(published)
    if patch:
        g = _svc(service.update_gig, g["id"], patch)
    if fee is not None:
        _svc(service.update_variant, g["active_variant_id"], {"fee": fee})
        g = _svc(service.get_gig, g["id"])
    return _gig_detail(g)


@mcp.tool
def set_line(gig: str, role: str, amount: int | None = None, musician: str = "", kind: str = "musician",
             note: str = "") -> str:
    """Einen Posten der aktiven Variante setzen: existiert die Rolle schon, wird sie aktualisiert, sonst neu angelegt.
    So lässt sich eine Planung Zeile für Zeile aufbauen ("Bass Ben 190", "PA 700 als Kosten").

    Args:
        gig: Gig-id oder Titel (+ Jahr).
        role: Rolle bzw. Kostenposten, z. B. "Bass", "Sängerin", "FOH", "PA", "Licht".
        amount: Betrag netto in Euro. None = unverändert (bei neuem Posten: Standardgage des Musikers, sonst 0).
        musician: Name der Person (muss unter list_musicians existieren). Leer = unverändert / unbesetzt.
        kind: musician (Default) oder cost für Nebenkosten.
        note: Notiz zur Zeile.
    """
    g = _svc(service.find_gig, gig)
    active = next(v for v in g["variants"] if v["id"] == g["active_variant_id"])
    m = _svc(service.find_musician, musician) if musician.strip() else None
    if musician.strip() and m is None:
        raise ToolError(f"Musiker {musician!r} nicht gefunden – erst mit upsert_musician anlegen.")
    existing = next((it for it in active["items"] if it["role"].lower() == role.strip().lower()), None)
    patch: dict = {}
    if amount is not None:
        patch["amount"] = amount
    if m is not None:
        patch["musician_id"] = m["id"]
    if note:
        patch["note"] = note
    if existing:
        item = _svc(service.update_item, existing["id"], patch)
        verb = "aktualisiert"
    else:
        patch.setdefault("amount", m["default_fee"] if m else 0)
        patch.update({"kind": kind, "role": role.strip()})
        if kind == "cost" and m is None and musician:
            patch["label"] = musician
        item = _svc(service.create_item, active["id"], patch)
        verb = "angelegt"
    g = _svc(service.get_gig, g["id"])
    t = next(v for v in g["variants"] if v["id"] == g["active_variant_id"])["totals"]
    who = item["musician_name"] or item["label"] or "unbesetzt"
    return f"Posten {verb}: {item['role']} · {who} · {_eur(item['amount'])} (id {item['id']}). Rest jetzt {_eur(t['rest'])}."


@mcp.tool
def remove_line(gig: str, role: str) -> str:
    """Einen Posten aus der aktiven Variante entfernen.

    Args:
        gig: Gig-id oder Titel (+ Jahr).
        role: Rolle/Posten, der entfernt werden soll.
    """
    g = _svc(service.find_gig, gig)
    active = next(v for v in g["variants"] if v["id"] == g["active_variant_id"])
    existing = next((it for it in active["items"] if it["role"].lower() == role.strip().lower()), None)
    if not existing:
        raise ToolError(f"Kein Posten {role!r} in {g['title']}.")
    _svc(service.delete_item, existing["id"])
    return f"Posten {existing['role']} entfernt."


@mcp.tool
def mark(gig: str, who: str, info: str = "", invoice: str = "", paid: str = "") -> str:
    """Häkchen an einem Posten setzen: Musiker informiert, Rechnung erhalten, Geld überwiesen.

    Args:
        gig: Gig-id oder Titel (+ Jahr).
        who: Musikername ODER Rolle ODER Posten-id – z. B. "Ben", "Bass", "41". "alle" = jeder zählbare Posten.
        info: open | done | na – Musiker über die Gage informiert?
        invoice: open | done | na – Rechnung liegt vor?
        paid: open | done | na – überwiesen?
    """
    g = _svc(service.find_gig, gig)
    active = next(v for v in g["variants"] if v["id"] == g["active_variant_id"])
    patch = {k: v for k, v in {"info": info, "invoice": invoice, "paid": paid}.items() if v}
    if not patch:
        raise ToolError("Mindestens eines von info/invoice/paid angeben.")
    q = who.strip().lower()
    if q == "alle":
        targets = [it for it in active["items"] if it["amount"] > 0 and it["paid"] != "na"]
    elif q.isdigit():
        targets = [it for it in active["items"] if it["id"] == int(q)]
    else:
        targets = [it for it in active["items"] if (it["musician_name"] or "").lower() == q or it["role"].lower() == q
                   or it["label"].lower() == q]
        if not targets:
            targets = [it for it in active["items"] if q in (it["musician_name"] or "").lower() or q in it["role"].lower()]
    if not targets:
        raise ToolError(f"Kein Posten passt zu {who!r} in {g['title']}.")
    for it in targets:
        _svc(service.update_item, it["id"], patch)
        _svc(service.log_event, g["id"], it["id"], "status",
             f"{it['musician_name'] or it['role']}: " + ", ".join(f"{k}={v}" for k, v in patch.items()))
    names = ", ".join(it["musician_name"] or it["label"] or it["role"] for it in targets)
    return f"Gesetzt für {names}: " + ", ".join(f"{k}={v}" for k, v in patch.items()) + "\n\n" + _gig_detail(_svc(service.get_gig, g["id"]))


@mcp.tool
def upsert_musician(name: str, role: str = "", default_fee: int | None = None, email: str = "", phone: str = "",
                    iban: str = "", notes: str = "", is_self: bool | None = None, is_core: bool | None = None,
                    full_name: str = "", first_name: str = "", last_name: str = "") -> str:
    """Musiker anlegen oder Stammdaten ergänzen (voller Name, Rolle, Standardgage, E-Mail, Telefon, IBAN). Leere Felder bleiben unverändert.

    Args:
        name: Spitzname/Rufname, wie er in den Gigs steht und überall angezeigt wird, z. B. "Ben".
        full_name: Voller Name am Stück, z. B. "Ben Example" – wird in Vor- und Nachname zerlegt
            (Namenszusätze wie "von" gehören zum Nachnamen, Titel zum Vornamen). Bequemer als
            first_name/last_name einzeln; diese haben Vorrang, falls beides übergeben wird.
        first_name: Vorname (für Abrechnung/Rechnungen), falls getrennt vom Nachnamen gesetzt.
        last_name: Nachname (für Abrechnung/Rechnungen), falls getrennt vom Vornamen gesetzt.
        role: Instrument/Funktion, z. B. "Bass", "Gesang", "FOH".
        default_fee: Übliche Gage netto – wird bei neuen Posten vorgeschlagen.
        email: E-Mail für Erinnerungen.
        phone: Telefon/WhatsApp (international, z. B. +49151…).
        iban: Für die spätere Überweisungs-Automatik.
        notes: Freitext.
        is_self: true = diese Person ist die Bandleitung selbst: ihre Posten haben keine Häkchen
            (kein Informieren, keine Rechnung, keine Überweisung) und zählen als „Mein Anteil" in stats.
        is_core: true = gehört zur Hauptbesetzung (wird bei create_gig(lineup='core') automatisch eingeplant);
            false = Aushilfe/Gast.
    """
    patch = {k: v for k, v in {"role": role, "email": email, "phone": phone, "iban": iban, "notes": notes,
                               "full_name": full_name, "first_name": first_name, "last_name": last_name}.items() if v}
    if default_fee is not None:
        patch["default_fee"] = default_fee
    if is_self is not None:
        patch["is_self"] = is_self
    if is_core is not None:
        patch["is_core"] = is_core
    m = _svc(service.find_musician, name)
    if m:
        patch["active"] = True  # ein früher deaktivierter Musiker wird durch Upsert wieder aktiv
        m = _svc(service.update_musician, m["id"], patch)
        return f"Aktualisiert: [{m['id']}] {m['name']} — {m['role']} · Standard {_eur(m['default_fee'])}"
    m = _svc(service.create_musician, {"name": name, **patch})
    return f"Angelegt: [{m['id']}] {m['name']} — {m['role']} · Standard {_eur(m['default_fee'])}"


# --------------------------------------------------------------------------- #
# Erinnerungen (Versand macht das Chat-Modell über Mail/WhatsApp-Konnektoren)
# --------------------------------------------------------------------------- #


@mcp.tool
def reminder_targets(gig: str, what: str = "invoice") -> str:
    """Wer muss für einen Gig noch erinnert werden – mit Kontaktdaten und Textvorschlag.
    Den Versand übernimmst DU über den passenden Konnektor (Mail, WhatsApp); danach `log_reminder` aufrufen.

    Args:
        gig: Gig-id oder Titel (+ Jahr).
        what: invoice = Rechnung fehlt noch (Default) · info = noch nicht über Gage informiert ·
            availability = hat noch nicht zu- oder abgesagt (schwebend).
    """
    if what not in ("invoice", "info", "availability"):
        raise ToolError("what muss invoice, info oder availability sein")
    g = _svc(service.find_gig, gig)
    if what == "availability":
        return _availability_targets(g)
    active = next(v for v in g["variants"] if v["id"] == g["active_variant_id"])
    targets = [it for it in active["items"] if it["kind"] == "musician" and it["amount"] > 0 and it[what] == "open" and it["musician_id"]]
    if not targets:
        return f"Niemand zu erinnern – bei {g['title']} ist {what} überall erledigt oder entfällt."
    musicians = {m["id"]: m for m in _svc(service.list_musicians, include_inactive=True)}
    when = g["date"] and date.fromisoformat(g["date"]).strftime("%d.%m.%Y") or "—"
    sign = f" {SENDER_NAME}" if SENDER_NAME else ""
    out = [f"**{g['title']}** ({when}) – {len(targets)} Personen, {what}:", ""]
    for it in targets:
        m = musicians[it["musician_id"]]
        contact = " · ".join(f"{k}: {v}" for k, v in (("Mail", m["email"]), ("Tel", m["phone"])) if v) or "KEINE Kontaktdaten hinterlegt"
        if what == "invoice":
            text = (f"Hi {m['name']}, für {g['title']} am {when} fehlt mir noch deine Rechnung über {_eur(it['amount'])} netto "
                    f"({it['role']}). Schickst du sie mir, dann überweise ich direkt. Danke!{sign}")
        else:
            text = (f"Hi {m['name']}, kurz zur Info für {g['title']} am {when}: deine Gage ist {_eur(it['amount'])} netto "
                    f"({it['role']}). Rechnung bitte nach dem Gig an mich. Danke!{sign}")
        out.append(f"- **{m['name']}** ({it['role']}, {_eur(it['amount'])}) · {contact} · Posten-id {it['id']}\n  Vorschlag: „{text}“")
    return "\n".join(out)


def _availability_targets(g: dict) -> str:
    rows = [r for r in g["availability"] if r["status"] == "pending" and not r["is_self"]]
    if not rows:
        return f"Niemand offen – bei {g['title']} haben alle geantwortet."
    sign = f" {SENDER_NAME}" if SENDER_NAME else ""
    when = _when(g)
    out = [f"**{g['title']}** ({when}) – {len(rows)} Personen ohne Rückmeldung:", ""]
    for r in rows:
        contact = " · ".join(f"{k}: {v}" for k, v in (("Mail", r["email"]), ("Tel", r["phone"])) if v) or "KEINE Kontaktdaten hinterlegt"
        text = (f"Hi {r['name']}, kannst du am {when} bei {g['title']} ({r['role'] or 'dabei sein'})? "
                f"Gib mir bitte kurz Bescheid – ja, nein oder mit Vorbehalt. Danke!{sign}")
        out.append(f"- **{r['name']}** ({r['role'] or '?'}) · {contact}\n  Vorschlag: „{text}“")
    out += ["", "Nach dem Versand log_reminder(gig, who, channel) aufrufen; Antworten mit set_availability eintragen."]
    return "\n".join(out)


@mcp.tool
def log_reminder(gig: str, who: str, channel: str, mark_informed: bool = False) -> str:
    """Protokolliert, dass eine Erinnerung verschickt wurde (nach dem Versand über einen anderen Konnektor).

    Args:
        gig: Gig-id oder Titel (+ Jahr).
        who: Musikername oder Posten-id.
        channel: z. B. "mail", "whatsapp", "telefon".
        mark_informed: Zusätzlich info=done setzen (wenn es die Gagen-Info war).
    """
    g = _svc(service.find_gig, gig)
    active = next(v for v in g["variants"] if v["id"] == g["active_variant_id"])
    q = who.strip().lower()
    it = next((i for i in active["items"] if str(i["id"]) == q or (i["musician_name"] or "").lower() == q), None)
    if it is None:
        r = next((r for r in g["availability"] if r["name"].lower() == q), None)
        if r is None:
            raise ToolError(f"Kein Posten passt zu {who!r} in {g['title']}.")
        _svc(service.log_event, g["id"], None, "reminder", f"{r['name']} per {channel} erinnert")
        return f"Protokolliert: {r['name']} per {channel} erinnert"
    _svc(service.log_event, g["id"], it["id"], "reminder", f"{it['musician_name'] or it['role']} per {channel} erinnert")
    if mark_informed:
        _svc(service.update_item, it["id"], {"info": "done"})
    return f"Protokolliert: {it['musician_name'] or it['role']} per {channel} erinnert" + (" · info=done" if mark_informed else "")


@mcp.tool
def gig_history(gig: str) -> str:
    """Protokoll eines Gigs: wann welches Häkchen gesetzt, wer wann erinnert wurde.

    Args:
        gig: Gig-id oder Titel (+ Jahr).
    """
    g = _svc(service.find_gig, gig)
    rows = _svc(service.list_events, g["id"])
    if not rows:
        return f"Noch kein Protokoll für {g['title']}."
    return "\n".join(f"{r['ts']} · {r['kind']} · {r['text']}" for r in rows)


# --------------------------------------------------------------------------- #
# Planung: Pipeline, Zu-/Absagen
# --------------------------------------------------------------------------- #


@mcp.tool
def pipeline() -> str:
    """Planungsüberblick: alle offenen Bewerbungen, Anfragen und Angebote mit nächstem Schritt, Wiedervorlage
    und Besetzungsstand – fällige Wiedervorlagen zuerst. Dazu Archiv-Einträge, deren Wiedervorlage fällig ist
    (z. B. „im September für nächstes Jahr wieder anfragen") und anstehende Gigs, bei denen die Besetzung noch wackelt."""
    today = date.today().isoformat()
    rows = _svc(service.list_gigs, phase="planung")
    archived = [g for g in _svc(service.list_gigs, phase="archiv") if g["follow_up"] and g["follow_up"] <= today]
    running = [g for g in _svc(service.list_gigs, phase="durchfuehrung")
               if g["stage"] == "vorbereitung" and not g["availability_summary"]["complete"]]
    out = []
    due = sorted([g for g in rows if g["follow_up"] and g["follow_up"] <= today], key=lambda g: g["follow_up"])
    if due or archived:
        out += ["## ⏰ Fällig", *[_gig_line(g) for g in due + archived], ""]
    rest = [g for g in rows if g not in due]
    for st in ("anfrage", "angebot", "bewerbung"):
        gs = sorted([g for g in rest if g["status"] == st], key=lambda g: (g["date"] or "9999", g["title"]))
        if gs:
            out += [f"## {STATUS_LABEL[st]} ({len(gs)})", *[_gig_line(g) for g in gs], ""]
    if running:
        out += ["## Gebucht, Besetzung noch nicht komplett", *[_gig_line(g) for g in running], ""]
    return "\n".join(out).strip() or "Keine offenen Anfragen oder Bewerbungen."


@mcp.tool
def availability(gig: str = "") -> str:
    """Zu- und Absagen: für einen Gig im Detail (wer hat zugesagt, wer schwebt, wer kann nicht, Vertretungen) –
    ohne gig für alle anstehenden Gigs (Planung + Durchführung bis zum Gig-Tag) nur die Lücken.

    Args:
        gig: Gig-id oder Titel (+ Jahr). Leer = Überblick über alle anstehenden Gigs.
    """
    if gig.strip():
        g = _svc(service.find_gig, gig)
        return f"**{g['title']}** ({_when(g)})\n" + "\n".join(_availability_block(g))
    today = date.today().isoformat()
    gigs = [g for g in _svc(service.list_gigs) if g["phase"] in ("planung", "durchfuehrung")
            and g["stage"] != "abrechnung" and (not g["date"] or g["date"] >= today)]
    gigs.sort(key=lambda g: g["date"] or "9999")
    out = []
    for gl in gigs:
        s_ = gl["availability_summary"]
        if not s_["planned"] and not s_["extra"]:
            continue
        g = _svc(service.get_gig, gl["id"])
        gaps = [r for r in g["availability"] if r["status"] != "yes"]
        line = f"**{g['title']}** ({_when(g)}, {STATUS_LABEL.get(g['status'], g['status'])}) – {_av_short(s_)}"
        out.append(line)
        out += [f"  - {AV_ICON[r['status']]} {r['name']} ({r['role'] or '?'}){'' if r['planned'] else ' [angefragt]'}"
                + (f" – {r['note']}" if r["note"] else "") for r in gaps]
    return "\n".join(out) or "Keine anstehenden Gigs mit Besetzung."


def _resolve_people(names: str) -> list[dict]:
    out = []
    for raw in [n.strip() for n in names.replace(" und ", ",").replace(";", ",").split(",")]:
        if not raw:
            continue
        m = _svc(service.find_musician, raw)
        if m is None:
            raise ToolError(f"Person {raw!r} nicht gefunden – erst mit upsert_musician anlegen (Vertretung/Aushilfe).")
        out.append(m)
    return out


@mcp.tool
def set_availability(gig: str, who: str, status: str, note: str = "") -> str:
    """Zu- oder Absage eintragen. Geht auch für Personen, die (noch) nicht eingeplant sind – z. B. eine
    angefragte Vertretung; sie erscheint dann als „angefragt" neben der Besetzung.

    Args:
        gig: Gig-id oder Titel (+ Jahr).
        who: Name(n), Spitzname oder Vorname – mehrere mit Komma oder „und", z. B. "Anna und Ben".
        status: zugesagt | vorbehalt | schwebend | kann_nicht (auch ja / nein / vielleicht).
        note: Optional, z. B. "schickt im Zweifel eine Vertretung" oder "Umfrage 05.11.".
    """
    g = _svc(service.find_gig, gig)
    st = _av_status(status)
    people = _resolve_people(who)
    for m in people:
        _svc(service.set_availability, g["id"], m["id"], status=st, note=note if note else None)
    g = _svc(service.get_gig, g["id"])
    return (f"Eingetragen: {', '.join(m['name'] for m in people)} → {AV_LABEL[st]}\n\n"
            + "\n".join(_availability_block(g)))


@mcp.tool
def record_poll(gig: str, yes: str = "", maybe: str = "", no: str = "", pending: str = "", note: str = "") -> str:
    """Ergebnis einer Umfrage (z. B. WhatsApp „Ich kann / Kann nicht") auf einmal übertragen.
    Wer nicht genannt wird, bleibt unverändert.

    Args:
        gig: Gig-id oder Titel (+ Jahr).
        yes: Zusagen, kommagetrennt.
        maybe: Zusagen mit Vorbehalt.
        no: Absagen.
        pending: Ausdrücklich noch offen.
        note: Gemeinsame Notiz, z. B. "Umfrage 05.11.2026".
    """
    g = _svc(service.find_gig, gig)
    changed = []
    for st, names in (("yes", yes), ("maybe", maybe), ("no", no), ("pending", pending)):
        for m in _resolve_people(names):
            _svc(service.set_availability, g["id"], m["id"], status=st, note=note if note else None)
            changed.append(f"{m['name']} {AV_ICON[st]}")
    if not changed:
        raise ToolError("Niemand angegeben – yes/maybe/no/pending mit Namen füllen.")
    g = _svc(service.get_gig, g["id"])
    return f"Übernommen: {', '.join(changed)}\n\n" + "\n".join(_availability_block(g))


# --------------------------------------------------------------------------- #
# Durchführung: Checkliste
# --------------------------------------------------------------------------- #


@mcp.tool
def checklist(gig: str, task: str = "", done: bool = True, phase: str = "") -> str:
    """Checkliste eines gebuchten Gigs (Vertrag, Technik, Rider, Website … und Abrechnung: Rechnung an
    Veranstalter, Gage eingegangen). Ohne task: Liste zeigen. Mit task: passenden Punkt abhaken
    (Teilstring genügt) – gibt es keinen, wird er neu angelegt.

    Args:
        gig: Gig-id oder Titel (+ Jahr).
        task: Punkt, z. B. "Vertrag verschickt", "Rider", "Gage eingegangen". Leer = nur anzeigen.
        done: true = erledigt (Default), false = wieder offen.
        phase: Für neue Punkte: vorbereitung (Default) | abrechnung.
    """
    g = _svc(service.find_gig, gig)
    if not g["tasks"]:
        _svc(service.ensure_default_tasks, g["id"])
        g = _svc(service.get_gig, g["id"])
    msg = ""
    if task.strip():
        q = task.strip().lower()
        hits = [t for t in g["tasks"] if t["label"].lower() == q] or [t for t in g["tasks"] if q in t["label"].lower()]
        if len(hits) > 1:
            raise ToolError(f"{task!r} ist nicht eindeutig: {', '.join(t['label'] for t in hits)}")
        if hits:
            t = _svc(service.update_task, hits[0]["id"], {"done": done})
            msg = f"{'☑' if t['done'] else '☐'} {t['label']}\n\n"
        else:
            t = _svc(service.create_task, g["id"], {"label": task.strip(), "phase": phase or "vorbereitung"})
            if done:
                t = _svc(service.update_task, t["id"], {"done": True})
            msg = f"Neuer Punkt angelegt: {'☑' if t['done'] else '☐'} {t['label']} ({t['phase']})\n\n"
        g = _svc(service.get_gig, g["id"])
    return msg + f"**{g['title']}** ({_when(g)})\n" + "\n".join(_tasks_block(g))


@mcp.tool
def public_page() -> str:
    """Termine für Musiker: geteilter Link zur Termin-Seite und die drei Kalender-Abos (Fix / Fix + laufende Anfragen /
    Alles inkl. unklare Bewerbungen), Stand des Spiegels, letzter Upload und Gigs, denen Beschreibung oder Ort fehlt.
    Den Link nur an Bandmitglieder geben. Felder für Musiker setzt update_gig (public_title, city, location,
    address, published)."""
    st = public_feed.status()
    if not st.get("enabled"):
        return "Termin-Seite ist aus (BANDMANAGER_PUBLIC_URL nicht gesetzt)."
    lines = [f"Seite für Musiker: {st['page_url']}", "", "Kalender-Abos:"]
    lines += [f"- {f['label']}: {f['webcal']}" for f in st["feeds"]]
    lines += ["", f"Stand: {st['stand'] or '–'} · {st['upcoming']} anstehend/offen, {st['count']} insgesamt · "
                  f"{st['hidden']} ausgeblendet"]
    p = st.get("push")
    lines.append("Upload: " + ("noch nie" if not p else f"{'ok' if p.get('ok') else 'FEHLER'} am {p.get('at')}"
                               + (f" – {p.get('message')}" if p.get("message") and not p.get("ok") else "")))
    if st["warnings"]:
        lines += ["", "Fehlende Angaben:"]
        lines += [f"- {w['title']} (id {w['id']}): {', '.join(w['missing'])}" for w in st["warnings"]]
    return "\n".join(lines)
