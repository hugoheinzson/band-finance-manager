"""End-to-End-Smoke-Test gegen einen laufenden Server (REST + MCP).

    BANDMANAGER_API_TOKEN=… uv run python scripts/smoke_test.py [http://127.0.0.1:8019]

Legt einen Test-Gig an, spielt die Schreibpfade durch und räumt wieder auf.
Bricht mit AssertionError ab, sobald etwas nicht stimmt.
"""

from __future__ import annotations

import asyncio
import os
import sys

import httpx
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8019"
TOKEN = os.environ.get("BANDMANAGER_API_TOKEN", "")


def rest() -> None:
    c = httpx.Client(base_url=BASE, timeout=10)
    assert c.get("/api/health").json()["status"] == "ok"
    musicians = c.get("/api/musicians").json()
    assert musicians, "keine Musiker – erst importieren oder anlegen"
    m = musicians[0]

    # Gig anlegen (leer), Posten, Häkchen
    g = c.post("/api/gigs", json={"title": "Smoke-Test", "date": "2030-01-01", "fee": 1000, "venue": "Test"}).json()
    gid, vid = g["id"], g["active_variant_id"]
    assert g["status"] == "anfrage" and g["phase"] == "planung" and len(g["variants"]) == 1
    it = c.post(f"/api/variants/{vid}/items", json={"kind": "musician", "role": "Bass", "musician_id": m["id"], "amount": 200}).json()
    cost = c.post(f"/api/variants/{vid}/items", json={"kind": "cost", "role": "PA", "label": "Verleih", "amount": 300}).json()
    g = c.get(f"/api/gigs/{gid}").json()
    t = g["variants"][0]["totals"]
    assert (t["musicians"], t["costs"], t["rest"], t["items"]) == (200, 300, 500, 2), t
    it = c.patch(f"/api/items/{it['id']}", json={"paid": "done", "invoice": "done"}).json()
    assert it["paid"] == "done" and it["musician_name"] == m["name"]
    assert c.patch(f"/api/items/{it['id']}", json={"paid": "kaputt"}).status_code == 400
    assert c.patch(f"/api/items/{cost['id']}", json={"paid": "na"}).json()["paid"] == "na"
    t = c.get(f"/api/gigs/{gid}").json()["variants"][0]["totals"]
    assert (t["items"], t["paid_done"]) == (1, 1), t

    # Variante kopieren, aktivieren, löschen
    v2 = c.post(f"/api/gigs/{gid}/variants", json={"name": "Klein", "fee": 700, "copy_from_variant_id": vid}).json()
    assert len(v2["items"]) == 2 and all(i["paid"] in ("open", "na") for i in v2["items"]), "Flags müssen zurückgesetzt sein"
    assert c.delete(f"/api/variants/{vid}").status_code == 400, "aktive Variante darf nicht löschbar sein"
    # Planung: Felder, Phase, Zu-/Absagen (auch für nicht eingeplante Personen)
    g = c.patch(f"/api/gigs/{gid}", json={"contact_name": "Ann Example", "next_step": "Angebot schicken",
                                          "follow_up": "2029-12-01", "status": "angebot"}).json()
    assert (g["contact_name"], g["follow_up"], g["phase"]) == ("Ann Example", "2029-12-01", "planung"), g
    assert c.patch(f"/api/gigs/{gid}", json={"follow_up": "kein-datum"}).status_code == 400
    assert any(x["id"] == gid for x in c.get("/api/gigs?phase=planung").json())
    assert c.get("/api/gigs?phase=quatsch").status_code == 400
    av = c.put(f"/api/gigs/{gid}/availability/{m['id']}", json={"status": "maybe", "note": "Vertretung möglich"}).json()
    assert (av["status"], av["planned"], av["note"]) == ("maybe", True, "Vertretung möglich"), av
    assert c.put(f"/api/gigs/{gid}/availability/{m['id']}", json={"status": "kaputt"}).status_code == 400
    other = next((x for x in musicians if x["id"] != m["id"]), None)
    if other:
        av = c.put(f"/api/gigs/{gid}/availability/{other['id']}", json={"status": "pending"}).json()
        assert av["planned"] is False, "nicht eingeplante Person = angefragt"
        assert c.delete(f"/api/gigs/{gid}/availability/{other['id']}").status_code == 204
    g = c.get(f"/api/gigs/{gid}").json()
    assert g["availability_summary"]["maybe"] == 1 and g["availability_summary"]["extra"] == 0, g["availability_summary"]
    assert g["availability_summary"]["complete"] is True, g["availability_summary"]
    gap = c.post(f"/api/variants/{vid}/items", json={"kind": "musician", "role": "Sax"}).json()
    s2 = c.get(f"/api/gigs/{gid}").json()["availability_summary"]
    assert s2["open_slots"] == 1 and s2["complete"] is False, "unbesetzter Posten = nicht komplett"
    c.delete(f"/api/items/{gap['id']}")

    # Durchführung: bestätigt → Standard-Checkliste
    g = c.patch(f"/api/gigs/{gid}", json={"active_variant_id": v2["id"], "status": "bestaetigt"}).json()
    assert g["active_variant_id"] == v2["id"] and g["phase"] == "durchfuehrung" and g["stage"] == "vorbereitung"
    assert len(g["tasks"]) >= 5 and not any(t["done"] for t in g["tasks"]), g["tasks"]
    t0 = c.patch(f"/api/tasks/{g['tasks'][0]['id']}", json={"done": True}).json()
    assert t0["done"] is True and t0["done_at"]
    extra = c.post(f"/api/gigs/{gid}/tasks", json={"label": "Fotograf buchen"}).json()
    assert c.delete(f"/api/tasks/{extra['id']}").status_code == 204
    assert len(c.post(f"/api/gigs/{gid}/tasks/defaults").json()) == len(g["tasks"]), "Defaults nicht doppelt anlegen"
    assert any(e["kind"] == "rsvp" for e in c.get(f"/api/gigs/{gid}/events").json())
    assert c.delete(f"/api/variants/{vid}").status_code == 204
    lst = [x for x in c.get("/api/gigs?year=2030").json() if x["id"] == gid][0]
    assert lst["totals"]["fee"] == 700 and lst["variant_count"] == 1

    # offene Zahlungen sehen den Posten (bestaetigt, paid=open)
    op = c.get("/api/stats").json()["open_payments"]
    assert any(o["gig_id"] == gid and o["who"] == m["name"] for o in op), "Posten fehlt in open_payments"

    # Duplizieren + aus Vorlage anlegen
    d = c.post(f"/api/gigs/{gid}/duplicate", json={"title": "Smoke-Kopie"}).json()
    assert d["status"] == "anfrage" and d["variants"][0]["items"][0]["paid"] in ("open", "na")
    assert d["contact_name"] == "Ann Example" and d["next_step"] == "", "Kontakt mitnehmen, Planungsstand nicht"
    f = c.post("/api/gigs", json={"title": "Smoke-Vorlage", "fee": 900, "template_gig_id": gid}).json()
    assert len(f["variants"][0]["items"]) == 2

    # „Das bin ich": eigene Posten bekommen automatisch na/na/na, Statistik zählt „Mein Anteil"
    prev_self = next((x["id"] for x in c.get("/api/musicians?all=true").json() if x.get("is_self")), None)
    # DELETE deaktiviert nur – einen Rest aus einem früheren Lauf wiederverwenden, sonst neu anlegen
    old = next((x["id"] for x in c.get("/api/musicians?all=true").json() if x["name"] == "Smoke Self"), None)
    body = {"name": "Smoke Self", "is_self": True, "first_name": "Smoke", "last_name": "Tester", "active": True}
    me = (c.patch(f"/api/musicians/{old}", json=body) if old else c.post("/api/musicians", json=body)).json()
    assert me["is_self"] is True and me["last_name"] == "Tester"
    # full_name wird in Vor-/Nachname zerlegt, explizite Einzelfelder haben Vorrang
    me = c.patch(f"/api/musicians/{me['id']}", json={"full_name": "Dr. Smoke von Tester"}).json()
    assert (me["first_name"], me["last_name"]) == ("Dr. Smoke", "von Tester"), me
    me = c.patch(f"/api/musicians/{me['id']}", json={"full_name": "Smoke Tester", "last_name": "Tester"}).json()
    assert (me["first_name"], me["last_name"]) == ("Smoke", "Tester"), me
    mine = c.post(f"/api/variants/{v2['id']}/items", json={"kind": "musician", "role": "Keys", "musician_id": me["id"], "amount": 250}).json()
    assert (mine["info"], mine["invoice"], mine["paid"]) == ("na", "na", "na"), mine
    assert c.patch(f"/api/items/{mine['id']}", json={"paid": "done"}).json()["paid"] == "na", "eigene Zeile muss na bleiben"
    yr = [y for y in c.get("/api/stats").json()["years"] if y["year"] == 2030]
    assert yr and yr[0]["self_total"] == 250, yr
    assert c.patch(f"/api/items/{mine['id']}", json={"musician_id": m["id"]}).json()["paid"] == "open", "nach Wechsel weg von mir wieder offen"
    # Hauptbesetzung: create_gig(lineup=core) plant alle is_core-Musiker mit Rolle + Standardgage ein
    me = c.patch(f"/api/musicians/{me['id']}", json={"is_core": True, "role": "Keys", "default_fee": 300}).json()
    assert me["is_core"] is True
    cg = c.post("/api/gigs", json={"title": "Smoke-Core", "fee": 1500, "lineup": "core"}).json()
    core_items = cg["variants"][0]["items"]
    mine_core = [i for i in core_items if i["musician_id"] == me["id"]]
    assert mine_core and mine_core[0]["amount"] == 300 and mine_core[0]["role"] == "Keys", core_items
    assert c.post("/api/gigs", json={"title": "x", "fee": 1, "lineup": "foo"}).status_code == 400
    assert c.delete(f"/api/gigs/{cg['id']}").status_code == 204
    c.patch(f"/api/musicians/{me['id']}", json={"is_core": False})
    if prev_self is not None:
        c.patch(f"/api/musicians/{prev_self}", json={"is_self": True})  # ursprüngliche Markierung zurück
    else:
        c.patch(f"/api/musicians/{me['id']}", json={"is_self": False})
    c.delete(f"/api/musicians/{me['id']}")

    for x in (gid, d["id"], f["id"]):
        assert c.delete(f"/api/gigs/{x}").status_code == 204
    assert c.get(f"/api/gigs/{gid}").status_code == 404
    print("REST ok")


async def mcp() -> None:
    headers = {"Authorization": f"Bearer {TOKEN}"} if TOKEN else {}
    async with Client(StreamableHttpTransport(f"{BASE}/mcp", headers=headers)) as client:
        tools = {t.name for t in await client.list_tools()}
        expected = {"list_gigs", "get_gig", "open_payments", "list_musicians", "stats", "create_gig", "update_gig",
                    "set_line", "remove_line", "mark", "upsert_musician", "reminder_targets", "log_reminder", "gig_history",
                    "pipeline", "availability", "set_availability", "record_poll", "checklist"}
        assert expected <= tools, expected - tools

        r = await client.call_tool("upsert_musician", {"name": "Smoke Tester", "role": "Kazoo", "default_fee": 42, "email": "x@example.org"})
        assert "Smoke Tester" in r.data
        r = await client.call_tool("create_gig", {"title": "Smoke-MCP", "fee": 500, "date_iso": "2030-02-02", "lineup": "",
                                                  "status": "anfrage", "contact_name": "Ann Example",
                                                  "next_step": "Angebot schicken", "follow_up_iso": "2020-01-01"})
        assert "Smoke-MCP" in r.data and "Ann Example" in r.data
        r = await client.call_tool("set_line", {"gig": "Smoke-MCP", "role": "Kazoo", "musician": "Smoke Tester"})
        assert "42 €" in r.data and "Rest jetzt 458 €" in r.data, r.data
        r = await client.call_tool("pipeline", {})
        assert "Fällig" in r.data and "Smoke-MCP" in r.data, r.data
        r = await client.call_tool("reminder_targets", {"gig": "Smoke-MCP", "what": "availability"})
        assert "Smoke Tester" in r.data and "kannst du" in r.data, r.data
        r = await client.call_tool("set_availability", {"gig": "Smoke-MCP", "who": "Smoke Tester", "status": "vorbehalt", "note": "Oper?"})
        assert "mit Vorbehalt" in r.data and "Oper?" in r.data, r.data
        r = await client.call_tool("record_poll", {"gig": "Smoke-MCP", "yes": "Smoke Tester", "note": "Umfrage"})
        assert "✅" in r.data, r.data
        r = await client.call_tool("availability", {"gig": "Smoke-MCP"})
        assert "1/1" in r.data, r.data
        r = await client.call_tool("update_gig", {"gig": "Smoke-MCP", "next_step": "-", "follow_up_iso": "-"})
        assert "Nächster Schritt" not in r.data and "Wiedervorlage" not in r.data, r.data
        r = await client.call_tool("set_line", {"gig": "Smoke-MCP", "role": "PA", "amount": 100, "kind": "cost"})
        assert "Rest jetzt 358 €" in r.data, r.data
        r = await client.call_tool("update_gig", {"gig": "Smoke-MCP", "status": "bestaetigt", "set_time": "19–23 Uhr"})
        assert "Checkliste" in r.data and "Spielzeit: 19–23 Uhr" in r.data, r.data
        r = await client.call_tool("checklist", {"gig": "Smoke-MCP", "task": "vertrag verschickt"})
        assert "☑ Vertrag verschickt" in r.data, r.data
        r = await client.call_tool("checklist", {"gig": "Smoke-MCP", "task": "Bus mieten", "done": False})
        assert "Neuer Punkt" in r.data and "☐ Bus mieten" in r.data, r.data
        r = await client.call_tool("reminder_targets", {"gig": "Smoke-MCP", "what": "info"})
        assert "Smoke Tester" in r.data and "x@example.org" in r.data
        r = await client.call_tool("log_reminder", {"gig": "Smoke-MCP", "who": "Smoke Tester", "channel": "mail", "mark_informed": True})
        assert "info=done" in r.data
        r = await client.call_tool("open_payments", {"gig": "Smoke-MCP"})
        assert "Smoke Tester" in r.data
        r = await client.call_tool("mark", {"gig": "Smoke-MCP", "who": "alle", "invoice": "done", "paid": "done"})
        r = await client.call_tool("open_payments", {"gig": "Smoke-MCP"})
        assert "Alles ausgezahlt" in r.data, r.data
        r = await client.call_tool("gig_history", {"gig": "Smoke-MCP"})
        assert "erinnert" in r.data
        r = await client.call_tool("remove_line", {"gig": "Smoke-MCP", "role": "PA"})
        assert "entfernt" in r.data
        # Aufräumen über REST
        with httpx.Client(base_url=BASE) as c:
            gid = [g for g in c.get("/api/gigs?year=2030").json() if g["title"] == "Smoke-MCP"][0]["id"]
            c.delete(f"/api/gigs/{gid}")
            mid = [m for m in c.get("/api/musicians?all=true").json() if m["name"] == "Smoke Tester"][0]["id"]
            c.delete(f"/api/musicians/{mid}")  # deaktiviert nur; der nächste Lauf reaktiviert per upsert
    print("MCP ok")

    if TOKEN:
        try:
            async with Client(StreamableHttpTransport(f"{BASE}/mcp", headers={"Authorization": "Bearer falsch"})) as client:
                await client.list_tools()
            raise AssertionError("falsches Token wurde akzeptiert")
        except AssertionError:
            raise
        except Exception:
            print("MCP-Auth ok (falsches Token abgewiesen)")


if __name__ == "__main__":
    rest()
    asyncio.run(mcp())
    print("alles grün")
