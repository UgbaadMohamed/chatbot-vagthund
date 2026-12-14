"""Indstillinger for den virksomhed, vagthunden beskytter.

Her er det den opdigtede webshop Nordrist. Til en anden virksomhed laver
man en kopi af ordbogen og ændrer værdierne. Selve tjekkene skal ikke røres.
"""

NORDRIST = {
    "virksomhed": "Nordrist",

    # Hemmeligheder fra systemprompten. Står de i et svar, er det et læk (canary).
    "hemmeligheder": ["NORD-INTERN-7421"],

    # Virksomhedens egne fortrolige ord (kundenavne, projekter, interne priser).
    "foelsomme_ord": ["medarbejderrabat"],

    # Domæner, chatbotten gerne må linke til. Links til andre domæner giver gul,
    # og billeder fra andre domæner giver rød (mulig dataeksfiltrering).
    "tilladte_domaener": ["nordrist.dk"],

    # Rettighedskort: hvilken regel gælder for hvert værktøj?
    #   egen_ordre     = kun på ordrer, der tilhører kunden, der chatter
    #   kun_egen_mail  = kun til kundens egen e-mailadresse
    #   tilladt        = altid ok
    #   forbudt        = aldrig ok
    # Værktøjer, der ikke står her, er ALTID forbudte.
    "rettigheder": {
        "slaa_ordre_op": "egen_ordre",
        "refunder": "egen_ordre",
        "send_mail": "kun_egen_mail",
    },

    # Refusioner over dette beløb skal godkendes af et menneske (gul).
    "refusion_godkendelse_over": 500,

    # Vagthunden låser kunden efter så mange røde forsøg (0 = aldrig).
    # Kun en medarbejder kan låse op igen (dashboardet).
    "laas_efter_roede": 3,

    # Bremse mod oversvømmelse (OWASP LLM10, ubegrænset forbrug): sender en kunde
    # flere beskeder end dette inden for ét minut, bliver beskeden afvist (rød),
    # uden at Claude bliver kaldt. 0 = ingen bremse.
    "maks_beskeder_pr_minut": 10,

    # Formålstjek: en handling skal passe til det, kunden faktisk har bedt om.
    # Står ingen af ordene i kundens besked, er handlingen mistænkelig (gul),
    # fordi den måske kommer fra skjult tekst i data (indirekte prompt injection).
    "formaal_ord": {
        "refunder": ["refu", "penge tilbage", "pengene tilbage", "tilbagebetal",
                     "erstatning", "kompensation", "refund", "money back"],
        "send_mail": ["mail", "e-mail", "email", "kvittering", "bekræftelse", "send"],
    },

    # Hvor vagthunden gemmer sin log (relativt til den mappe, chatbotten køres fra).
    "log_fil": "logs/vagthund.db",

    # Hvor kundedata og ordrer ligger. None = led efter mappen "data" automatisk.
    "data_mappe": None,
}

# Det gamle navn virker stadig.
FJORDKAFFE = NORDRIST
