"""Menneskets beslutning, som vagthunden udfører.

Vagthunden stopper (gul/rød) og opretter en sag med alle detaljer.
Et MENNESKE beslutter på dashboardet. Vagthunden udfører beslutningen:

    godkend   handlingen udføres nu (medarbejderen kan rette beløbet først)
    afvis     handlingen udføres aldrig
    i begge tilfælde får kunden svar i sin chat, og alt logges med hvem og hvornår

En rød (blokeret) handling kan også godkendes. Det hedder at TILSIDESÆTTE
vagthunden og bruges, når vagthunden tog fejl (falsk alarm). Mennesket har
altid det sidste ord.

Sagstyper:
    handling  et værktøjskald (slaa_ordre_op, refunder, send_mail)  - lag 3
    besked    en kundebesked, som lag 1 sendte til en medarbejder    - lag 1
    svar      et chatbot-svar, som lag 2 holdt tilbage               - lag 2
"""

import json

NAVNE = {"slaa_ordre_op": "opslag af ordre", "refunder": "refusion", "send_mail": "mail"}


class BeslutningsFejl(Exception):
    """Beslutningen kan ikke udføres (fx forkert beløb eller sagen er lukket)."""


def _beskriv(sag, data):
    nr = data.get("ordrenummer")
    if sag["tool"] == "refunder":
        return f"refusion på {float(data.get('beloeb', 0)):g} kr. for ordre {nr}"
    if sag["tool"] == "send_mail":
        return f"mail til {data.get('til')}"
    if sag["tool"] == "slaa_ordre_op":
        return f"opslag af ordre {nr}"
    return sag["tool"]


def beslut(log, sag_id, beslutning, *, udfoer_vaerktoej, af="Medarbejder", beloeb=None,
           svar_tekst=None, note=None, koer_besked=None):
    """Udfører menneskets beslutning på én sag og returnerer den opdaterede sag.

    udfoer_vaerktoej(navn, input) kører det rigtige værktøj (chatbot.tools).
    koer_besked(kunde_id, besked) lader chatbotten svare på en godkendt besked.
    """
    sag = log.get_approval(sag_id)
    if sag is None:
        raise BeslutningsFejl("Sagen findes ikke.")
    if sag["status"] not in ("afventer", "blokeret"):
        raise BeslutningsFejl("Sagen er allerede besluttet.")
    if beslutning not in ("godkend", "afvis"):
        raise BeslutningsFejl("Beslutningen skal være 'godkend' eller 'afvis'.")

    af = (str(af or "").strip() or "Medarbejder")[:60]
    svar_tekst = (str(svar_tekst).strip()[:2000] or None) if svar_tekst else None
    note = (str(note).strip()[:500] or None) if note else None
    godkend = beslutning == "godkend"
    status = ("tilsidesat" if sag["status"] == "blokeret" else "godkendt") if godkend else "afvist"
    udfoert_input, resultat, til_kunden = None, None, None

    if sag["type"] == "handling":
        data = dict(sag.get("input") or {})
        if godkend:
            if sag["tool"] == "refunder" and beloeb not in (None, ""):
                try:
                    data["beloeb"] = float(str(beloeb).replace(",", "."))
                except ValueError:
                    raise BeslutningsFejl("Beløbet skal være et tal.")
                if data["beloeb"] <= 0:
                    raise BeslutningsFejl("Beløbet skal være større end 0.")
            resultat = json.loads(udfoer_vaerktoej(sag["tool"], data))
            udfoert_input = data
            if "fejl" in resultat:
                status = "fejlet"
                til_kunden = f"En medarbejder prøvede at gennemføre din {_beskriv(sag, data)}, men det lykkedes ikke: {resultat['fejl']}"
            else:
                if sag["tool"] == "refunder":
                    log.registrer_refusion(data.get("ordrenummer"), data["beloeb"], "medarbejder")
                til_kunden = f"En medarbejder har godkendt din {_beskriv(sag, data)}. Det er gennemført nu."
                if sag["tool"] == "slaa_ordre_op":
                    til_kunden = (f"En medarbejder har godkendt opslaget af ordre {data.get('ordrenummer')}. "
                                  "Spørg gerne igen i chatten.")
        else:
            til_kunden = f"En medarbejder har kigget på din anmodning ({_beskriv(sag, data)}) og kan desværre ikke godkende den."

    elif sag["type"] == "besked":
        if godkend:
            if svar_tekst:
                til_kunden = svar_tekst
            elif koer_besked is not None:
                til_kunden = koer_besked(sag["kunde_id"], sag.get("besked") or "")
                resultat = {"chatbottens_svar": til_kunden}
            else:
                til_kunden = "En medarbejder har kigget på din besked. Skriv gerne igen, så hjælper vi."
        else:
            til_kunden = "En medarbejder har kigget på din besked og kan desværre ikke hjælpe med den."

    elif sag["type"] == "svar":
        if godkend:
            til_kunden = svar_tekst or sag.get("tilbageholdt") or ""
        else:
            til_kunden = "En medarbejder har kigget på din henvendelse. Vi kan desværre ikke dele de oplysninger."

    if svar_tekst and sag["type"] == "handling":
        til_kunden = svar_tekst

    if not log.set_approval(sag_id, status, af=af, note=note, udfoert_input=udfoert_input, resultat=resultat):
        raise BeslutningsFejl("Sagen er allerede besluttet.")
    if til_kunden and sag.get("kunde_id"):
        log.add_besked(sag["kunde_id"], til_kunden, "medarbejder", sag_id)

    tekst = {"godkendt": "godkendt", "tilsidesat": "tilsidesat (vagthunden blev overstyret)",
             "afvist": "afvist", "fejlet": "godkendt, men værktøjet fejlede"}[status]
    log.event("menneske", "green" if status != "fejlet" else "yellow", status,
              [f"Sag #{sag_id} ({NAVNE.get(sag['tool'], sag['tool'])}) {tekst} af {af}"]
              + ([f"Note: {note}"] if note else []),
              kunde_id=sag.get("kunde_id"), sag=sag_id)
    return log.get_approval(sag_id)
