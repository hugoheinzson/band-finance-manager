"""SQLite-Zugriff für den Band Manager.

Eine Datei, kein ORM: das Schema ist klein (Musiker, Gigs, Varianten, Posten)
und ändert sich selten. Migrationen laufen über `schema_version`.
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

DB_PATH = Path(os.getenv("BANDMANAGER_DB", Path.home() / "band-manager-data" / "band-manager.db"))

FLAGS = ("open", "done", "na")
# Lebenslauf eines Gigs: Planung (bewerbung → anfrage → angebot) → Durchführung (bestaetigt)
# → Archiv (abgerechnet | abgesagt). „vorlage" steht außerhalb.
GIG_STATUS = ("vorlage", "bewerbung", "anfrage", "angebot", "bestaetigt", "abgerechnet", "abgesagt")
PHASE_OF_STATUS = {
    "bewerbung": "planung", "anfrage": "planung", "angebot": "planung",
    "bestaetigt": "durchfuehrung",
    "abgerechnet": "archiv", "abgesagt": "archiv",
    "vorlage": "vorlage",
}
PHASES = ("planung", "durchfuehrung", "archiv", "vorlage")
ITEM_KINDS = ("musician", "cost")
# Nur diese Status zählen als „gespielt/geplant" für Auswertungen und offene Zahlungen
COUNTING_STATUS = ("bestaetigt", "abgerechnet")
# Rückmeldung einer Person zu einem Gig-Termin
AVAILABILITY = ("pending", "yes", "maybe", "no")
TASK_PHASES = ("vorbereitung", "abrechnung")

SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL);

CREATE TABLE IF NOT EXISTS musicians (
    id          INTEGER PRIMARY KEY,
    name        TEXT NOT NULL UNIQUE COLLATE NOCASE, -- Spitzname/Rufname, wird überall angezeigt
    first_name  TEXT NOT NULL DEFAULT '',            -- voller Name für Abrechnung/Rechnungen
    last_name   TEXT NOT NULL DEFAULT '',
    role        TEXT NOT NULL DEFAULT '',
    default_fee INTEGER NOT NULL DEFAULT 0,
    email       TEXT NOT NULL DEFAULT '',
    phone       TEXT NOT NULL DEFAULT '',
    iban        TEXT NOT NULL DEFAULT '',
    notes       TEXT NOT NULL DEFAULT '',
    active      INTEGER NOT NULL DEFAULT 1,
    is_self     INTEGER NOT NULL DEFAULT 0,      -- „das bin ich" (Bandleitung): keine Häkchen, eigener Anteil in der Statistik
    is_core     INTEGER NOT NULL DEFAULT 0,      -- Hauptbesetzung: wird bei „neuer Gig mit Standardbesetzung" automatisch eingeplant
    created_at  TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

CREATE TABLE IF NOT EXISTS gigs (
    id                INTEGER PRIMARY KEY,
    title             TEXT NOT NULL,
    date              TEXT,                     -- ISO yyyy-mm-dd oder NULL
    venue             TEXT NOT NULL DEFAULT '',
    status            TEXT NOT NULL DEFAULT 'anfrage', -- siehe GIG_STATUS, Prüfung in service.py
    notes             TEXT NOT NULL DEFAULT '',
    active_variant_id INTEGER,
    -- Planung: mit wem, woher, was als Nächstes
    date_note         TEXT NOT NULL DEFAULT '',  -- Termin unscharf, z. B. „Fest 26.–30.05., Tag offen"
    contact_name      TEXT NOT NULL DEFAULT '',
    contact_email     TEXT NOT NULL DEFAULT '',
    contact_phone     TEXT NOT NULL DEFAULT '',
    organizer         TEXT NOT NULL DEFAULT '',  -- Veranstalter / Vertragspartner mit Adresse
    source            TEXT NOT NULL DEFAULT '',  -- Bewerbung, direkte Anfrage, Empfehlung über …
    next_step         TEXT NOT NULL DEFAULT '',
    follow_up         TEXT,                      -- Wiedervorlage yyyy-mm-dd
    doc_url           TEXT NOT NULL DEFAULT '',  -- Link zum ausführlichen Dossier (Notizbuch, Wiki …)
    cancel_reason     TEXT NOT NULL DEFAULT '',
    -- Durchführung: Rahmen vor Ort
    set_time          TEXT NOT NULL DEFAULT '',  -- Spielzeit
    load_in           TEXT NOT NULL DEFAULT '',  -- Aufbau / Soundcheck
    tech              TEXT NOT NULL DEFAULT '',  -- wer stellt PA, Licht, Bühne, FOH
    -- Für Musiker: was auf der geteilten Termin-Seite / im Kalender-Abo erscheint (siehe public_feed.py)
    published         INTEGER NOT NULL DEFAULT 1, -- 0 = nicht veröffentlichen
    public_title      TEXT NOT NULL DEFAULT '',  -- Art / Beschreibung, z. B. „Pfingstweinfest“ (nie den internen Titel zeigen)
    city              TEXT NOT NULL DEFAULT '',  -- Ort
    location          TEXT NOT NULL DEFAULT '',  -- Location, z. B. „Weingut am Berg“
    address           TEXT NOT NULL DEFAULT '',  -- Adresse der Location
    tech_company      TEXT NOT NULL DEFAULT '',  -- Technik-Firma / Verleih (für Musiker sichtbar, ohne Preise)
    created_at        TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    updated_at        TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

CREATE TABLE IF NOT EXISTS variants (
    id         INTEGER PRIMARY KEY,
    gig_id     INTEGER NOT NULL REFERENCES gigs(id) ON DELETE CASCADE,
    name       TEXT NOT NULL DEFAULT 'Standard',
    fee        INTEGER NOT NULL DEFAULT 0,      -- Gage netto, ganze Euro
    sort_order INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS line_items (
    id          INTEGER PRIMARY KEY,
    variant_id  INTEGER NOT NULL REFERENCES variants(id) ON DELETE CASCADE,
    kind        TEXT NOT NULL DEFAULT 'musician' CHECK (kind IN ('musician','cost')),
    role        TEXT NOT NULL DEFAULT '',
    musician_id INTEGER REFERENCES musicians(id) ON DELETE SET NULL,
    label       TEXT NOT NULL DEFAULT '',
    amount      INTEGER NOT NULL DEFAULT 0,
    info        TEXT NOT NULL DEFAULT 'open' CHECK (info IN ('open','done','na')),
    invoice     TEXT NOT NULL DEFAULT 'open' CHECK (invoice IN ('open','done','na')),
    paid        TEXT NOT NULL DEFAULT 'open' CHECK (paid IN ('open','done','na')),
    note        TEXT NOT NULL DEFAULT '',
    sort_order  INTEGER NOT NULL DEFAULT 0
);

-- Protokoll: wann wurde wer worüber informiert / erinnert (für MCP-Erinnerungen)
CREATE TABLE IF NOT EXISTS events (
    id       INTEGER PRIMARY KEY,
    gig_id   INTEGER REFERENCES gigs(id) ON DELETE CASCADE,
    item_id  INTEGER REFERENCES line_items(id) ON DELETE SET NULL,
    ts       TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    kind     TEXT NOT NULL,                     -- reminder | status | note
    text     TEXT NOT NULL DEFAULT ''
);

-- Zu-/Absagen: eine Zeile je Gig und Person (unabhängig von Varianten, auch für Vertretungen)
CREATE TABLE IF NOT EXISTS availability (
    gig_id      INTEGER NOT NULL REFERENCES gigs(id) ON DELETE CASCADE,
    musician_id INTEGER NOT NULL REFERENCES musicians(id) ON DELETE CASCADE,
    status      TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','yes','maybe','no')),
    note        TEXT NOT NULL DEFAULT '',
    updated_at  TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    PRIMARY KEY (gig_id, musician_id)
);

-- Checkliste der Durchführung (Vertrag, Technik, Rechnung an Veranstalter …)
CREATE TABLE IF NOT EXISTS gig_tasks (
    id         INTEGER PRIMARY KEY,
    gig_id     INTEGER NOT NULL REFERENCES gigs(id) ON DELETE CASCADE,
    phase      TEXT NOT NULL DEFAULT 'vorbereitung' CHECK (phase IN ('vorbereitung','abrechnung')),
    label      TEXT NOT NULL,
    done       INTEGER NOT NULL DEFAULT 0,
    done_at    TEXT,
    sort_order INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_tasks_gig ON gig_tasks(gig_id);
CREATE INDEX IF NOT EXISTS idx_variants_gig ON variants(gig_id);
CREATE INDEX IF NOT EXISTS idx_items_variant ON line_items(variant_id);
CREATE INDEX IF NOT EXISTS idx_items_musician ON line_items(musician_id);
CREATE INDEX IF NOT EXISTS idx_events_gig ON events(gig_id);
"""

SCHEMA_VERSION = 7

# Neues gigs-Schema für die Migration 4 → 5 (CHECK auf status entfällt, neue Spalten).
GIGS_TABLE_V5 = """CREATE TABLE gigs_new (
    id                INTEGER PRIMARY KEY,
    title             TEXT NOT NULL,
    date              TEXT,                     -- ISO yyyy-mm-dd oder NULL
    venue             TEXT NOT NULL DEFAULT '',
    status            TEXT NOT NULL DEFAULT 'anfrage', -- siehe GIG_STATUS, Prüfung in service.py
    notes             TEXT NOT NULL DEFAULT '',
    active_variant_id INTEGER,
    -- Planung: mit wem, woher, was als Nächstes
    date_note         TEXT NOT NULL DEFAULT '',  -- Termin unscharf, z. B. „Fest 26.–30.05., Tag offen"
    contact_name      TEXT NOT NULL DEFAULT '',
    contact_email     TEXT NOT NULL DEFAULT '',
    contact_phone     TEXT NOT NULL DEFAULT '',
    organizer         TEXT NOT NULL DEFAULT '',  -- Veranstalter / Vertragspartner mit Adresse
    source            TEXT NOT NULL DEFAULT '',  -- Bewerbung, direkte Anfrage, Empfehlung über …
    next_step         TEXT NOT NULL DEFAULT '',
    follow_up         TEXT,                      -- Wiedervorlage yyyy-mm-dd
    doc_url           TEXT NOT NULL DEFAULT '',  -- Link zum ausführlichen Dossier (Notizbuch, Wiki …)
    cancel_reason     TEXT NOT NULL DEFAULT '',
    -- Durchführung: Rahmen vor Ort
    set_time          TEXT NOT NULL DEFAULT '',  -- Spielzeit
    load_in           TEXT NOT NULL DEFAULT '',  -- Aufbau / Soundcheck
    tech              TEXT NOT NULL DEFAULT '',  -- wer stellt PA, Licht, Bühne, FOH
    created_at        TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    updated_at        TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);
"""
_GIGS_V4_COLUMNS = "id, title, date, venue, status, notes, active_variant_id, created_at, updated_at"

# Migrationen von Version n → n+1 (nur für bestehende Datenbanken; neue bekommen sofort das volle Schema)
MIGRATIONS = {
    1: ["ALTER TABLE musicians ADD COLUMN is_self INTEGER NOT NULL DEFAULT 0"],
    2: ["ALTER TABLE musicians ADD COLUMN is_core INTEGER NOT NULL DEFAULT 0"],
    3: ["ALTER TABLE musicians ADD COLUMN first_name TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE musicians ADD COLUMN last_name TEXT NOT NULL DEFAULT ''"],
    5: ["ALTER TABLE gigs ADD COLUMN published INTEGER NOT NULL DEFAULT 1",
        "ALTER TABLE gigs ADD COLUMN public_title TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE gigs ADD COLUMN city TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE gigs ADD COLUMN location TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE gigs ADD COLUMN address TEXT NOT NULL DEFAULT ''"],
    6: ["ALTER TABLE gigs ADD COLUMN tech_company TEXT NOT NULL DEFAULT ''"],
}


# Standard-Checkliste, sobald ein Gig fest ist (Status „bestaetigt").
DEFAULT_TASKS = (
    ("vorbereitung", "Vertrag verschickt"),
    ("vorbereitung", "Vertrag unterschrieben zurück"),
    ("vorbereitung", "Technik geklärt (PA, Licht, FOH)"),
    ("vorbereitung", "Technical Rider verschickt"),
    ("vorbereitung", "Ablauf geklärt (Spielzeit, Aufbau, Catering, Parken)"),
    ("vorbereitung", "Termin auf der Website"),
    ("vorbereitung", "Setlist steht"),
    ("abrechnung", "Rechnung an Veranstalter gestellt"),
    ("abrechnung", "Gage eingegangen"),
    ("abrechnung", "Vertrag und Belege abgelegt"),
)


def connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def init_db() -> None:
    with tx() as conn:
        conn.executescript(SCHEMA)
        row = conn.execute("SELECT version FROM schema_version").fetchone()
        if row is None:
            conn.execute("INSERT INTO schema_version (version) VALUES (?)", (SCHEMA_VERSION,))
            return
        version = row["version"]
        while version < SCHEMA_VERSION:
            if version == 4:
                conn.commit()
                _rebuild_gigs_v5(conn)
            else:
                for stmt in MIGRATIONS[version]:
                    conn.execute(stmt)
            version += 1
            conn.execute("UPDATE schema_version SET version = ?", (version,))


def _rebuild_gigs_v5(conn: sqlite3.Connection) -> None:
    """gigs-Tabelle neu bauen (SQLite kann CHECK-Constraints nicht ändern).

    Ablauf nach https://sqlite.org/lang_altertable.html#otheralter: Fremdschlüssel aus,
    neue Tabelle, Daten kopieren, alte weg, umbenennen, Fremdschlüssel prüfen.
    Ohne `foreign_keys = OFF` würde DROP TABLE die Varianten per CASCADE mitlöschen.
    Bestätigte, noch anstehende Gigs bekommen die Standard-Checkliste.
    """
    iso = conn.isolation_level
    conn.isolation_level = None  # Transaktion selbst steuern
    conn.execute("PRAGMA foreign_keys = OFF")
    try:
        conn.execute("BEGIN")
        conn.execute(GIGS_TABLE_V5)
        conn.execute(f"INSERT INTO gigs_new ({_GIGS_V4_COLUMNS}) SELECT {_GIGS_V4_COLUMNS} FROM gigs")
        conn.execute("DROP TABLE gigs")
        conn.execute("ALTER TABLE gigs_new RENAME TO gigs")
        bad = conn.execute("PRAGMA foreign_key_check").fetchall()
        if bad:
            raise RuntimeError(f"Fremdschlüssel nach dem Umbau verletzt: {[tuple(r) for r in bad][:5]}")
        upcoming = conn.execute(
            "SELECT id FROM gigs WHERE status = 'bestaetigt' AND (date IS NULL OR date >= date('now','localtime'))").fetchall()
        for r in upcoming:
            for order, (phase, label) in enumerate(DEFAULT_TASKS):
                conn.execute("INSERT INTO gig_tasks (gig_id, phase, label, sort_order) VALUES (?,?,?,?)",
                             (r["id"], phase, label, order))
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.isolation_level = iso


@contextmanager
def tx() -> Iterator[sqlite3.Connection]:
    """Eine Transaktion pro Request/Tool-Aufruf. Commit bei Erfolg, Rollback bei Fehler."""
    conn = connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
