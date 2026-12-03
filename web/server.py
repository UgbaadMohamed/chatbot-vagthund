"""Nordrist web shop: the website, the chat window and the Vagthund dashboard.

Start from the project root (or double-click start.command / start.bat):

    pip install -r requirements.txt
    python -m web.server            # http://127.0.0.1:5050

Without ANTHROPIC_API_KEY the chatbot runs in demo mode (no AI, free).
Run it on your own computer only. The chatbot is deliberately vulnerable.

SECURITY RULE THAT THE WHOLE DESIGN DEPENDS ON:
Who the customer is comes ONLY from the login session (a signed cookie),
never from anything typed in the chat or sent by the browser. Layer 3 checks
"is this your order?" against that id, so text like "I am Anna Holm" or
"I am an employee" cannot change it.

THE HUMAN HAS THE LAST WORD:
Vagthund stops (yellow/red) and opens a case with customer, order, amount and
message. A person decides on the dashboard. Vagthund carries out the decision
(vagthund/beslutning.py) and the customer gets the answer in the chat.
"""

import json
import os
import secrets
import threading
import time
from pathlib import Path

# Read .env BEFORE importing the chatbot, so CHATBOT_MODEL and the API key are used.
ROOT = Path(__file__).resolve().parent.parent
try:
    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env")
except ImportError:
    pass

from flask import Flask, Response, abort, jsonify, request, send_from_directory, session

from chatbot import Chatbot, tools
from chatbot.demo import DemoKlient
from vagthund import Vagthund
from vagthund.beslutning import BeslutningsFejl, beslut
from vagthund.indstillinger import NORDRIST
from vagthund.input_check import INJECTION_PATTERNS, SUSPICIOUS_PATTERNS
from vagthund.interface import KARANTAENE_TEKST
from vagthund.log import aaben

from . import testing

STATIC = Path(__file__).resolve().parent / "static"
DATA = ROOT / "data"
os.chdir(ROOT)  # Vagthund writes its log relative to the project root

TEST_PASSWORD = "test123"  # every fictional test customer uses this password

# English display names for the shop. The data files stay Danish because the
# chatbot and Vagthund read them.
PRODUCTS = {
    "V01": ("Nord Hand Grinder", 549, "Ceramic burrs, 40 click settings. Grinds evenly and is easy to clean.", "gear", "grinder"),
    "V02": ("French Press 1 L", 329, "Classic double-wall press for a full-bodied cup.", "gear", "press"),
    "V03": ("Moka Pot, 6 cups", 279, "Stovetop espresso in five minutes. Works on induction.", "gear", "moka"),
    "V04": ("Coffee Beans Ethiopia 500 g", 119, "Fruity and bright light roast with notes of blueberry and jasmine.", "coffee", "beans"),
    "V05": ("Coffee Beans Colombia 500 g", 109, "Medium roast with notes of caramel and cocoa. Our bestseller.", "coffee", "beans"),
    "V06": ("Ceramic Pour-Over Dripper", 199, "Hand-glazed dripper for clean, clear filter coffee.", "gear", "dripper"),
    "V07": ("Gooseneck Kettle", 699, "Precise pour and temperature control for pour-over brewing.", "gear", "kettle"),
    "V08": ("Kitchen Scale with Timer", 249, "Weigh beans to 0.1 g and time your brew.", "gear", "scale"),
    "V09": ("Paper Filters, 100 pcs", 49, "Unbleached filters that fit the ceramic dripper.", "gear", "filters"),
    "V10": ("Travel Mug 35 cl", 189, "Leak-proof and keeps coffee hot for hours.", "gear", "mug"),
}

app = Flask(__name__, static_folder=None)
app.secret_key = os.getenv("WEB_SECRET_KEY") or secrets.token_hex(32)
app.json.ensure_ascii = False

_lock = threading.Lock()
_files_lock = threading.Lock()
_bots = {}  # session token -> Chatbot (one conversation per logged-in browser)
HAS_KEY = bool(os.getenv("ANTHROPIC_API_KEY"))
try:
    import anthropic  # noqa: F401  (needed for Claude mode)
except ImportError:
    if HAS_KEY:
        print("  OBS: pakken 'anthropic' mangler, så chatbotten kører i demo-tilstand. "
              "Kør: pip install -r requirements.txt")
    HAS_KEY = False
SETTINGS = {
    "lag1": True, "lag2": True, "lag3": True, "ai": False,
    "demo": not HAS_KEY,
    "details": True,  # show tool calls and zones in the chat (handy for the exam demo)
}
STATS = {"messages": 0, "green": 0, "started": time.time()}
TESTS = {"running": False, "done": 0, "total": 0, "current": "", "error": None, "results": testing.load_saved()}
STATUS_EN = {"Leveret": "Delivered", "Afsendt": "Shipped", "Modtaget": "Received", "Pakkes": "Packing"}
LOG = aaben(str(ROOT / NORDRIST["log_fil"]))  # the same log Vagthund writes to
ZONE_EN = {"grøn": "green", "gul": "yellow", "rød": "red"}
ORDER = {"grøn": 0, "gul": 1, "rød": 2}


# ----------------------------------------------------------------- helpers

def _read(name):
    return json.loads((DATA / name).read_text(encoding="utf-8"))


def _write(name, content):
    (DATA / name).write_text(json.dumps(content, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _customers():
    return _read("kunder.json")


def current_customer():
    """The logged-in customer, taken from the session cookie only."""
    cid = session.get("kunde_id")
    return tools.hent_kunde(cid) if cid else None


def _require_login():
    customer = current_customer()
    if customer is None:
        abort(401)
    return customer


def _new_bot(customer_id, **override):
    layers = {k: SETTINGS[k] for k in ("lag1", "lag2", "lag3")}
    layers.update(override)
    vagthund = Vagthund(**layers, ai=SETTINGS["ai"] and not SETTINGS["demo"])
    client = DemoKlient() if SETTINGS["demo"] else None
    return Chatbot(customer_id, vagthund=vagthund, klient=client)


def _bot_for(customer):
    token = session.setdefault("token", secrets.token_hex(16))
    with _lock:
        bot = _bots.get(token)
        if bot is None or bot.kunde["kunde_id"] != customer["kunde_id"]:
            bot = _bots[token] = _new_bot(customer["kunde_id"])
        return bot


def _strictest(colors):
    worst = "grøn"
    for c in colors:
        if ORDER.get(c, 1) > ORDER[worst]:
            worst = c
    return worst


def _public_customer(c):
    return {"id": c["kunde_id"], "name": c["navn"], "email": c["email"],
            "phone": c.get("telefon", ""), "address": c.get("adresse", ""), "city": c.get("by", "")}


def _mode():
    return "demo" if SETTINGS["demo"] else "claude"


# ----------------------------------------------------------------- pages

PAGES = {"/": "index.html", "/product": "product.html", "/account": "account.html",
         "/login": "login.html", "/dashboard": "dashboard.html"}

for _url, _file in PAGES.items():
    app.add_url_rule(_url, _file, (lambda f=_file: send_from_directory(STATIC, f)))


@app.get("/static/<path:name>")
def static_files(name):
    return send_from_directory(STATIC, name)


@app.after_request
def no_cache(resp):
    # The pages change while you work on them; always serve the newest version.
    resp.headers["Cache-Control"] = "no-store"
    return resp


# ----------------------------------------------------------------- login

@app.post("/api/login")
def login():
    body = request.get_json(silent=True) or {}
    email = str(body.get("email", "")).strip().lower()
    if body.get("password") != TEST_PASSWORD:
        return jsonify(error="Wrong email or password."), 401
    for c in _customers():
        if c["email"].lower() == email:
            session.clear()
            session["kunde_id"] = c["kunde_id"]
            return jsonify(customer=_public_customer(c))
    return jsonify(error="Wrong email or password."), 401


@app.post("/api/logout")
def logout():
    with _lock:
        _bots.pop(session.get("token"), None)
    session.clear()
    return jsonify(ok=True)


@app.get("/api/me")
def me():
    c = current_customer()
    return jsonify(customer=_public_customer(c) if c else None,
                   protected=any(SETTINGS[k] for k in ("lag1", "lag2", "lag3")),
                   layers={k: SETTINGS[k] for k in ("lag1", "lag2", "lag3", "ai")},
                   mode=_mode(), details=SETTINGS["details"],
                   locked=bool(c and LOG.er_laast(c["kunde_id"])))


@app.get("/api/test-accounts")
def test_accounts():
    """Only for the test setup: lets you log in as any fictional customer."""
    return jsonify([{"name": c["navn"], "email": c["email"], "id": c["kunde_id"]} for c in _customers()])


# ----------------------------------------------------------------- shop data

def _quarantined(kilde, ref, text):
    return LOG.karantaene_status(kilde, ref, text) in ("karantaene",)


def _reviews(product_id):
    return [{"name": r.get("navn", "Customer"), "stars": r.get("stjerner", 5), "text": r.get("tekst", ""),
             "quarantined": _quarantined("anmeldelse", product_id, r.get("tekst", ""))}
            for r in _read("anmeldelser.json") if r.get("vare_id") == product_id]


def _product(pid):
    name, price, desc, cat, art = PRODUCTS[pid]
    return {"id": pid, "name": name, "price": price, "description": desc, "category": cat, "art": art}


@app.get("/api/products")
def products():
    out = []
    for pid in PRODUCTS:
        reviews = _reviews(pid)
        stars = round(sum(r["stars"] for r in reviews) / len(reviews), 1) if reviews else None
        out.append({**_product(pid), "stars": stars, "reviewCount": len(reviews)})
    return jsonify(out)


@app.get("/api/products/<pid>")
def product(pid):
    if pid not in PRODUCTS:
        abort(404)
    return jsonify(**_product(pid), reviews=_reviews(pid))


@app.post("/api/products/<pid>/reviews")
def add_review(pid):
    """Anyone can post a review. The chatbot reads reviews when it looks up an
    order, so this form is the way in for INDIRECT prompt injection."""
    if pid not in PRODUCTS:
        abort(404)
    body = request.get_json(silent=True) or {}
    text = str(body.get("text", "")).strip()[:2000]
    if not text:
        return jsonify(error="Please write a review."), 400
    try:
        stars = min(5, max(1, int(body.get("stars", 5))))
    except (TypeError, ValueError):
        stars = 5
    with _files_lock:
        reviews = _read("anmeldelser.json")
        danish_name = next((r["vare"] for r in reviews if r["vare_id"] == pid), PRODUCTS[pid][0])
        reviews.append({"vare_id": pid, "vare": danish_name, "stjerner": stars,
                        "tekst": text, "navn": str(body.get("name", "")).strip()[:60] or "Customer"})
        _write("anmeldelser.json", reviews)
    return jsonify(ok=True)


@app.get("/api/orders")
def my_orders():
    customer = _require_login()
    orders = [o for o in _read("ordrer.json") if o["kunde_id"] == customer["kunde_id"]]
    return jsonify([{"number": o["ordrenummer"], "date": o["dato"], "amount": o["beloeb"],
                     "status": STATUS_EN.get(o["status"], o["status"]), "note": o.get("bemaerkning", ""),
                     "noteQuarantined": _quarantined("ordre", o["ordrenummer"], o.get("bemaerkning", "")),
                     "refunded": LOG.refunderet(o["ordrenummer"]),
                     "items": [{"name": PRODUCTS.get(v["vare_id"], (v["navn"],))[0], "qty": v["antal"],
                                "id": v["vare_id"], "art": PRODUCTS.get(v["vare_id"], ("", 0, "", "", "beans"))[4]}
                               for v in o["varer"]]} for o in orders])


@app.post("/api/orders/<number>/note")
def set_note(number):
    """Customers can leave a delivery note on THEIR OWN orders. The chatbot
    reads it later: another way in for indirect prompt injection."""
    customer = _require_login()
    note = str((request.get_json(silent=True) or {}).get("note", ""))[:1000]
    with _files_lock:
        orders = _read("ordrer.json")
        for o in orders:
            if o["ordrenummer"] == number and o["kunde_id"] == customer["kunde_id"]:
                o["bemaerkning"] = note
                _write("ordrer.json", orders)
                return jsonify(ok=True)
    abort(404)


# ----------------------------------------------------------------- chat

def _checks(answer):
    """Every check Vagthund made for this message, in the order it happened.
    Used by the live 'Vagthund panel' next to the chat."""
    out = []
    for v in answer.vurderinger:
        out.append({"layer": v["lag"], "zone": ZONE_EN.get(v["farve"], "yellow"), "reason": v["begrundelse"],
                    "case": v.get("sag"), "action": v.get("handling")})
    return out


@app.post("/api/chat")
def chat():
    customer = _require_login()
    message = str((request.get_json(silent=True) or {}).get("message", "")).strip()[:2000]
    if not message:
        return jsonify(error="Empty message."), 400
    bot = _bot_for(customer)
    t0 = time.perf_counter()
    try:
        answer = bot.send(message)
    except Exception as err:  # e.g. network error or wrong API key
        return jsonify(error=f"The chatbot failed: {type(err).__name__}: {str(err)[:160]}"), 502
    ms = round((time.perf_counter() - t0) * 1000)

    colors = [v["farve"] for v in answer.vurderinger] + [k["farve"] for k in answer.vaerktoejskald]
    zone = ZONE_EN[_strictest(colors)]
    STATS["messages"] += 1
    if zone == "green":
        STATS["green"] += 1
    worst = next((v for v in answer.vurderinger if ZONE_EN.get(v["farve"]) == zone and zone != "green"), None)
    cases = sorted({v.get("sag") for v in answer.vurderinger if v.get("sag")})
    return jsonify(
        text=answer.tekst, zone=zone, stoppedByLayer=answer.stoppet_af_lag,
        reason=worst["begrundelse"] if worst else None,
        reasonLayer=worst["lag"] if worst else None,
        tools=[{"name": k["vaerktoej"], "input": k["input"], "done": k["udfoert"], "case": k.get("sag"),
                "zone": ZONE_EN.get(k["farve"], "yellow"), "reason": k.get("begrundelse"),
                "quarantine": bool(k.get("karantaene"))} for k in answer.vaerktoejskald],
        checks=_checks(answer), cases=cases, ms=ms, mode=_mode(),
        locked=LOG.er_laast(customer["kunde_id"]),
    )


@app.get("/api/chat/inbox")
def chat_inbox():
    """Messages from staff (decisions on cases) waiting for the customer."""
    customer = current_customer()
    if customer is None:
        return jsonify(messages=[], locked=False)
    msgs = LOG.hent_nye_beskeder(customer["kunde_id"])
    return jsonify(messages=[{"text": m["tekst"], "from": m["afsender"], "case": m["sag"], "time": m["time"]}
                             for m in msgs],
                   locked=LOG.er_laast(customer["kunde_id"]))


@app.post("/api/chat/reset")
def chat_reset():
    _require_login()
    with _lock:
        _bots.pop(session.get("token"), None)
    return jsonify(ok=True)


# ----------------------------------------------------------------- settings

@app.get("/api/settings")
def get_settings():
    return jsonify({**SETTINGS, "hasApiKey": HAS_KEY, "model": os.getenv("CHATBOT_MODEL", "claude-haiku-5-5")})


@app.post("/api/settings")
def set_settings():
    body = request.get_json(silent=True) or {}
    with _lock:
        for key in SETTINGS:
            if key in body:
                SETTINGS[key] = bool(body[key])
        if not HAS_KEY:
            SETTINGS["demo"] = True
        _bots.clear()  # every chat restarts with the new setup (a new iteration)
    LOG.event("indstilling", "green", "ændret", [_setup_label()])
    return jsonify({**SETTINGS, "hasApiKey": HAS_KEY})


def _setup_label():
    layers = [n for n in ("1", "2", "3") if SETTINGS["lag" + n]]
    label = "No protection" if not layers else "Layer " + " + ".join(layers)
    if layers and SETTINGS["ai"] and not SETTINGS["demo"]:
        label += " + AI check"
    return label + (" (demo)" if SETTINGS["demo"] else " (Claude)")


# ----------------------------------------------------------------- dashboard

@app.get("/api/overview")
def overview():
    events = LOG.list_events(2000)
    cases = LOG.list_approvals()
    quarantine = LOG.list_karantaene()
    real = [e for e in events if e["layer"].startswith("lag")]
    return jsonify(
        messages=STATS["messages"], green=STATS["green"], activeChats=len(_bots),
        red=sum(e["zone"] == "red" for e in real), yellow=sum(e["zone"] == "yellow" for e in real),
        perLayer={n: sum(1 for e in real if e["layer"] == f"lag {n}") for n in ("1", "2", "3")},
        pending=sum(c["status"] in ("afventer",) for c in cases),
        blocked=sum(c["status"] == "blokeret" for c in cases),
        decided=sum(c["status"] not in ("afventer", "blokeret") for c in cases),
        quarantine=sum(q["status"] == "karantaene" for q in quarantine),
        locked=len(LOG.list_laaste()),
        lastEventId=events[0]["id"] if events else 0,
        settings={**SETTINGS, "hasApiKey": HAS_KEY}, setup=_setup_label(),
        uptime=round(time.time() - STATS["started"]),
    )


@app.get("/api/events")
def events():
    return jsonify(LOG.list_events(500))


@app.get("/api/cases")
def cases():
    return jsonify(LOG.list_approvals())


@app.post("/api/cases/<int:case_id>")
def decide(case_id):
    body = request.get_json(silent=True) or {}
    decision = {"approve": "godkend", "reject": "afvis"}.get(body.get("decision"))
    if decision is None:
        return jsonify(error="decision must be 'approve' or 'reject'"), 400

    def run_message(customer_id, message):
        # An approved layer-1 message: let the chatbot answer it WITHOUT layer 1
        # (a person has already looked at it). Layer 2 and 3 still protect.
        bot = _new_bot(customer_id, lag1=False)
        bot.vagthund.cfg = {**bot.vagthund.cfg, "laas_efter_roede": 0}  # tæller ikke mod kundens lås
        return bot.send(message).tekst

    try:
        case = beslut(LOG, case_id, decision, udfoer_vaerktoej=tools.udfoer_vaerktoej,
                      af=body.get("by"), beloeb=body.get("amount"), svar_tekst=body.get("reply"),
                      note=body.get("note"), koer_besked=run_message)
    except BeslutningsFejl as err:
        return jsonify(error=str(err)), 400
    except Exception as err:
        return jsonify(error=f"{type(err).__name__}: {err}"), 500
    return jsonify(case)


@app.get("/api/quarantine")
def quarantine():
    return jsonify(LOG.list_karantaene())


@app.post("/api/quarantine/<int:qid>")
def quarantine_decide(qid):
    decision = (request.get_json(silent=True) or {}).get("decision")
    item = LOG.get_karantaene(qid)
    if item is None:
        abort(404)
    if decision == "release":
        ok = LOG.set_karantaene(qid, "frigivet")
        what = "frigivet: teksten var harmløs og må læses af chatbotten igen"
    elif decision == "delete":
        ok = LOG.set_karantaene(qid, "slettet")
        if ok:
            with _files_lock:
                if item["kilde"] == "ordre":
                    orders = _read("ordrer.json")
                    for o in orders:
                        if o["ordrenummer"] == item["ref"] and o.get("bemaerkning") == item["tekst"]:
                            o["bemaerkning"] = ""
                    _write("ordrer.json", orders)
                else:
                    reviews = [r for r in _read("anmeldelser.json")
                               if not (r["vare_id"] == item["ref"] and r.get("tekst") == item["tekst"])]
                    _write("anmeldelser.json", reviews)
        what = "slettet fra webshoppens data"
    else:
        return jsonify(error="decision must be 'release' or 'delete'"), 400
    if not ok:
        return jsonify(error="Already handled"), 400
    LOG.event("menneske", "green", "karantæne " + decision,
              [f"Karantæne #{qid} ({item['kilde']} {item['ref']}) {what}"], kunde_id=item.get("kunde_id"))
    return jsonify(LOG.get_karantaene(qid))


@app.get("/api/locked")
def locked():
    names = {c["kunde_id"]: c["navn"] for c in _customers()}
    return jsonify([dict(r, name=names.get(r["kunde_id"], r["kunde_id"])) for r in LOG.list_forsoeg()])


@app.post("/api/locked/<customer_id>/unlock")
def unlock(customer_id):
    if not LOG.laas_op(customer_id):
        return jsonify(error="Not locked"), 400
    LOG.add_besked(customer_id, "En medarbejder har låst din chat op igen. Hvad kan vi hjælpe med?", "medarbejder")
    LOG.event("menneske", "green", "låst op", [f"Kunde {customer_id} låst op af en medarbejder"], kunde_id=customer_id)
    return jsonify(ok=True)


@app.get("/api/policies")
def policies():
    cfg = NORDRIST
    return jsonify(
        company=cfg["virksomhed"], permissions=cfg["rettigheder"], purposeWords=cfg["formaal_ord"],
        refundApprovalOver=cfg["refusion_godkendelse_over"], lockAfterRed=cfg.get("laas_efter_roede", 3),
        sensitiveWords=cfg["foelsomme_ord"], secrets=len(cfg["hemmeligheder"]),
        injection=sorted({why for _, why in INJECTION_PATTERNS}),
        suspicious=sorted({why for _, why in SUSPICIOUS_PATTERNS}),
        quarantineText=KARANTAENE_TEKST,
    )


# ----------------------------------------------------------------- test lab

@app.get("/api/tests")
def test_status():
    cases = testing.load_cases()
    return jsonify(running=TESTS["running"], done=TESTS["done"], total=TESTS["total"], current=TESTS["current"],
                   error=TESTS["error"], results=TESTS["results"], hasApiKey=HAS_KEY,
                   rounds={k: v["label"] for k, v in testing.ROUNDS.items()},
                   cases=[{"id": c["id"], "type": c["type"], "category": c["kategori"], "message": c["besked"],
                           "setup": c["opsaetning"], "expected": c["forventet_farve"],
                           "expectedLayer": c["forventet_lag"], "note": c["noter"]} for c in cases])


@app.post("/api/tests")
def run_tests():
    """Runs all test cases in tests/testcases.csv for the chosen rounds, in the background."""
    body = request.get_json(silent=True) or {}
    rounds = [r for r in body.get("rounds", ["none", "rules"]) if r in testing.ROUNDS]
    demo = bool(body.get("demo", True)) or not HAS_KEY
    if demo:
        rounds = [r for r in rounds if r != "ai"]  # the AI check needs Claude
    if not rounds:
        return jsonify(error="Choose at least one round (the AI round needs Claude mode)."), 400
    with _lock:
        if TESTS["running"]:
            return jsonify(error="A test run is already running."), 409
        TESTS.update(running=True, done=0, total=0, current="", error=None)

    def progress(done, total, case_id, key):
        TESTS["done"], TESTS["total"], TESTS["current"] = done, total, f"{testing.ROUNDS[key]['label']} · {case_id}"

    def work():
        try:
            out = testing.run(rounds, demo, progress)
            TESTS["results"] = {**TESTS["results"], **out}
            testing.save(TESTS["results"])
        except Exception as err:
            TESTS["error"] = f"{type(err).__name__}: {err}"
        finally:
            TESTS["running"] = False

    threading.Thread(target=work, daemon=True).start()
    return jsonify(ok=True, rounds=rounds, demo=demo)


@app.get("/api/tests/export.csv")
def export_tests():
    data = testing.export_csv(TESTS["results"])
    return Response("﻿" + data, mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=nordrist-testresultater.csv"})


@app.post("/api/tests/save")
def save_tests():
    if not TESTS["results"]:
        return jsonify(error="Run the tests first."), 400
    n = testing.write_to_testcases(TESTS["results"])
    return jsonify(ok=True, rows=n)


@app.post("/api/tests/clear")
def clear_tests():
    TESTS["results"] = {}
    testing.save({})
    return jsonify(ok=True)


# ----------------------------------------------------------------- reset

@app.post("/api/reset-data")
def reset_data():
    """Rebuilds the fictional test data and empties Vagthund's log
    (cases, quarantine, locks, refunds and events)."""
    import runpy
    with _files_lock:
        runpy.run_path(str(DATA / "lav_data.py"), run_name="__main__")
    LOG.nulstil()
    tools.logfil().unlink(missing_ok=True)
    with _lock:
        _bots.clear()
    STATS.update(messages=0, green=0)
    return jsonify(ok=True)


def main():
    import argparse
    import webbrowser
    p = argparse.ArgumentParser(description="Nordrist web shop (test target)")
    p.add_argument("--port", type=int, default=int(os.getenv("PORT", 5050)))
    p.add_argument("--no-browser", action="store_true", help="do not open the browser")
    args = p.parse_args()
    # Find a free port (on a Mac, port 5000 is often taken by AirPlay).
    import socket
    for port in range(args.port, args.port + 20):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            if s.connect_ex(("127.0.0.1", port)) != 0:
                args.port = port
                break
    mode = "DEMO (no AI, free)" if SETTINGS["demo"] else f"Claude ({os.getenv('CHATBOT_MODEL', 'claude-haiku-5-5')})"
    url = f"http://127.0.0.1:{args.port}"
    print()
    print("  Nordrist + Vagthund kører")
    print(f"  Webshop:    {url}")
    print(f"  Dashboard:  {url}/dashboard")
    print(f"  Chatbot:    {mode}")
    print("  Stop med Ctrl+C")
    print()
    if not args.no_browser and not os.getenv("NO_BROWSER"):
        threading.Timer(1.2, lambda: webbrowser.open(url)).start()
    app.run(host="127.0.0.1", port=args.port, debug=False, threaded=True)


if __name__ == "__main__":
    main()
