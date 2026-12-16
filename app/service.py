"""Fachlogik des Band Managers – wird von REST-API und MCP-Server gemeinsam genutzt.

Alle Funktionen bekommen eine offene Verbindung (`conn`) und geben plain dicts
zurück, wie in API.md beschrieben. Fehler → `NotFound` / `Invalid`.
"""

from __future__ import annotations

import sqlite3
from datetime import date, datetime
from typing import Any

from .db import (AVAILABILITY, COUNTING_STATUS, DEFAULT_TASKS, FLAGS, GIG_STATUS, ITEM_KINDS, PHASE_OF_STATUS,
                 PHASES, TASK_PHASES)


class NotFound(Exception):
    pass


class Invalid(Exception):
    pass


# --------------------------------------------------------------------------- #
# Hilfen
# --------------------------------------------------------------------------- #


def _row(r: sqlite3.Row | None) -> dict | None:
    return dict(r) if r is not None else None


def _check_flag(v: str, field: str) -> str:
    if v not in FLAGS:
        raise Invalid(f"{field} muss einer von {FLAGS} sein, nicht {v!r}")
    return v


def _check_status(v: str) -> str:
    if v not in GIG_STATUS:
        raise Invalid(f"status muss einer von {GIG_STATUS} sein, nicht {v!r}")
    return v


def _check_date(v: str | None) -> str | None:
    if v in (None, ""):
        return None
    try:
        return date.fromisoformat(v).isoformat()
    except ValueError as exc:
        raise Invalid(f"date muss yyyy-mm-dd sein: {v!r}") from exc


def _int(v: Any, field: str) -> int:
    try:
        return int(round(float(v)))
    except (TypeError, ValueError) as exc:
        raise Invalid(f"{field} muss eine Zahl sein: {v!r}") from exc


def _touch_gig(conn: sqlite3.Connection, gig_id: int) -> None:
    conn.execute("UPDATE gigs SET updated_at = datetime('now','localtime') WHERE id = ?", (gig_id,))


def _gig_id_of_variant(conn: sqlite3.Connection, variant_id: int) -> int:
    r = conn.execute("SELECT gig_id FROM variants WHERE id = ?", (variant_id,)).fetchone()
    if r is None:
        raise NotFound(f"Variante {variant_id} nicht gefunden")
    return r["gig_id"]


def totals(items: list[dict], fee: int) -> dict:
    musicians = sum(i["amount"] for i in items if i["kind"] == "musician")
    costs = sum(i["amount"] for i in items if i["kind"] == "cost")
    counting = [i for i in items if i["amount"] > 0 and i["paid"] != "na"]
    return {
        "fee": fee,
        "musicians": musicians,
        "costs": costs,
        "rest": fee - musicians - costs,
        "items": len(counting),
        "info_done": sum(1 for i in counting if i["info"] == "done"),
        "invoice_done": sum(1 for i in counting if i["invoice"] == "done"),
        "paid_done": sum(1 for i in counting if i["paid"] == "done"),
    }


# --------------------------------------------------------------------------- #
# Musiker
# --------------------------------------------------------------------------- #

_MUSICIAN_SQL = """
SELECT m.*, (
    SELECT COUNT(DISTINCT v.gig_id) FROM line_items li
    JOIN variants v ON v.id = li.variant_id
    JOIN gigs g ON g.id = v.gig_id
    WHERE li.musician_id = m.id AND g.status IN ('bestaetigt','abgerechnet')
) AS gig_count
FROM musicians m
"""


def list_musicians(conn: sqlite3.Connection, include_inactive: bool = False) -> list[dict]:
    sql = _MUSICIAN_SQL + ("" if include_inactive else " WHERE m.active = 1") + " ORDER BY m.name COLLATE NOCASE"
    return [_fix_musician(dict(r)) for r in conn.execute(sql)]


def get_musician(conn: sqlite3.Connection, musician_id: int) -> dict:
    r = conn.execute(_MUSICIAN_SQL + " WHERE m.id = ?", (musician_id,)).fetchone()
    if r is None:
        raise NotFound(f"Musiker {musician_id} nicht gefunden")
    return _fix_musician(dict(r))


def find_musician(conn: sqlite3.Connection, name: str) -> dict | None:
    """Namenssuche, tolerant: exakt, sonst Präfix/Teilstring (für MCP-Aufrufe wie „Ben")."""
    name = name.strip()
    if not name:
        return None
    r = conn.execute(_MUSICIAN_SQL + " WHERE m.name = ? COLLATE NOCASE", (name,)).fetchone()
    if r is None:
        rows = conn.execute(_MUSICIAN_SQL + " WHERE m.name LIKE ? COLLATE NOCASE ORDER BY m.name", (f"%{name}%",)).fetchall()
        if len(rows) == 1:
            r = rows[0]
        elif len(rows) > 1:
            raise Invalid(f"Name {name!r} ist nicht eindeutig: {', '.join(x['name'] for x in rows)}")
    if r is None:
        # Vor-/Nachname oder voller Name („Anna und Ben haben zugesagt")
        rows = conn.execute(_MUSICIAN_SQL + " WHERE m.first_name = ? COLLATE NOCASE OR m.last_name = ? COLLATE NOCASE "
                            "OR trim(m.first_name || ' ' || m.last_name) = ? COLLATE NOCASE", (name, name, name)).fetchall()
        if len(rows) == 1:
            r = rows[0]
        elif len(rows) > 1:
            raise Invalid(f"Name {name!r} ist nicht eindeutig: {', '.join(x['name'] for x in rows)}")
    return _fix_musician(dict(r)) if r else None


def _fix_musician(m: dict) -> dict:
    m["active"] = bool(m["active"])
    m["is_self"] = bool(m.get("is_self", 0))
    m["is_core"] = bool(m.get("is_core", 0))
    return m


def core_lineup(conn: sqlite3.Connection) -> list[dict]:
    """Hauptbesetzung: aktive Musiker mit is_core, in Rollen-Reihenfolge – die Standardplanung für einen neuen Gig."""
    order = {r: i for i, r in enumerate(("Keys", "Gesang", "Sängerin", "Sänger", "Bass", "Gitarre", "Drums", "Sax", "Trompete", "FOH"))}
    rows = [_fix_musician(dict(r)) for r in conn.execute(_MUSICIAN_SQL + " WHERE m.active = 1 AND m.is_core = 1")]
    return sorted(rows, key=lambda m: (order.get(m["role"], 50), m["name"].lower()))


def self_musician_id(conn: sqlite3.Connection) -> int | None:
    r = conn.execute("SELECT id FROM musicians WHERE is_self = 1 LIMIT 1").fetchone()
    return r["id"] if r else None


def _set_self(conn: sqlite3.Connection, musician_id: int, value: bool) -> None:
    """Genau eine Person kann „ich" sein; ihre Posten brauchen keine Häkchen (alle `na`)."""
    if value:
        conn.execute("UPDATE musicians SET is_self = 0 WHERE id != ?", (musician_id,))
        conn.execute("UPDATE line_items SET info='na', invoice='na', paid='na' WHERE musician_id = ?", (musician_id,))
    conn.execute("UPDATE musicians SET is_self = ? WHERE id = ?", (1 if value else 0, musician_id))


_MUSICIAN_FIELDS = ("name", "first_name", "last_name", "role", "default_fee", "email", "phone", "iban", "notes", "active", "is_core")

# Namenszusätze, die zum Nachnamen gehören statt zum Vornamen.
_NAME_PARTICLES = {"von", "van", "de", "del", "della", "der", "den", "di", "da", "dos",
                   "du", "la", "le", "ter", "van't", "zu", "zum"}


def split_full_name(full: str) -> tuple[str, str]:
    """Vollen Namen in Vor- und Nachname zerlegen.

    Der letzte Bestandteil ist der Nachname, vorangestellte Namenszusätze gehören dazu;
    Titel bleiben beim Vornamen. Ein einzelnes Wort gilt als Vorname.

    "Ann Example" → ("Ann", "Example"); "Dr. Ann Example" → ("Dr. Ann", "Example");
    "Ann von Example" → ("Ann", "von Example").
    """
    parts = (full or "").split()
    if len(parts) < 2:
        return (parts[0] if parts else ""), ""
    cut = len(parts) - 1
    while cut > 1 and parts[cut - 1].lower() in _NAME_PARTICLES:
        cut -= 1
    return " ".join(parts[:cut]), " ".join(parts[cut:])


def _expand_full_name(data: dict) -> dict:
    """`full_name` als Ein-Feld-Alternative zu `first_name`/`last_name` zulassen.

    Explizit übergebene Einzelfelder haben Vorrang; ohne `full_name` bleibt alles unverändert.
    """
    if "full_name" not in data:
        return data
    data = dict(data)
    first, last = split_full_name(data.pop("full_name") or "")
    data.setdefault("first_name", first)
    data.setdefault("last_name", last)
    return data


def create_musician(conn: sqlite3.Connection, data: dict) -> dict:
    data = _expand_full_name(data)
    name = (data.get("name") or "").strip()
    if not name:
        raise Invalid("name fehlt")
    if conn.execute("SELECT 1 FROM musicians WHERE name = ? COLLATE NOCASE", (name,)).fetchone():
        raise Invalid(f"Musiker {name!r} existiert bereits")
    cur = conn.execute(
        """INSERT INTO musicians (name, first_name, last_name, role, default_fee, email, phone, iban, notes, is_core)
           VALUES (?,?,?,?,?,?,?,?,?,?)""",
        (name, (data.get("first_name") or "").strip(), (data.get("last_name") or "").strip(),
         (data.get("role") or "").strip(), _int(data.get("default_fee") or 0, "default_fee"),
         (data.get("email") or "").strip(), (data.get("phone") or "").strip(),
         (data.get("iban") or "").replace(" ", "").strip(), data.get("notes") or "", 1 if data.get("is_core") else 0),
    )
    if data.get("is_self"):
        _set_self(conn, cur.lastrowid, True)
    return get_musician(conn, cur.lastrowid)


def update_musician(conn: sqlite3.Connection, musician_id: int, data: dict) -> dict:
    get_musician(conn, musician_id)
    data = _expand_full_name(data)
    sets, vals = [], []
    for k in _MUSICIAN_FIELDS:
        if k not in data:
            continue
        v = data[k]
        if k == "default_fee":
            v = _int(v, k)
        elif k in ("active", "is_core"):
            v = 1 if v else 0
        elif k == "name":
            v = (v or "").strip()
            if not v:
                raise Invalid("name darf nicht leer sein")
        elif k == "iban":
            v = (v or "").replace(" ", "").strip()
        else:
            v = (v or "").strip() if k != "notes" else (v or "")
        sets.append(f"{k} = ?")
        vals.append(v)
    if sets:
        conn.execute(f"UPDATE musicians SET {', '.join(sets)} WHERE id = ?", (*vals, musician_id))
    if "is_self" in data:
        _set_self(conn, musician_id, bool(data["is_self"]))
    return get_musician(conn, musician_id)


def deactivate_musician(conn: sqlite3.Connection, musician_id: int) -> None:
    get_musician(conn, musician_id)
    conn.execute("UPDATE musicians SET active = 0 WHERE id = ?", (musician_id,))


# --------------------------------------------------------------------------- #
# Posten
# --------------------------------------------------------------------------- #

_ITEM_SQL = """
SELECT li.*, m.name AS musician_name
FROM line_items li LEFT JOIN musicians m ON m.id = li.musician_id
"""


def _items_of_variant(conn: sqlite3.Connection, variant_id: int) -> list[dict]:
    return [dict(r) for r in conn.execute(_ITEM_SQL + " WHERE li.variant_id = ? ORDER BY li.sort_order, li.id", (variant_id,))]


def get_item(conn: sqlite3.Connection, item_id: int) -> dict:
    r = conn.execute(_ITEM_SQL + " WHERE li.id = ?", (item_id,)).fetchone()
    if r is None:
        raise NotFound(f"Posten {item_id} nicht gefunden")
    return dict(r)


def create_item(conn: sqlite3.Connection, variant_id: int, data: dict) -> dict:
    gig_id = _gig_id_of_variant(conn, variant_id)
    kind = data.get("kind") or "musician"
    if kind not in ITEM_KINDS:
        raise Invalid(f"kind muss einer von {ITEM_KINDS} sein")
    musician_id = data.get("musician_id")
    flags = [_check_flag(data.get("info") or "open", "info"), _check_flag(data.get("invoice") or "open", "invoice"),
             _check_flag(data.get("paid") or "open", "paid")]
    if musician_id is not None:
        musician_id = int(musician_id)
        if get_musician(conn, musician_id)["is_self"]:
            flags = ["na", "na", "na"]  # ich schreibe mir keine Rechnung und informiere mich nicht
    max_order = conn.execute("SELECT COALESCE(MAX(sort_order), -1) FROM line_items WHERE variant_id = ?", (variant_id,)).fetchone()[0]
    cur = conn.execute(
        """INSERT INTO line_items (variant_id, kind, role, musician_id, label, amount, info, invoice, paid, note, sort_order)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        (variant_id, kind, (data.get("role") or "").strip(), musician_id, (data.get("label") or "").strip(),
         _int(data.get("amount") or 0, "amount"), *flags, data.get("note") or "", max_order + 1),
    )
    _touch_gig(conn, gig_id)
    return get_item(conn, cur.lastrowid)


_ITEM_FIELDS = ("kind", "role", "musician_id", "label", "amount", "info", "invoice", "paid", "note", "sort_order")


def update_item(conn: sqlite3.Connection, item_id: int, data: dict) -> dict:
    item = get_item(conn, item_id)
    sets, vals = [], []
    for k in _ITEM_FIELDS:
        if k not in data:
            continue
        v = data[k]
        if k in ("info", "invoice", "paid"):
            v = _check_flag(v, k)
        elif k in ("amount", "sort_order"):
            v = _int(v, k)
        elif k == "kind":
            if v not in ITEM_KINDS:
                raise Invalid(f"kind muss einer von {ITEM_KINDS} sein")
        elif k == "musician_id":
            if v is not None:
                v = int(v)
                get_musician(conn, v)
        else:
            v = (v or "")
        sets.append(f"{k} = ?")
        vals.append(v)
    if sets:
        conn.execute(f"UPDATE line_items SET {', '.join(sets)} WHERE id = ?", (*vals, item_id))
        _touch_gig(conn, _gig_id_of_variant(conn, item["variant_id"]))
    # Eigene Zeile: Häkchen immer `na` – auch wenn jemand versucht, sie zu setzen.
    # Wechsel von „ich" zu jemand anderem: Häkchen wieder auf offen.
    new_mid = data.get("musician_id", item["musician_id"])
    was_self = item["musician_id"] is not None and item["musician_id"] == self_musician_id(conn)
    if new_mid is not None and new_mid == self_musician_id(conn):
        conn.execute("UPDATE line_items SET info='na', invoice='na', paid='na' WHERE id = ?", (item_id,))
    elif was_self and new_mid != item["musician_id"]:
        conn.execute("UPDATE line_items SET info='open', invoice='open', paid='open' WHERE id = ?", (item_id,))
    return get_item(conn, item_id)


def delete_item(conn: sqlite3.Connection, item_id: int) -> None:
    item = get_item(conn, item_id)
    conn.execute("DELETE FROM line_items WHERE id = ?", (item_id,))
    _touch_gig(conn, _gig_id_of_variant(conn, item["variant_id"]))


def reorder_items(conn: sqlite3.Connection, variant_id: int, item_ids: list[int]) -> list[dict]:
    gig_id = _gig_id_of_variant(conn, variant_id)
    for order, item_id in enumerate(item_ids):
        conn.execute("UPDATE line_items SET sort_order = ? WHERE id = ? AND variant_id = ?", (order, item_id, variant_id))
    _touch_gig(conn, gig_id)
    return _items_of_variant(conn, variant_id)


# --------------------------------------------------------------------------- #
# Varianten
# --------------------------------------------------------------------------- #


def get_variant(conn: sqlite3.Connection, variant_id: int, with_items: bool = True) -> dict:
    r = conn.execute("SELECT * FROM variants WHERE id = ?", (variant_id,)).fetchone()
    if r is None:
        raise NotFound(f"Variante {variant_id} nicht gefunden")
    v = dict(r)
    items = _items_of_variant(conn, variant_id)
    v["totals"] = totals(items, v["fee"])
    if with_items:
        v["items"] = items
    return v


def create_variant(conn: sqlite3.Connection, gig_id: int, name: str, fee: int,
                   copy_from_variant_id: int | None = None, keep_flags: bool = False) -> dict:
    get_gig_row(conn, gig_id)
    max_order = conn.execute("SELECT COALESCE(MAX(sort_order), -1) FROM variants WHERE gig_id = ?", (gig_id,)).fetchone()[0]
    cur = conn.execute("INSERT INTO variants (gig_id, name, fee, sort_order) VALUES (?,?,?,?)",
                       (gig_id, (name or "Standard").strip() or "Standard", _int(fee, "fee"), max_order + 1))
    new_id = cur.lastrowid
    if copy_from_variant_id is not None:
        _copy_items(conn, copy_from_variant_id, new_id, keep_flags=keep_flags)
    _touch_gig(conn, gig_id)
    return get_variant(conn, new_id)


def _copy_items(conn: sqlite3.Connection, src_variant_id: int, dst_variant_id: int, keep_flags: bool) -> None:
    for it in _items_of_variant(conn, src_variant_id):
        flags = (it["info"], it["invoice"], it["paid"]) if keep_flags else tuple(
            # „entfällt" bleibt entfällt (z. B. Bandleader ohne Rechnung), erledigt wird wieder offen
            "na" if f == "na" else "open" for f in (it["info"], it["invoice"], it["paid"]))
        conn.execute(
            """INSERT INTO line_items (variant_id, kind, role, musician_id, label, amount, info, invoice, paid, note, sort_order)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (dst_variant_id, it["kind"], it["role"], it["musician_id"], it["label"], it["amount"],
             *flags, it["note"] if keep_flags else "", it["sort_order"]),
        )


def update_variant(conn: sqlite3.Connection, variant_id: int, data: dict) -> dict:
    gig_id = _gig_id_of_variant(conn, variant_id)
    if "name" in data:
        conn.execute("UPDATE variants SET name = ? WHERE id = ?", ((data["name"] or "").strip() or "Standard", variant_id))
    if "fee" in data:
        conn.execute("UPDATE variants SET fee = ? WHERE id = ?", (_int(data["fee"], "fee"), variant_id))
    _touch_gig(conn, gig_id)
    return get_variant(conn, variant_id)


def delete_variant(conn: sqlite3.Connection, variant_id: int) -> None:
    gig_id = _gig_id_of_variant(conn, variant_id)
    gig = get_gig_row(conn, gig_id)
    count = conn.execute("SELECT COUNT(*) FROM variants WHERE gig_id = ?", (gig_id,)).fetchone()[0]
    if count <= 1:
        raise Invalid("Die letzte Variante eines Gigs kann nicht gelöscht werden")
    if gig["active_variant_id"] == variant_id:
        raise Invalid("Die aktive Variante kann nicht gelöscht werden – erst eine andere aktivieren")
    conn.execute("DELETE FROM variants WHERE id = ?", (variant_id,))
    _touch_gig(conn, gig_id)


# --------------------------------------------------------------------------- #
# Gigs
# --------------------------------------------------------------------------- #


def get_gig_row(conn: sqlite3.Connection, gig_id: int) -> dict:
    r = conn.execute("SELECT * FROM gigs WHERE id = ?", (gig_id,)).fetchone()
    if r is None:
        raise NotFound(f"Gig {gig_id} nicht gefunden")
    return dict(r)


def phase_of(g: dict) -> str:
    return PHASE_OF_STATUS.get(g["status"], "planung")


def stage_of(g: dict, today: str | None = None) -> str:
    """Feinere Einordnung für die Anzeige: in der Durchführung „vorbereitung" bis zum Gig-Tag, danach „abrechnung"."""
    phase = phase_of(g)
    if phase != "durchfuehrung":
        return phase
    today = today or date.today().isoformat()
    return "abrechnung" if g["date"] and g["date"] < today else "vorbereitung"


def get_gig(conn: sqlite3.Connection, gig_id: int) -> dict:
    g = get_gig_row(conn, gig_id)
    g["variants"] = [get_variant(conn, r["id"]) for r in
                     conn.execute("SELECT id FROM variants WHERE gig_id = ? ORDER BY sort_order, id", (gig_id,))]
    g["phase"] = phase_of(g)
    g["stage"] = stage_of(g)
    g["availability"] = availability_of(conn, gig_id)
    g["availability_summary"] = availability_summary(g["availability"], open_slots(conn, g))
    g["tasks"] = list_tasks(conn, gig_id)
    return g


def _year_of(g: dict) -> int:
    return int((g["date"] or g["created_at"])[:4])


def _list_item(conn: sqlite3.Connection, g: dict) -> dict:
    active = get_variant(conn, g["active_variant_id"], with_items=False) if g["active_variant_id"] else None
    tasks = list_tasks(conn, g["id"])
    return {
        "id": g["id"], "title": g["title"], "date": g["date"], "venue": g["venue"], "status": g["status"],
        "phase": phase_of(g), "stage": stage_of(g),
        "year": _year_of(g), "active_variant_id": g["active_variant_id"],
        "variant_count": conn.execute("SELECT COUNT(*) FROM variants WHERE gig_id = ?", (g["id"],)).fetchone()[0],
        "totals": active["totals"] if active else totals([], 0),
        "date_note": g["date_note"], "next_step": g["next_step"], "follow_up": g["follow_up"],
        "contact_name": g["contact_name"], "cancel_reason": g["cancel_reason"],
        "published": g["published"], "public_title": g["public_title"], "city": g["city"],
        "availability_summary": availability_summary(availability_of(conn, g["id"]), open_slots(conn, g)),
        "tasks_summary": {p: {"done": sum(1 for t in tasks if t["phase"] == p and t["done"]),
                              "total": sum(1 for t in tasks if t["phase"] == p)} for p in TASK_PHASES},
        "updated_at": g["updated_at"],
    }


def list_gigs(conn: sqlite3.Connection, year: int | None = None, status: str | None = None,
              phase: str | None = None) -> list[dict]:
    where, vals = [], []
    if status:
        where.append("status = ?")
        vals.append(_check_status(status))
    if phase:
        if phase not in PHASES:
            raise Invalid(f"phase muss einer von {PHASES} sein, nicht {phase!r}")
        sts = [k for k, v in PHASE_OF_STATUS.items() if v == phase]
        where.append(f"status IN ({','.join('?' * len(sts))})")
        vals.extend(sts)
    sql = "SELECT * FROM gigs" + (" WHERE " + " AND ".join(where) if where else "")
    sql += " ORDER BY COALESCE(date, substr(created_at,1,10)) DESC, id DESC"
    rows = [_list_item(conn, dict(r)) for r in conn.execute(sql, vals)]
    if year is not None:
        rows = [r for r in rows if r["year"] == year]
    return rows


def find_gig(conn: sqlite3.Connection, query: str | int) -> dict:
    """Gig per id oder per Titel-Teilstring (+ optional Jahr) finden – für MCP-Aufrufe wie „Hochzeit Miller" oder „Sommerfest 2025"."""
    if isinstance(query, int) or str(query).strip().isdigit():
        return get_gig(conn, int(query))
    q = str(query).strip()
    year = None
    parts = q.split()
    if parts and parts[-1].isdigit() and len(parts[-1]) == 4:
        year = int(parts[-1])
        q = " ".join(parts[:-1])
    rows = [dict(r) for r in conn.execute("SELECT * FROM gigs WHERE title LIKE ? COLLATE NOCASE ORDER BY COALESCE(date, created_at) DESC", (f"%{q}%",))]
    if year is not None:
        rows = [r for r in rows if _year_of(r) == year]
    if not rows:
        raise NotFound(f"Kein Gig passt zu {query!r}")
    if len(rows) > 1:
        names = ", ".join(f"{r['title']} ({r['date'] or _year_of(r)}, id {r['id']})" for r in rows[:8])
        raise Invalid(f"{query!r} ist nicht eindeutig: {names}. Bitte id oder Jahr angeben.")
    return get_gig(conn, rows[0]["id"])


def create_gig(conn: sqlite3.Connection, data: dict) -> dict:
    title = (data.get("title") or "").strip()
    if not title:
        raise Invalid("title fehlt")
    status = _check_status(data.get("status") or "anfrage")
    cur = conn.execute(
        "INSERT INTO gigs (title, date, venue, status, notes) VALUES (?,?,?,?,?)",
        (title, _check_date(data.get("date")), (data.get("venue") or "").strip(), status, data.get("notes") or ""),
    )
    gig_id = cur.lastrowid
    extra = {k: data[k] for k in _GIG_TEXT_FIELDS + ("follow_up",) if data.get(k)}
    if "published" in data and data["published"] is not None:
        extra["published"] = data["published"]
    if extra:
        _write_gig_fields(conn, gig_id, extra)
    if status == "bestaetigt":
        ensure_default_tasks(conn, gig_id)
    fee = _int(data.get("fee") or 0, "fee")
    template_id = data.get("template_gig_id")
    lineup = data.get("lineup") or ""
    if template_id:
        tpl = get_gig_row(conn, int(template_id))
        variant = create_variant(conn, gig_id, data.get("variant_name") or "Standard", fee,
                                 copy_from_variant_id=tpl["active_variant_id"])
    else:
        variant = create_variant(conn, gig_id, data.get("variant_name") or "Standard", fee)
        if lineup == "core":
            # Hauptbesetzung: je Musiker eine Zeile mit Rolle und Standardgage
            core = core_lineup(conn)
            if not core:
                raise Invalid("Keine Hauptbesetzung markiert – erst Musiker als „Hauptbesetzung“ kennzeichnen")
            for m in core:
                create_item(conn, variant["id"], {"kind": "musician", "role": m["role"] or m["name"],
                                                  "musician_id": m["id"], "amount": m["default_fee"]})
        elif lineup:
            raise Invalid(f"lineup muss leer oder 'core' sein, nicht {lineup!r}")
    conn.execute("UPDATE gigs SET active_variant_id = ? WHERE id = ?", (variant["id"], gig_id))
    return get_gig(conn, gig_id)


# Freitextfelder der Planung/Durchführung (alle optional, leer = nicht gesetzt)
_GIG_TEXT_FIELDS = ("date_note", "contact_name", "contact_email", "contact_phone", "organizer", "source",
                    "next_step", "doc_url", "cancel_reason", "set_time", "load_in", "tech",
                    "public_title", "city", "location", "address", "tech_company")
_GIG_FIELDS = ("title", "date", "venue", "status", "notes", "active_variant_id", "follow_up", "published") + _GIG_TEXT_FIELDS


def update_gig(conn: sqlite3.Connection, gig_id: int, data: dict) -> dict:
    before = get_gig_row(conn, gig_id)
    _write_gig_fields(conn, gig_id, data)
    after = get_gig_row(conn, gig_id)
    if after["status"] != before["status"]:
        log_event(conn, gig_id, None, "status", f"Status {before['status']} → {after['status']}")
        if after["status"] == "bestaetigt":
            ensure_default_tasks(conn, gig_id)
    return get_gig(conn, gig_id)


def _write_gig_fields(conn: sqlite3.Connection, gig_id: int, data: dict) -> None:
    sets, vals = [], []
    for k in _GIG_FIELDS:
        if k not in data:
            continue
        v = data[k]
        if k in ("date", "follow_up"):
            v = _check_date(v)
        elif k == "status":
            v = _check_status(v)
        elif k == "active_variant_id":
            v = int(v)
            if _gig_id_of_variant(conn, v) != gig_id:
                raise Invalid("Variante gehört nicht zu diesem Gig")
        elif k == "title":
            v = (v or "").strip()
            if not v:
                raise Invalid("title darf nicht leer sein")
        elif k == "notes":
            v = v or ""
        elif k == "published":
            v = 1 if v in (True, 1, "1", "true", "ja", "yes") else 0
        else:
            v = (v or "").strip()
        sets.append(f"{k} = ?")
        vals.append(v)
    if sets:
        conn.execute(f"UPDATE gigs SET {', '.join(sets)} WHERE id = ?", (*vals, gig_id))
        _touch_gig(conn, gig_id)


def delete_gig(conn: sqlite3.Connection, gig_id: int) -> None:
    get_gig_row(conn, gig_id)
    conn.execute("DELETE FROM gigs WHERE id = ?", (gig_id,))


# Beim Duplizieren übernommen: wer veranstaltet, wie läuft es vor Ort – nicht der Planungsstand.
_DUPLICATE_FIELDS = ("contact_name", "contact_email", "contact_phone", "organizer", "set_time", "load_in", "tech",
                     "public_title", "city", "location", "address", "tech_company")


def duplicate_gig(conn: sqlite3.Connection, gig_id: int, title: str | None = None, date_: str | None = None,
                  status: str = "anfrage") -> dict:
    src = get_gig(conn, gig_id)
    status = _check_status(status)
    cur = conn.execute(
        "INSERT INTO gigs (title, date, venue, status, notes) VALUES (?,?,?,?,?)",
        ((title or f"{src['title']} (Kopie)").strip(), _check_date(date_), src["venue"], status, ""),
    )
    new_id = cur.lastrowid
    _write_gig_fields(conn, new_id, {k: src[k] for k in _DUPLICATE_FIELDS if src[k]})
    if status == "bestaetigt":
        ensure_default_tasks(conn, new_id)
    id_map: dict[int, int] = {}
    for v in src["variants"]:
        nv = create_variant(conn, new_id, v["name"], v["fee"], copy_from_variant_id=v["id"])
        id_map[v["id"]] = nv["id"]
    conn.execute("UPDATE gigs SET active_variant_id = ? WHERE id = ?", (id_map[src["active_variant_id"]], new_id))
    return get_gig(conn, new_id)


# --------------------------------------------------------------------------- #
# Zu-/Absagen
# --------------------------------------------------------------------------- #


def _check_availability(v: str) -> str:
    if v not in AVAILABILITY:
        raise Invalid(f"status muss einer von {AVAILABILITY} sein, nicht {v!r}")
    return v


def availability_of(conn: sqlite3.Connection, gig_id: int) -> list[dict]:
    """Wer ist für diesen Gig gefragt und was hat er gesagt?

    Eingeplant = Person steht in der aktiven Variante; dazu kommen Angefragte ohne Posten
    (Vertretung, Aushilfe). Ohne gespeicherte Antwort gilt „pending" – außer für mich selbst („yes").
    """
    g = get_gig_row(conn, gig_id)
    planned: dict[int, dict] = {}
    if g["active_variant_id"]:
        for it in conn.execute(
                "SELECT musician_id, role FROM line_items WHERE variant_id = ? AND musician_id IS NOT NULL "
                "ORDER BY sort_order, id", (g["active_variant_id"],)):
            planned.setdefault(it["musician_id"], {"role": it["role"]})
    answers = {r["musician_id"]: dict(r) for r in conn.execute("SELECT * FROM availability WHERE gig_id = ?", (gig_id,))}
    ids = list(planned) + [mid for mid in answers if mid not in planned]
    if not ids:
        return []
    people = {r["id"]: dict(r) for r in conn.execute(
        f"SELECT id, name, role, is_self, phone, email FROM musicians WHERE id IN ({','.join('?' * len(ids))})", ids)}
    out = []
    for mid in ids:
        m, a = people[mid], answers.get(mid)
        out.append({
            "musician_id": mid, "name": m["name"], "role": planned.get(mid, {}).get("role") or m["role"],
            "is_self": bool(m["is_self"]), "planned": mid in planned,
            "status": a["status"] if a else ("yes" if m["is_self"] else "pending"),
            "note": a["note"] if a else "", "updated_at": a["updated_at"] if a else None,
            "phone": m["phone"], "email": m["email"],
        })
    return out


def open_slots(conn: sqlite3.Connection, gig: dict) -> int:
    """Musiker-Posten der aktiven Variante ohne Person (z. B. „Sax – unbesetzt")."""
    if not gig["active_variant_id"]:
        return 0
    return conn.execute("SELECT COUNT(*) FROM line_items WHERE variant_id = ? AND kind = 'musician' AND musician_id IS NULL",
                        (gig["active_variant_id"],)).fetchone()[0]


def availability_summary(rows: list[dict], unfilled: int = 0) -> dict:
    """Zählung über die Eingeplanten; Angefragte ohne Posten zählen extra.
    Komplett = alle Eingeplanten haben (ggf. mit Vorbehalt) zugesagt und kein Posten ist unbesetzt."""
    planned = [r for r in rows if r["planned"]]
    out = {k: sum(1 for r in planned if r["status"] == k) for k in AVAILABILITY}
    out["planned"] = len(planned)
    out["extra"] = sum(1 for r in rows if not r["planned"])
    out["open_slots"] = unfilled
    out["complete"] = bool(planned) and not unfilled and out["yes"] + out["maybe"] == len(planned)
    return out


_AV_LABEL = {"pending": "schwebend", "yes": "zugesagt", "maybe": "mit Vorbehalt", "no": "kann nicht"}


def set_availability(conn: sqlite3.Connection, gig_id: int, musician_id: int, status: str | None = None,
                     note: str | None = None) -> dict:
    """Antwort einer Person speichern (legt die Zeile bei Bedarf an – so lassen sich auch Vertretungen anfragen)."""
    get_gig_row(conn, gig_id)
    m = get_musician(conn, musician_id)
    row = conn.execute("SELECT * FROM availability WHERE gig_id = ? AND musician_id = ?", (gig_id, musician_id)).fetchone()
    new_status = _check_availability(status) if status else (row["status"] if row else "pending")
    new_note = (note if note is not None else (row["note"] if row else "")).strip()
    conn.execute(
        """INSERT INTO availability (gig_id, musician_id, status, note, updated_at)
           VALUES (?,?,?,?, datetime('now','localtime'))
           ON CONFLICT (gig_id, musician_id) DO UPDATE SET status = excluded.status, note = excluded.note,
                                                       updated_at = excluded.updated_at""",
        (gig_id, musician_id, new_status, new_note))
    if not row or row["status"] != new_status:
        log_event(conn, gig_id, None, "rsvp", f"{m['name']}: {_AV_LABEL[new_status]}" + (f" ({new_note})" if new_note else ""))
    _touch_gig(conn, gig_id)
    return next(r for r in availability_of(conn, gig_id) if r["musician_id"] == musician_id)


def remove_availability(conn: sqlite3.Connection, gig_id: int, musician_id: int) -> None:
    """Gespeicherte Antwort löschen (Angefragte ohne Posten verschwinden damit aus der Liste)."""
    conn.execute("DELETE FROM availability WHERE gig_id = ? AND musician_id = ?", (gig_id, musician_id))
    _touch_gig(conn, gig_id)


# --------------------------------------------------------------------------- #
# Checkliste
# --------------------------------------------------------------------------- #


def list_tasks(conn: sqlite3.Connection, gig_id: int) -> list[dict]:
    rows = conn.execute("SELECT * FROM gig_tasks WHERE gig_id = ? ORDER BY CASE phase WHEN 'vorbereitung' THEN 0 ELSE 1 END, "
                        "sort_order, id", (gig_id,))
    return [{**dict(r), "done": bool(r["done"])} for r in rows]


def get_task(conn: sqlite3.Connection, task_id: int) -> dict:
    r = conn.execute("SELECT * FROM gig_tasks WHERE id = ?", (task_id,)).fetchone()
    if r is None:
        raise NotFound(f"Aufgabe {task_id} nicht gefunden")
    return {**dict(r), "done": bool(r["done"])}


def ensure_default_tasks(conn: sqlite3.Connection, gig_id: int) -> list[dict]:
    """Standard-Checkliste anlegen, falls der Gig noch keine hat."""
    if not conn.execute("SELECT 1 FROM gig_tasks WHERE gig_id = ? LIMIT 1", (gig_id,)).fetchone():
        for order, (phase, label) in enumerate(DEFAULT_TASKS):
            conn.execute("INSERT INTO gig_tasks (gig_id, phase, label, sort_order) VALUES (?,?,?,?)",
                         (gig_id, phase, label, order))
    return list_tasks(conn, gig_id)


def create_task(conn: sqlite3.Connection, gig_id: int, data: dict) -> dict:
    get_gig_row(conn, gig_id)
    label = (data.get("label") or "").strip()
    if not label:
        raise Invalid("label fehlt")
    phase = data.get("phase") or "vorbereitung"
    if phase not in TASK_PHASES:
        raise Invalid(f"phase muss einer von {TASK_PHASES} sein")
    order = conn.execute("SELECT COALESCE(MAX(sort_order), -1) + 1 FROM gig_tasks WHERE gig_id = ?", (gig_id,)).fetchone()[0]
    cur = conn.execute("INSERT INTO gig_tasks (gig_id, phase, label, sort_order) VALUES (?,?,?,?)",
                       (gig_id, phase, label, order))
    _touch_gig(conn, gig_id)
    return get_task(conn, cur.lastrowid)


def update_task(conn: sqlite3.Connection, task_id: int, data: dict) -> dict:
    t = get_task(conn, task_id)
    if "label" in data:
        label = (data["label"] or "").strip()
        if not label:
            raise Invalid("label darf nicht leer sein")
        conn.execute("UPDATE gig_tasks SET label = ? WHERE id = ?", (label, task_id))
    if "phase" in data:
        if data["phase"] not in TASK_PHASES:
            raise Invalid(f"phase muss einer von {TASK_PHASES} sein")
        conn.execute("UPDATE gig_tasks SET phase = ? WHERE id = ?", (data["phase"], task_id))
    if "done" in data and bool(data["done"]) != t["done"]:
        done = bool(data["done"])
        conn.execute("UPDATE gig_tasks SET done = ?, done_at = CASE WHEN ? THEN datetime('now','localtime') END WHERE id = ?",
                     (1 if done else 0, 1 if done else 0, task_id))
        log_event(conn, t["gig_id"], None, "task", f"{t['label']}: {'erledigt' if done else 'wieder offen'}")
    _touch_gig(conn, t["gig_id"])
    return get_task(conn, task_id)


def delete_task(conn: sqlite3.Connection, task_id: int) -> None:
    t = get_task(conn, task_id)
    conn.execute("DELETE FROM gig_tasks WHERE id = ?", (task_id,))
    _touch_gig(conn, t["gig_id"])


# --------------------------------------------------------------------------- #
# Auswertung
# --------------------------------------------------------------------------- #


def open_payments(conn: sqlite3.Connection, gig_id: int | None = None) -> list[dict]:
    sql = """
        SELECT g.id AS gig_id, g.title AS gig_title, g.date AS gig_date, g.status AS gig_status,
               li.id AS item_id, li.kind, li.role, li.label, li.amount, li.info, li.invoice, li.paid,
               li.note, m.name AS musician_name, m.id AS musician_id, m.email, m.phone
        FROM line_items li
        JOIN variants v ON v.id = li.variant_id
        JOIN gigs g ON g.id = v.gig_id AND g.active_variant_id = v.id
        LEFT JOIN musicians m ON m.id = li.musician_id
        WHERE li.paid = 'open' AND li.amount > 0 AND g.status IN ('bestaetigt','abgerechnet')
    """
    vals: list = []
    if gig_id is not None:
        sql += " AND g.id = ?"
        vals.append(gig_id)
    sql += " ORDER BY COALESCE(g.date, '9999') DESC, li.sort_order"
    out = []
    for r in conn.execute(sql, vals):
        d = dict(r)
        d["who"] = d["musician_name"] or d["label"] or d["role"]
        out.append(d)
    return out


def stats(conn: sqlite3.Connection) -> dict:
    self_id = self_musician_id(conn)
    years: dict[int, dict] = {}
    for g in list_gigs(conn):
        if g["status"] not in COUNTING_STATUS:
            continue
        y = years.setdefault(g["year"], {"year": g["year"], "gigs": 0, "fee_total": 0, "rest_total": 0, "open_items": 0, "self_total": 0})
        t = g["totals"]
        y["gigs"] += 1
        y["fee_total"] += t["fee"]
        y["rest_total"] += t["rest"]
        y["open_items"] += t["items"] - t["paid_done"]
        if self_id is not None:
            y["self_total"] += conn.execute(
                "SELECT COALESCE(SUM(amount),0) FROM line_items WHERE variant_id = ? AND musician_id = ?",
                (g["active_variant_id"], self_id)).fetchone()[0]
    return {
        "self_musician_id": self_id,
        "years": sorted(years.values(), key=lambda x: x["year"]),
        "open_payments": open_payments(conn),
        "templates": list_gigs(conn, status="vorlage"),
    }


# --------------------------------------------------------------------------- #
# Ereignisse (Erinnerungen etc.)
# --------------------------------------------------------------------------- #


def log_event(conn: sqlite3.Connection, gig_id: int | None, item_id: int | None, kind: str, text: str) -> dict:
    cur = conn.execute("INSERT INTO events (gig_id, item_id, kind, text) VALUES (?,?,?,?)", (gig_id, item_id, kind, text))
    return dict(conn.execute("SELECT * FROM events WHERE id = ?", (cur.lastrowid,)).fetchone())


def list_events(conn: sqlite3.Connection, gig_id: int, limit: int = 50) -> list[dict]:
    return [dict(r) for r in conn.execute("SELECT * FROM events WHERE gig_id = ? ORDER BY ts DESC, id DESC LIMIT ?", (gig_id, limit))]
