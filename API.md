# Band Manager – API-Vertrag

Basis: `http://127.0.0.1:8019` (Zugriff von außen z. B. über Tailscale/Reverse-Proxy).
Alle `/api/*`-Routen: JSON, keine Auth (nur im privaten Netz erreichbar). `/mcp`: Bearer-Token.
Fehler: `{"detail": "…"}` mit 400/404.

## Enums

- **Flag** (`info`, `invoice`, `paid` je Posten): `"open"` | `"done"` | `"na"`
  – `open` = noch zu tun, `done` = erledigt, `na` = entfällt (z. B. Bandleader selbst, FOH ohne Gage).
- **GigStatus**: `"bewerbung"` | `"anfrage"` | `"angebot"` | `"bestaetigt"` | `"abgerechnet"` | `"abgesagt"` | `"vorlage"`
- **Phase** (aus dem Status abgeleitet, nur lesend):
  `"planung"` = bewerbung, anfrage, angebot (noch nicht fest) ·
  `"durchfuehrung"` = bestaetigt; `stage` ist `"vorbereitung"` bis zum Gig-Tag, danach `"abrechnung"` ·
  `"archiv"` = abgerechnet, abgesagt · `"vorlage"`
- **Availability** (Zu-/Absage einer Person für einen Gig): `"pending"` (angefragt, keine Antwort) | `"yes"` | `"maybe"` (mit Vorbehalt) | `"no"`
- **TaskPhase** (Checkliste): `"vorbereitung"` | `"abrechnung"`
- **ItemKind**: `"musician"` (Gage an eine Person) | `"cost"` (Nebenkosten: PA, Licht, Fotograf, Bandkasse …)

## Objekte

```jsonc
Musician {
  "id": 3, "name": "Ben",    // Spitzname/Rufname – wird überall angezeigt
  "first_name": "Ben", "last_name": "Example",   // voller Name für Abrechnung (optional)
  // Beim Schreiben (POST/PATCH) alternativ "full_name": "Ben Example" – wird in Vor-/Nachname
  // zerlegt und nur dort eingesetzt, wo first_name/last_name nicht selbst mitgeschickt werden.
  "role": "Bass", "default_fee": 180,
  "email": "", "phone": "", "iban": "", "notes": "", "active": true,
  "is_self": false,          // „das bin ich" (Bandleitung) – höchstens eine Person; ihre Posten haben immer info/invoice/paid = "na"
  "is_core": true,           // Hauptbesetzung – wird bei POST /api/gigs mit lineup="core" automatisch eingeplant
  "gig_count": 19            // nur lesend, Anzahl Gigs mit Posten dieser Person
}

LineItem {
  "id": 41, "variant_id": 7, "kind": "musician",
  "role": "Bass",            // bei kind=cost: Bezeichnung des Postens, z. B. "PA"
  "musician_id": 3,          // null bei cost oder noch unbesetzt
  "musician_name": "Ben",  // abgeleitet, null wenn unbesetzt
  "label": "",               // bei cost: wer/woher, z. B. "Verleih"
  "amount": 180,             // netto, ganze Euro (int)
  "info": "done", "invoice": "open", "paid": "open",
  "note": "600 EUR abgesprochen",
  "sort_order": 3
}

Totals {
  "fee": 2500,               // Gage der Variante
  "musicians": 2205,         // Summe kind=musician
  "costs": 280,              // Summe kind=cost
  "rest": 15,                // fee - musicians - costs (kann negativ sein)
  "items": 9,                // zählbare Posten: amount>0 und paid != "na"
  "info_done": 8, "invoice_done": 4, "paid_done": 5
}

Variant {
  "id": 7, "gig_id": 12, "name": "Volle Besetzung", "fee": 2500, "sort_order": 0,
  "items": [LineItem, …],    // nur im Gig-Detail
  "totals": Totals
}

Gig {                         // Detail
  "id": 12, "title": "Hochzeit Miller", "date": "2026-07-18" | null, "venue": "Hochzeit",
  "status": "bestaetigt", "notes": "…",
  "phase": "durchfuehrung", "stage": "vorbereitung" | "abrechnung" | null,
  // Planung / Rahmen (alles optional, Text; "" = leer)
  "date_note": "Fest 26.–30.05., Tag offen",     // wenn das Datum noch nicht fest ist
  "contact_name": "Ann Example", "contact_email": "", "contact_phone": "",
  "organizer": "Festverein Hillside e. V., Hauptstr. 1",   // Vertragspartner
  "source": "Bewerbung" ,                         // wie kam die Anfrage zustande
  "next_step": "Angebot schicken", "follow_up": "2027-01-15" | null,   // Wiedervorlage
  "doc_url": "https://…",                         // Link auf Vertrag/Dossier
  "cancel_reason": "",                            // bei Absage
  "set_time": "19:00–23:00", "load_in": "ab 17:00", "tech": "PA vom Veranstalter",
  "published": 1,            // 0 = nicht auf der Termin-Seite der Musiker
  "public_title": "Stadtfest", "city": "Bamberg", "location": "Marktplatz", "address": "",  // für Musiker sichtbar
  "tech_company": "",        // Technik-Firma, für Musiker sichtbar (ohne Preise); dazu Besetzung + Zusagen nur mit Rufnamen
  "availability": [Availability, …],
  "availability_summary": AvailabilitySummary,
  "tasks": [Task, …],
  "active_variant_id": 7,
  "created_at": "2026-09-12T15:00:00", "updated_at": "…",
  "variants": [Variant, …]   // sortiert nach sort_order; die aktive enthält die Status-Häkchen
}

GigListItem {                 // Liste
  "id": 12, "title": "Hochzeit Miller", "date": "2026-07-18" | null, "venue": "…", "status": "bestaetigt",
  "phase": "durchfuehrung", "stage": "vorbereitung",
  "year": 2026,               // aus date, sonst aus created_at
  "active_variant_id": 7, "variant_count": 2,
  "date_note": "", "next_step": "", "follow_up": null, "contact_name": "", "cancel_reason": "",
  "availability_summary": AvailabilitySummary,
  "tasks_summary": { "vorbereitung": {"done": 3, "total": 7}, "abrechnung": {"done": 0, "total": 3} },
  "totals": Totals            // der aktiven Variante
}

Availability {                // eine Zeile je Person, die für den Gig eingeplant oder angefragt ist
  "musician_id": 3, "name": "Ben", "role": "Bass",
  "status": "yes",            // Availability; ohne Eintrag "pending" (wer "das bin ich" ist: "yes")
  "note": "erst ab 20 Uhr", "updated_at": "…" | null,
  "planned": true,            // steht in der aktiven Variante (Posten); false = nur angefragt, z. B. Vertretung
  "is_self": false
}

AvailabilitySummary {         // über die eingeplanten Personen
  "yes": 6, "maybe": 1, "pending": 1, "no": 0, "planned": 8,
  "extra": 1,                 // zusätzlich angefragte (nicht eingeplante) Personen
  "complete": false           // alle Eingeplanten haben zugesagt
}

Task {                        // Checkliste
  "id": 5, "gig_id": 12, "phase": "vorbereitung", "label": "Vertrag verschickt",
  "done": true, "done_at": "2026-11-24 10:00:00" | null, "sort_order": 0
}
```

## Endpunkte

### Gigs
| Methode | Pfad | Body / Query | Antwort |
|---|---|---|---|
| GET | `/api/gigs` | `?year=2026&status=bestaetigt&phase=planung` (optional) | `[GigListItem]`, neueste zuerst |
| POST | `/api/gigs` | `{title, date?, venue?, status?="anfrage", fee?=0, notes?, template_gig_id?, lineup?, …Planungsfelder}` | `Gig` (201). Mit `template_gig_id`: Posten der aktiven Variante des Template-Gigs kopieren, alle Flags auf `open`, Beträge übernehmen. Mit `lineup="core"`: je aktivem Musiker mit `is_core` eine Zeile (Rolle, Standardgage). Sonst: Variante „Standard" mit leerer Postenliste. Bei `status="bestaetigt"` wird die Standard-Checkliste angelegt. |
| GET | `/api/gigs/{id}` | | `Gig` |
| PATCH | `/api/gigs/{id}` | `{title?, date?, venue?, status?, notes?, active_variant_id?, …Planungsfelder}` | `Gig`. Wechsel auf `bestaetigt` legt die Standard-Checkliste an (falls leer); Statuswechsel landen im Verlauf. |
| DELETE | `/api/gigs/{id}` | | 204 |
| POST | `/api/gigs/{id}/duplicate` | `{title?, date?, status?="anfrage"}` | `Gig` (201) – alle Varianten kopiert, Flags auf `open`; Kontakt/Veranstalter/Rahmen kopiert, Zusagen/Checkliste/nächster Schritt nicht |

### Zu- und Absagen
| Methode | Pfad | Body | Antwort |
|---|---|---|---|
| PUT | `/api/gigs/{id}/availability/{musician_id}` | `{status?, note?}` | `Gig`. Legt die Zeile an oder ändert sie; Statuswechsel landen im Verlauf. Wer nicht eingeplant ist, gilt als „angefragt“ (`planned=false`). |
| DELETE | `/api/gigs/{id}/availability/{musician_id}` | | `Gig` |

### Checkliste
| POST | `/api/gigs/{id}/tasks` | `{label, phase?="vorbereitung"}` | `Task` (201) |
| POST | `/api/gigs/{id}/tasks/defaults` | | `[Task]` – Standardpunkte, nur wenn der Gig noch keine hat |
| PATCH | `/api/tasks/{id}` | `{label?, done?, phase?}` | `Task` |
| DELETE | `/api/tasks/{id}` | | 204 |

### Varianten (Budget-Szenarien eines Gigs)
| POST | `/api/gigs/{id}/variants` | `{name, fee, copy_from_variant_id?}` | `Variant` (201); mit copy: Posten (Rolle, Musiker, Betrag) kopieren, Flags `open` |
| PATCH | `/api/variants/{id}` | `{name?, fee?}` | `Variant` |
| DELETE | `/api/variants/{id}` | | 204; 400 wenn letzte Variante oder aktive Variante |

### Posten
| POST | `/api/variants/{id}/items` | `{kind, role, musician_id?, label?, amount=0, note?, info?, invoice?, paid?}` | `LineItem` (201), sort_order = ans Ende |
| PATCH | `/api/items/{id}` | beliebige Felder aus LineItem außer id/variant_id | `LineItem` |
| DELETE | `/api/items/{id}` | | 204 |
| POST | `/api/variants/{id}/items/reorder` | `{item_ids: [41, 42, …]}` | `[LineItem]` |

### Musiker
| GET | `/api/musicians` | `?all=true` zeigt auch inaktive | `[Musician]` sortiert nach Name |
| POST | `/api/musicians` | `{name, role?, default_fee?, email?, phone?, iban?, notes?}` | `Musician` (201) |
| PATCH | `/api/musicians/{id}` | Felder | `Musician` |
| DELETE | `/api/musicians/{id}` | | 204 – setzt `active=false` (Historie bleibt) |

### Auswertung
`GET /api/stats` →
```jsonc
{
  "self_musician_id": 1,                                                                         // null, wenn niemand als „das bin ich" markiert ist
  "years": [ { "year": 2025, "gigs": 4, "fee_total": 8750, "self_total": 1150, "rest_total": 20, "open_items": 1 }, … ],  // nur status bestaetigt|abgerechnet; self_total = Summe eigener Posten
  "open_payments": [ { "gig_id": 12, "gig_title": "Hochzeit Miller", "gig_date": "2026-07-18",
                       "item_id": 41, "who": "Ben", "role": "Bass", "amount": 190,
                       "info": "done", "invoice": "open" }, … ],                                  // paid == "open", amount > 0, gig bestaetigt|abgerechnet
  "templates": [ GigListItem, … ]                                                                // status == "vorlage"
}
```

### Sonstiges
- `GET /api/config` → `{"app_name":"Band Manager","band_name":"…","initials":"…","public_enabled":true}` (aus Env, fürs Branding im Frontend)

### Termine für Musiker
Ein statischer Spiegel (Seite + drei ICS-Abos) unter einem geheimen Pfad, siehe README „Shared gig calendar“.
Veröffentlicht werden nur `date`/`date_note`, der Status (fix/anfrage/bewerbung/abgesagt) sowie
`public_title`, `city`, `location`, `address`, `tech_company` und die Besetzung mit Zusagen (Rolle + Rufname/Spitzname) – und nur für Gigs mit `published = 1`.
- `GET /api/public` → `{enabled, page_url, feeds:[{key,label,url,webcal}], stand, count, upcoming, hidden, push, warnings:[{id,title,missing}]}`
- `POST /api/public/rotate` → neuer geheimer Pfad (alter Link + Abos sterben beim nächsten Upload)
- `GET /api/public/preview` → die Musiker-Seite als HTML (lokal, zum Prüfen)
- `GET /api/health` → `{"status":"ok","gigs":19}`
- `GET /` liefert die PWA (`web/index.html`), statische Dateien darunter.
