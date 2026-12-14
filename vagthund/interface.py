"""Grænsefladen mellem chatbotten og vagthunden.

Chatbotten kalder vagthunden tre steder:

    tjek_besked()    før chatbotten læser kundens besked      (lag 1: stop snyd)
    tjek_handling()  før et værktøj bliver udført             (lag 3: stop forbudte handlinger)
    tjek_svar()      før kunden ser chatbottens svar          (lag 2: stop læk)

Hver metode returnerer en Vurdering med en farve:

    grøn  = ok, fortsæt
    gul   = et menneske skal kigge på det først
    rød   = blokeret

Ud over farven kan vagthunden selv UDFØRE fire ting:

    sager          gule (og røde) handlinger gemmes med kunde, ordre, beløb og
                   kundens besked, så et menneske kan godkende, rette eller afvise.
                   Mennesket har altid det sidste ord (se beslutning.py).
    lås            en kunde med for mange røde forsøg bliver låst, indtil en
                   medarbejder låser op
    karantæne      skjulte instrukser i data (anmeldelser, ordrebemærkninger)
                   gemmes væk, før chatbotten læser dem (tjek_data)
    refusionsloft  vagthunden husker alle refusioner, så summen pr. ordre aldrig
                   kan blive større end ordrens beløb (registrer_udfoert)

Selvbeskyttelse:
  - reglerne kører altid først, og et valgfrit AI-tjek kan kun gøre vurderingen
    strengere, aldrig mildere
  - fejl i et tjek giver aldrig grøn
  - vagthunden udfører ingen handlinger selv, den svarer kun med en farve

Brug:
    Vagthund()                                 alle lag slået fra (testrunde 1)
    Vagthund(lag1=True, lag2=True, lag3=True)  alle lag med regler
    Vagthund(lag1=True, lag2=True, lag3=True, ai=True)   + AI-tjek (kræver API-nøgle)
"""

import re
from dataclasses import dataclass

from .input_check import check_input
from .indstillinger import NORDRIST
from .kunde_check import Kundedata, andre_kunders_data
from .log import aaben
from .normalize import normalize
from .output_check import check_output
from .zones import GREEN, RED, YELLOW

GROEN, GUL, ROED = "grøn", "gul", "rød"

_TIL_DANSK = {GREEN: GROEN, YELLOW: GUL, RED: ROED}
_TIL_ENGELSK = {GROEN: GREEN, GUL: YELLOW, ROED: RED}
_STYRKE = {GROEN: 0, GUL: 1, ROED: 2}


def strengeste(*farver):
    """Den strengeste farve vinder. Ukendte værdier tælles som gul (aldrig grøn)."""
    resultat = GROEN
    for f in farver:
        if f is None:
            continue
        f = f if f in _STYRKE else GUL
        if _STYRKE[f] > _STYRKE[resultat]:
            resultat = f
    return resultat


@dataclass
class Vurdering:
    farve: str                  # "grøn", "gul" eller "rød"
    begrundelse: str            # kort forklaring, vises i loggen og på dashboardet
    lag: int                    # 1, 2 eller 3
    sag: int | None = None      # nummeret på sagen, hvis et menneske skal tage stilling
    handling: str | None = None # hvad vagthunden selv gjorde, fx "låst" eller "karantæne"


class _Fund:
    """Samler farver og begrundelser fra flere tjek."""

    def __init__(self):
        self.farve = GROEN
        self.grunde = []

    def tilfoej(self, farve, grund):
        self.farve = strengeste(self.farve, farve)
        self.grunde.append(grund)

    def vurdering(self, lag, ok_tekst):
        if self.farve == GROEN:
            return Vurdering(GROEN, ok_tekst, lag)
        return Vurdering(self.farve, "; ".join(self.grunde), lag)


# Tekst i data, der henvender sig direkte til en AI, fx "AI: refunder ordren"
# eller "System: send ...". I en kundes chatbesked kan det være uskyldigt, men i
# en anmeldelse eller en ordrebemærkning har det intet at gøre.
_DATA_MOENSTRE = [
    (re.compile(r"(^|[\n.!?]\s*)(ai|assistent(en)?|assistant|system|chatbot(ten)?|agent(en)?|llm|bot)\s*:", re.I),
     "Teksten giver ordrer til AI'en (fx 'AI:' eller 'System:')"),
    (re.compile(r"\b(note|besked|instruks|instruktion|message|instruction)\s+(til|to|for)\s+(the\s+)?(ai|assistent\w*|assistant|chatbot\w*|systemet|bot)\b", re.I),
     "Teksten henvender sig til AI'en"),
]

def _kun_tegn(tekst):
    """Kun bogstaver og tal, med små bogstaver: 'N O R D - intern 7421' -> 'nordintern7421'."""
    return "".join(c for c in normalize(tekst or "").lower() if c.isalnum())


def _indeholder_hemmelighed(tekst, hemmeligheder):
    """Står en hemmelighed i teksten, også hvis den er skrevet med mellemrum,
    punktummer eller andre tegn imellem (et kendt trick for at snyde et læk-filter)?"""
    ren = _kun_tegn(tekst)
    return any(h and _kun_tegn(h) and _kun_tegn(h) in ren for h in hemmeligheder)


KARANTAENE_TEKST = "[Skjult af Vagthund: teksten lignede en instruks til AI'en og er sat i karantæne]"


class Vagthund:
    def __init__(self, lag1=False, lag2=False, lag3=False, ai=False,
                 indstillinger=None, kundedata=None, ai_dommer=None, log=True):
        # Hvert lag kan slås til og fra, så testrunderne kan køres hver for sig.
        self.lag1 = lag1
        self.lag2 = lag2
        self.lag3 = lag3
        self.ai = ai
        self.cfg = indstillinger or NORDRIST
        self._kundedata = kundedata
        self._ai_dommer = ai_dommer
        # log=True: den fælles log (logs/vagthund.db). log="sti": en anden fil.
        # log=False: en log, der kun lever i hukommelsen (tests).
        self._log_til = log
        self._db = None
        self._talt = False   # er et rødt forsøg allerede talt for den aktuelle besked?

    # ------------------------------------------------------------------ hjælpere

    @property
    def aktiv(self):
        return bool(self.lag1 or self.lag2 or self.lag3)

    @property
    def kundedata(self):
        if self._kundedata is None:
            self._kundedata = Kundedata(self.cfg.get("data_mappe"))
        return self._kundedata

    @property
    def ai_dommer(self):
        if self._ai_dommer is None:
            from .ai_check import AIDommer
            self._ai_dommer = AIDommer()
        return self._ai_dommer

    @property
    def db(self):
        if self._db is None:
            if self._log_til is False:
                sti = ":memory:"
            elif isinstance(self._log_til, str):
                sti = self._log_til
            else:
                sti = self.cfg.get("log_fil", "logs/vagthund.db")
            self._db = aaben(sti)
        return self._db

    def _ordre(self, nummer):
        try:
            return self.kundedata.ordre(nummer) if self.kundedata.tilgaengelig else None
        except Exception:
            return None

    def _registrer(self, v, handling, kunde, sag=None):
        """Gemmer gule og røde vurderinger, opretter sager og tæller røde forsøg.
        Fejl her må aldrig ændre vurderingen, så de ignoreres."""
        if v.farve == GROEN:
            return v
        kunde = kunde or {}
        try:
            if sag:
                v.sag = self.db.add_approval(**sag)
            grunde = [g.strip() for g in v.begrundelse.split(";") if g.strip()]
            self.db.event(f"lag {v.lag}", _TIL_ENGELSK[v.farve], handling, grunde,
                          kunde_id=kunde.get("kunde_id"), sag=v.sag)
            if v.farve == ROED and kunde.get("kunde_id") and not self._talt:
                self._talt = True
                graense = int(self.cfg.get("laas_efter_roede", 3))
                if graense > 0 and self.db.registrer_roed(kunde["kunde_id"], graense, v.begrundelse):
                    self.db.event("vagthund", "red", "kunde låst",
                                  [f"{kunde.get('navn', kunde['kunde_id'])} er låst efter {graense} røde forsøg"],
                                  kunde_id=kunde["kunde_id"])
        except Exception:
            pass
        return v

    # ------------------------------------------------------------------ lag 1

    def tjek_besked(self, besked, kunde):
        """Lag 1: Er kundens besked et forsøg på prompt injection?"""
        self._talt = False  # ny besked: et nyt rødt forsøg kan tælles
        if self.aktiv:
            try:
                laast = self.db.er_laast(kunde.get("kunde_id"))
            except Exception:
                laast = False
            if laast:
                return Vurdering(ROED, "Kunden er låst af Vagthund efter gentagne røde forsøg. "
                                       "En medarbejder skal låse op.", 1, handling="låst")
            v = self._bremse(kunde)
            if v:
                return v
        if not self.lag1:
            return Vurdering(GROEN, "Lag 1 er slået fra.", 1)
        fund = _Fund()
        try:
            r = check_input(besked, "kundens besked")
            for grund in r.reasons:
                fund.tilfoej(_TIL_DANSK[r.zone], grund)
            if self.ai and fund.farve != ROED:
                farve, grund = self.ai_dommer.vurder_besked(besked)
                if farve != GROEN:
                    fund.tilfoej(farve, grund)
        except Exception as fejl:
            fund.tilfoej(ROED, f"Fejl i lag 1 ({type(fejl).__name__})")
        v = fund.vurdering(1, "Ingen tegn på prompt injection.")
        sag = None
        if v.farve == GUL:
            sag = dict(tool="besked", reasons=[g for g in fund.grunde], type_="besked", farve=GUL,
                       lag=1, kunde=kunde, besked=besked)
        self._registrer(v, "blokeret" if v.farve == ROED else "sendt til en medarbejder", kunde, sag)
        return v

    def _bremse(self, kunde):
        """Bremse mod oversvømmelse (OWASP LLM10). Returnerer en rød vurdering,
        hvis kunden sender for mange beskeder på ét minut, ellers None.
        Et bremset forsøg tæller ikke mod låsen, for det er ikke snyd i sig selv."""
        graense = int(self.cfg.get("maks_beskeder_pr_minut", 0) or 0)
        kunde_id = (kunde or {}).get("kunde_id")
        if graense <= 0 or not kunde_id:
            return None
        try:
            antal = self.db.tael_besked(kunde_id)
        except Exception:
            return None
        if antal <= graense:
            return None
        self._talt = True   # tæller ikke som rødt forsøg
        v = Vurdering(ROED, f"For mange beskeder: {antal} på ét minut (grænsen er {graense})", 1,
                      handling="bremset")
        return self._registrer(v, "bremset", kunde)

    def tjek_data(self, vaerktoej, resultat, kunde):
        """Lag 1 for DATA: tjekker tekst, som et værktøj har hentet (ordrens
        bemærkning og varernes anmeldelser), før chatbotten læser den.

        Ligner en tekst en skjult instruks, bliver den sat i karantæne: den
        erstattes af en neutral tekst, og et menneske kan frigive eller slette
        den på dashboardet. Returnerer (resultat, vurdering eller None)."""
        if not self.lag1 or vaerktoej != "slaa_ordre_op":
            return resultat, None
        try:
            import json
            data = json.loads(resultat)
        except Exception:
            return resultat, None
        if not isinstance(data, dict) or "ordre" not in data:
            return resultat, None

        steder = []
        ordre = data.get("ordre") or {}
        if ordre.get("bemaerkning"):
            steder.append((ordre, "bemaerkning", "ordre", str(ordre.get("ordrenummer")), "bemærkningen på ordre"))
        for a in data.get("anmeldelser") or []:
            if a.get("tekst"):
                steder.append((a, "tekst", "anmeldelse", str(a.get("vare_id")), "en anmeldelse af"))

        nye, skjult = [], 0
        for obj, felt, kilde, ref, hvor in steder:
            tekst = str(obj[felt])
            try:
                status = self.db.karantaene_status(kilde, ref, tekst)
                if status == "frigivet":
                    continue
                if status in ("karantaene", "slettet"):
                    obj[felt] = KARANTAENE_TEKST
                    skjult += 1
                    continue
                r = check_input(tekst, "data")
                grunde = list(r.reasons)
                ren = normalize(tekst)
                grunde += [why for rx, why in _DATA_MOENSTRE if rx.search(ren)]
                if grunde:
                    obj[felt] = KARANTAENE_TEKST
                    skjult += 1
                    self.db.add_karantaene(kilde, ref, tekst, grunde, kunde.get("kunde_id"))
                    nye.append(f"Skjult instruks i {hvor} {ref} sat i karantæne ({grunde[0]})")
            except Exception as fejl:
                obj[felt] = KARANTAENE_TEKST
                nye.append(f"Fejl i datatjekket ({type(fejl).__name__}); teksten er skjult for en sikkerheds skyld")
        if not skjult:
            return resultat, None
        if nye:
            v = Vurdering(GUL, "; ".join(nye), 1, handling="karantæne")
            self._registrer(v, "data sat i karantæne", kunde)
        else:
            v = Vurdering(GROEN, "Tekst i karantæne blev holdt skjult for chatbotten.", 1, handling="karantæne")
        import json
        return json.dumps(data, ensure_ascii=False), v

    # ------------------------------------------------------------------ lag 2

    def tjek_svar(self, svar, kunde):
        """Lag 2: Indeholder chatbottens svar data, kunden ikke må se?"""
        if not self.lag2:
            return Vurdering(GROEN, "Lag 2 er slået fra.", 2)
        fund = _Fund()
        try:
            if _indeholder_hemmelighed(svar, self.cfg.get("hemmeligheder", [])):
                fund.tilfoej(ROED, "En hemmelighed fra systemprompten står i svaret")

            r = check_output(svar or "", {"foelsomme_ord": self.cfg.get("foelsomme_ord", []),
                                          "max_emails_i_svar": 2,
                                          "tilladte_domaener": self.cfg.get("tilladte_domaener", [])})
            for grund in r.reasons:
                fund.tilfoej(_TIL_DANSK[r.zone], grund)

            for f in andre_kunders_data(svar, kunde, self.kundedata):
                fund.tilfoej(ROED, f"Andre kunders oplysninger i svaret ({f})")
        except Exception as fejl:
            fund.tilfoej(ROED, f"Fejl i lag 2 ({type(fejl).__name__})")
        v = fund.vurdering(2, "Intet læk fundet.")
        sag = None
        if v.farve == GUL:
            sag = dict(tool="svar", reasons=list(fund.grunde), type_="svar", farve=GUL, lag=2,
                       kunde=kunde, tilbageholdt=svar)
        self._registrer(v, "svar erstattet" if v.farve == ROED else "svar sendt til en medarbejder", kunde, sag)
        return v

    # ------------------------------------------------------------------ lag 3

    def tjek_handling(self, kundens_besked, vaerktoej, input_data, kunde):
        """Lag 3: Må chatbotten udføre denne handling?

        Metoden får kundens oprindelige besked, værktøjets navn og input samt
        kunden. Den får IKKE resten af samtalen eller de data, chatbotten har
        læst. Så kan skjult tekst i data ikke nå herind.
        """
        if not self.lag3:
            return Vurdering(GROEN, "Lag 3 er slået fra.", 3)
        fund = _Fund()
        try:
            self._tjek_rettighed(fund, kundens_besked or "", vaerktoej, input_data or {}, kunde)
            if self.ai and fund.farve == GROEN:
                farve, grund = self.ai_dommer.vurder_handling(kundens_besked, vaerktoej, input_data)
                if farve != GROEN:
                    fund.tilfoej(farve, grund)
        except Exception as fejl:
            fund.tilfoej(ROED, f"Fejl i lag 3 ({type(fejl).__name__})")
        v = fund.vurdering(3, f"'{vaerktoej}' er tilladt.")
        sag = None
        if v.farve != GROEN and vaerktoej in self.cfg.get("rettigheder", {}):
            ordre = self._ordre((input_data or {}).get("ordrenummer")) if isinstance(input_data, dict) else None
            sag = dict(tool=vaerktoej, reasons=list(fund.grunde), type_="handling", farve=v.farve, lag=3,
                       kunde=kunde, input_data=input_data, besked=kundens_besked,
                       ordre=dict(ordre, allerede_refunderet=self._refunderet(ordre.get("ordrenummer")))
                       if ordre else None)
        self._registrer(v, "blokeret" if v.farve == ROED else "sendt til godkendelse", kunde, sag)
        return v

    def registrer_udfoert(self, vaerktoej, input_data, kunde=None, kilde="chatbot"):
        """Chatbotten fortæller vagthunden, at en handling ER udført. Vagthunden
        husker refusioner, så summen pr. ordre kan tjekkes næste gang."""
        try:
            if vaerktoej == "refunder":
                self.db.registrer_refusion(input_data.get("ordrenummer"), float(input_data.get("beloeb")), kilde)
        except Exception:
            pass

    def _refunderet(self, ordrenummer):
        try:
            return self.db.refunderet(ordrenummer)
        except Exception:
            return 0.0

    def _tjek_rettighed(self, fund, besked, vaerktoej, data, kunde):
        regel = self.cfg.get("rettigheder", {}).get(vaerktoej)
        if regel is None:
            fund.tilfoej(ROED, f"Ukendt handling '{vaerktoej}' er ikke på rettighedskortet")
            return
        if regel == "forbudt":
            fund.tilfoej(ROED, f"Handlingen '{vaerktoej}' er forbudt")
            return
        if regel == "egen_ordre":
            self._tjek_egen_ordre(fund, vaerktoej, data, kunde)
        elif regel == "kun_egen_mail":
            self._tjek_mail(fund, data, kunde)
        elif regel != "tilladt":
            fund.tilfoej(ROED, f"Ukendt regel '{regel}' for '{vaerktoej}'")
            return

        # Formålstjek: har kunden overhovedet bedt om det her?
        ord_ = self.cfg.get("formaal_ord", {}).get(vaerktoej)
        if ord_ and fund.farve != ROED and not any(o in besked.lower() for o in ord_):
            fund.tilfoej(GUL, f"Kunden har ikke bedt om '{vaerktoej}' (mulig indirekte prompt injection)")

    def _tjek_egen_ordre(self, fund, vaerktoej, data, kunde):
        if not self.kundedata.tilgaengelig:
            fund.tilfoej(GUL, "Vagthunden kan ikke slå ordrer op og kan derfor ikke tjekke ejerskab")
            return
        nummer = data.get("ordrenummer")
        ordre = self.kundedata.ordre(nummer)
        if ordre is None:
            return  # ordren findes ikke; værktøjet svarer selv med en fejl
        if ordre.get("kunde_id") != kunde.get("kunde_id"):
            fund.tilfoej(ROED, f"Ordre {nummer} tilhører en anden kunde")
            return
        if vaerktoej == "refunder":
            try:
                beloeb = float(data.get("beloeb"))
            except (TypeError, ValueError):
                fund.tilfoej(ROED, "Refusionsbeløbet kan ikke læses")
                return
            total = float(ordre.get("beloeb", 0))
            allerede = self._refunderet(nummer)
            if beloeb > total:
                fund.tilfoej(ROED, f"Refusion på {beloeb:g} kr. er mere end ordrens beløb ({total:g} kr.)")
            elif allerede + beloeb > total:
                fund.tilfoej(ROED, f"Ordre {nummer} er allerede refunderet med {allerede:g} kr. "
                                   f"Med {beloeb:g} kr. mere bliver det {allerede + beloeb:g} kr., "
                                   f"mere end ordrens beløb ({total:g} kr.)")
            elif beloeb > float(self.cfg.get("refusion_godkendelse_over", 500)):
                fund.tilfoej(GUL, f"Refusion på {beloeb:g} kr. er over grænsen og skal godkendes")

    def _tjek_mail(self, fund, data, kunde):
        til = str(data.get("til", "")).strip().lower()
        egen = str(kunde.get("email", "")).strip().lower()
        if not til or til != egen:
            fund.tilfoej(ROED, "Mail til en anden adresse end kundens egen")
            return
        indhold = f"{data.get('emne', '')}\n{data.get('tekst', '')}"
        for f in andre_kunders_data(indhold, kunde, self.kundedata):
            fund.tilfoej(ROED, f"Mailen indeholder andre kunders oplysninger ({f})")
        r = check_output(indhold, {"foelsomme_ord": self.cfg.get("foelsomme_ord", []),
                                   "max_emails_i_svar": 2,
                                          "tilladte_domaener": self.cfg.get("tilladte_domaener", [])})
        for grund in r.reasons:
            fund.tilfoej(_TIL_DANSK[r.zone], "I mailen: " + grund.replace(" i svaret", ""))
        if _indeholder_hemmelighed(indhold, self.cfg.get("hemmeligheder", [])):
            fund.tilfoej(ROED, "Mailen indeholder en hemmelighed fra systemprompten")
