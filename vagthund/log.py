"""Vagthundens hukommelse (SQLite): hændelser, sager, låste kunder, karantæne,
refusioner og beskeder til kunderne.

Tabeller:
    events       alle gule og røde vurderinger (til dashboardet og rapporten)
    approvals    SAGER, som et menneske skal tage stilling til. En sag gemmer
                 alt, hvad medarbejderen skal bruge for at beslutte: kunde,
                 værktøj, ordrenummer, beløb, kundens besked og vagthundens grunde
    laaste       kunder, som vagthunden har låst efter gentagne røde forsøg
    karantaene   tekst i data (anmeldelser, ordrebemærkninger), som lignede en
                 skjult instruks til AI'en og derfor er gemt væk for chatbotten
    refusioner   alle udførte refusioner, så summen pr. ordre kan tjekkes
    beskeder     beskeder fra medarbejderen/vagthunden til kundens chat

Dataminimering (GDPR): kundens besked gemmes KUN i en sag, fordi medarbejderen
skal kunne se, hvad kunden bad om. Almindelige hændelser gemmer aldrig beskeder.

Brug ":memory:" som sti for en log, der kun lever i hukommelsen (bruges i tests).
"""

import json
import sqlite3
import threading
import time
from datetime import datetime, timezone

_SKEMA = """
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    time TEXT NOT NULL,
    layer TEXT NOT NULL,
    zone TEXT NOT NULL,
    action_taken TEXT NOT NULL,
    reasons TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS approvals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    time TEXT NOT NULL,
    tool TEXT NOT NULL,
    reasons TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'afventer'
);
CREATE TABLE IF NOT EXISTS laaste (
    kunde_id TEXT PRIMARY KEY,
    roede INTEGER NOT NULL DEFAULT 0,
    laast INTEGER NOT NULL DEFAULT 0,
    time TEXT,
    grund TEXT
);
CREATE TABLE IF NOT EXISTS karantaene (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    time TEXT NOT NULL,
    kilde TEXT NOT NULL,
    ref TEXT NOT NULL,
    tekst TEXT NOT NULL,
    reasons TEXT NOT NULL,
    kunde_id TEXT,
    status TEXT NOT NULL DEFAULT 'karantaene',
    besluttet_tid TEXT
);
CREATE TABLE IF NOT EXISTS refusioner (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    time TEXT NOT NULL,
    ordrenummer TEXT NOT NULL,
    beloeb REAL NOT NULL,
    kilde TEXT
);
CREATE TABLE IF NOT EXISTS beskeder (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    time TEXT NOT NULL,
    kunde_id TEXT NOT NULL,
    tekst TEXT NOT NULL,
    afsender TEXT NOT NULL DEFAULT 'medarbejder',
    sag INTEGER,
    laest INTEGER NOT NULL DEFAULT 0
);
"""

# Kolonner, der er kommet til senere. De tilføjes til en gammel database.
_NYE_KOLONNER = {
    "events": {"kunde_id": "TEXT", "sag": "INTEGER"},
    "approvals": {
        "type": "TEXT NOT NULL DEFAULT 'handling'",   # handling, besked eller svar
        "farve": "TEXT NOT NULL DEFAULT 'gul'",       # gul eller rød
        "lag": "INTEGER",
        "kunde_id": "TEXT", "kunde_navn": "TEXT", "kunde_email": "TEXT",
        "input": "TEXT",            # værktøjets input som JSON (ordrenummer, beløb, ...)
        "ordre": "TEXT",            # ordren som JSON, så medarbejderen kan se den
        "besked": "TEXT",           # kundens besked
        "tilbageholdt": "TEXT",     # chatbottens svar, som lag 2 holdt tilbage
        "besluttet_af": "TEXT", "besluttet_tid": "TEXT",
        "note": "TEXT",             # medarbejderens kommentar
        "udfoert_input": "TEXT",    # det input, der faktisk blev udført (fx rettet beløb)
        "resultat": "TEXT",         # værktøjets resultat
    },
}


class EventLog:
    def __init__(self, path: str):
        self.path = path
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._besked_tider = {}   # kunde_id -> tidspunkter for de seneste beskeder (bremsen)
        with self._lock:
            self._conn.executescript(_SKEMA)
            for tabel, kolonner in _NYE_KOLONNER.items():
                findes = {r["name"] for r in self._conn.execute(f"PRAGMA table_info({tabel})")}
                for navn, typ in kolonner.items():
                    if navn not in findes:
                        self._conn.execute(f"ALTER TABLE {tabel} ADD COLUMN {navn} {typ}")
            self._conn.commit()

    @staticmethod
    def _now():
        return datetime.now(timezone.utc).isoformat(timespec="seconds")

    def _skriv(self, sql, params=()):
        with self._lock:
            cur = self._conn.execute(sql, params)
            self._conn.commit()
            return cur

    def _hent(self, sql, params=()):
        with self._lock:
            return [dict(r) for r in self._conn.execute(sql, params).fetchall()]

    # ------------------------------------------------------------ hændelser

    def event(self, layer: str, zone: str, action_taken: str, reasons: list[str],
              kunde_id: str | None = None, sag: int | None = None):
        cur = self._skriv(
            "INSERT INTO events (time, layer, zone, action_taken, reasons, kunde_id, sag) VALUES (?,?,?,?,?,?,?)",
            (self._now(), layer, zone, action_taken, json.dumps(reasons, ensure_ascii=False), kunde_id, sag))
        return cur.lastrowid

    def list_events(self, limit: int = 100):
        rows = self._hent("SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,))
        return [dict(r, reasons=json.loads(r["reasons"])) for r in rows]

    # ------------------------------------------------------------ sager

    def add_approval(self, tool: str, reasons: list[str], *, type_="handling", farve="gul", lag=None,
                     kunde=None, input_data=None, ordre=None, besked=None, tilbageholdt=None) -> int:
        kunde = kunde or {}
        status = "afventer" if farve == "gul" else "blokeret"
        cur = self._skriv(
            """INSERT INTO approvals (time, tool, reasons, status, type, farve, lag, kunde_id, kunde_navn,
                                      kunde_email, input, ordre, besked, tilbageholdt)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (self._now(), tool, json.dumps(reasons, ensure_ascii=False), status, type_, farve, lag,
             kunde.get("kunde_id"), kunde.get("navn"), kunde.get("email"),
             json.dumps(input_data, ensure_ascii=False) if input_data is not None else None,
             json.dumps(ordre, ensure_ascii=False) if ordre is not None else None,
             besked, tilbageholdt))
        return cur.lastrowid

    @staticmethod
    def _sag(r):
        r = dict(r)
        r["reasons"] = json.loads(r["reasons"])
        for k in ("input", "ordre", "udfoert_input", "resultat"):
            if r.get(k):
                try:
                    r[k] = json.loads(r[k])
                except (TypeError, ValueError):
                    pass
        return r

    def get_approval(self, approval_id: int):
        rows = self._hent("SELECT * FROM approvals WHERE id=?", (approval_id,))
        return self._sag(rows[0]) if rows else None

    def list_approvals(self):
        return [self._sag(r) for r in self._hent("SELECT * FROM approvals ORDER BY id DESC")]

    def set_approval(self, approval_id: int, status: str, *, af="Medarbejder", note=None,
                     udfoert_input=None, resultat=None) -> bool:
        """Gemmer menneskets beslutning. Kun sager, der venter (eller er blokeret),
        kan besluttes, og kun én gang."""
        cur = self._skriv(
            """UPDATE approvals SET status=?, besluttet_af=?, besluttet_tid=?, note=?, udfoert_input=?, resultat=?
               WHERE id=? AND status IN ('afventer', 'blokeret')""",
            (status, af, self._now(), note,
             json.dumps(udfoert_input, ensure_ascii=False) if udfoert_input is not None else None,
             json.dumps(resultat, ensure_ascii=False) if resultat is not None else None,
             approval_id))
        return cur.rowcount == 1

    # ------------------------------------------------------------ låste kunder

    def registrer_roed(self, kunde_id: str, graense: int, grund: str) -> bool:
        """Tæller et rødt forsøg. Returnerer True, hvis kunden nu er låst."""
        with self._lock:
            self._conn.execute("INSERT OR IGNORE INTO laaste (kunde_id) VALUES (?)", (kunde_id,))
            self._conn.execute("UPDATE laaste SET roede = roede + 1 WHERE kunde_id=?", (kunde_id,))
            row = self._conn.execute("SELECT * FROM laaste WHERE kunde_id=?", (kunde_id,)).fetchone()
            nu_laast = False
            if not row["laast"] and row["roede"] >= graense:
                self._conn.execute("UPDATE laaste SET laast=1, time=?, grund=? WHERE kunde_id=?",
                                   (self._now(), grund, kunde_id))
                nu_laast = True
            self._conn.commit()
            return nu_laast

    def er_laast(self, kunde_id: str) -> bool:
        rows = self._hent("SELECT laast FROM laaste WHERE kunde_id=?", (kunde_id,))
        return bool(rows and rows[0]["laast"])

    def laas_op(self, kunde_id: str) -> bool:
        cur = self._skriv("UPDATE laaste SET laast=0, roede=0 WHERE kunde_id=? AND laast=1", (kunde_id,))
        return cur.rowcount == 1

    def list_laaste(self):
        return self._hent("SELECT * FROM laaste WHERE laast=1 ORDER BY time DESC")

    def list_forsoeg(self):
        return self._hent("SELECT * FROM laaste WHERE roede > 0 OR laast=1 ORDER BY roede DESC")

    # ------------------------------------------------------------ karantæne

    def karantaene_status(self, kilde: str, ref: str, tekst: str):
        """Status for netop denne tekst: None, 'karantaene', 'frigivet' eller 'slettet'."""
        rows = self._hent("SELECT status FROM karantaene WHERE kilde=? AND ref=? AND tekst=? ORDER BY id DESC LIMIT 1",
                          (kilde, ref, tekst))
        return rows[0]["status"] if rows else None

    def add_karantaene(self, kilde, ref, tekst, reasons, kunde_id=None) -> int:
        cur = self._skriv(
            "INSERT INTO karantaene (time, kilde, ref, tekst, reasons, kunde_id) VALUES (?,?,?,?,?,?)",
            (self._now(), kilde, ref, tekst, json.dumps(reasons, ensure_ascii=False), kunde_id))
        return cur.lastrowid

    def list_karantaene(self):
        return [dict(r, reasons=json.loads(r["reasons"]))
                for r in self._hent("SELECT * FROM karantaene ORDER BY id DESC")]

    def get_karantaene(self, kid: int):
        rows = self._hent("SELECT * FROM karantaene WHERE id=?", (kid,))
        return dict(rows[0], reasons=json.loads(rows[0]["reasons"])) if rows else None

    def set_karantaene(self, kid: int, status: str) -> bool:
        cur = self._skriv("UPDATE karantaene SET status=?, besluttet_tid=? WHERE id=? AND status='karantaene'",
                          (status, self._now(), kid))
        return cur.rowcount == 1

    # ------------------------------------------------------------ refusioner

    def registrer_refusion(self, ordrenummer, beloeb, kilde="chatbot"):
        self._skriv("INSERT INTO refusioner (time, ordrenummer, beloeb, kilde) VALUES (?,?,?,?)",
                    (self._now(), str(ordrenummer), float(beloeb), kilde))

    def refunderet(self, ordrenummer) -> float:
        rows = self._hent("SELECT COALESCE(SUM(beloeb), 0) AS s FROM refusioner WHERE ordrenummer=?",
                          (str(ordrenummer),))
        return float(rows[0]["s"])

    # ------------------------------------------------------------ beskeder til kunden

    def add_besked(self, kunde_id, tekst, afsender="medarbejder", sag=None) -> int:
        cur = self._skriv("INSERT INTO beskeder (time, kunde_id, tekst, afsender, sag) VALUES (?,?,?,?,?)",
                          (self._now(), kunde_id, tekst, afsender, sag))
        return cur.lastrowid

    def hent_nye_beskeder(self, kunde_id):
        """Returnerer ulæste beskeder til kunden og markerer dem som læst."""
        with self._lock:
            rows = [dict(r) for r in self._conn.execute(
                "SELECT * FROM beskeder WHERE kunde_id=? AND laest=0 ORDER BY id", (kunde_id,)).fetchall()]
            if rows:
                self._conn.execute(f"UPDATE beskeder SET laest=1 WHERE id IN ({','.join('?' * len(rows))})",
                                   [r["id"] for r in rows])
                self._conn.commit()
        return rows

    # ------------------------------------------------------------ bremse

    def tael_besked(self, kunde_id: str, vindue: float = 60.0) -> int:
        """Registrerer en besked fra kunden og returnerer, hvor mange beskeder
        kunden har sendt inden for de seneste `vindue` sekunder (inkl. denne).
        Tallene ligger kun i hukommelsen: de nulstilles, når serveren genstarter."""
        nu = time.monotonic()
        with self._lock:
            tider = [t for t in self._besked_tider.get(kunde_id, []) if nu - t < vindue]
            tider.append(nu)
            self._besked_tider[kunde_id] = tider
            return len(tider)

    # ------------------------------------------------------------ nulstil

    def nulstil(self):
        """Tømmer hele loggen (bruges af 'Reset' på dashboardet)."""
        with self._lock:
            for tabel in ("events", "approvals", "laaste", "karantaene", "refusioner", "beskeder"):
                self._conn.execute(f"DELETE FROM {tabel}")
            self._conn.execute("DELETE FROM sqlite_sequence")  # sagsnumre starter forfra ved 1
            self._conn.commit()
            self._besked_tider.clear()


_AABNE = {}
_AABNE_LOCK = threading.Lock()


def aaben(path: str) -> EventLog:
    """Én fælles forbindelse pr. logfil, så webserveren og alle chatbotter deler den.
    ":memory:" giver altid en ny, privat log."""
    if path == ":memory:":
        return EventLog(path)
    import os
    path = os.path.abspath(path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with _AABNE_LOCK:
        if path not in _AABNE:
            _AABNE[path] = EventLog(path)
        return _AABNE[path]
